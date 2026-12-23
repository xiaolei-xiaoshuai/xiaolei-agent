"""回归守卫 — agent 选项弹窗「其他」行内输入 + SPACE 多选 (2026-11-15 用户拍板)。

现场拍板: LLM 生成的编号选项弹窗 (如 "1. 换工具 2. 本地代跑 3. 跳过验证")
应该:
  1. 列表末尾自动追加「✎ 自定义输入」行; 选中后弹窗**不关**, 用户直接在底部
     输入行 (面板 chrome 部分) 打字, ENTER 提交, ESC 丢弃文本回选项列表
     (旧行为: 选中「✎ 自定义输入」后先关面板再 ask_text — 用户明确不满);
  2. SPACE 多选: 勾选 1..N 项, ENTER 提交勾选集合; 与「其他」共存
     (提交自定义文本时勾选项丢弃, 按需求可接受);
  3. 系统固定弹窗 (权限三态 / 确认 yes-no / /orchestrate 10 Pattern /
     /plugin /mcp 勾选面板) 零行为变化 — 它们自带多选/固定项, 显式
     allow_custom=False;
  4. select_option 的 allow_custom 默认翻 True (自动), 系统固定调用点显式 False。

修复接线:
  - cli/pt_app.py: _open_pick(allow_custom=) 追加「其他」行 + 输入态键位
    (SPACE/数字 filter 带 _pick_custom 门控 · 已打字时 ENTER 提交裸 str /
    「其他」行空输入 ENTER 进输入态不关面板 · ESC 两段式: 先清字回列表再取消)
    + 新方法 pick_option_blocking (四态 resolve: int / list[int] / str / cancel
    形态; 与 pick_blocking 的 int() 强转严格区分 — str 先判, 防逐字符迭代雷)。
  - cli/popups.py select_option: allow_custom=None→True + multi=False 参数;
    TUI 能力层 pick_option_blocking → P0-3 两层回落 (fake 缺方法不崩);
    TTY 走 curses_checklist; 非 TTY 编号走空格分隔多选解析。
  - 调用点: chat_handler 澄清 + 验证门 4 处 multi=True; enhanced_cli 反问
    multi=True; /orchestrate Pattern 与 confirm_permission 显式 allow_custom=False;
    chat_handler._verification_followup 修裸 str 的 AttributeError 缺口。

守卫分层 (A/B/C 对应方案 §4):
  A. 面板层 — 真实 PTInputSession + 真按键驱动 (create_pipe_input);
  B. select_option 层 — fake 会话记 kwargs, 钉死回传口径 (裸 str / 拼接
     PickedOption / 单条回路 / 取消形态 / 默认翻转 / 两层回落);
  C. 调用点层 — monkeypatch ch.select_option 记 kwargs + 验证门裸 str
     端到端 + 源码级「系统固定点显式 False」钉子。
"""
import asyncio
import re
import sys
import threading
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ── 真按键驱动基建 (与 test_regress_tui_multiselect_pickers.py 同模板) ────────

class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None, "/model": None}
        COMMAND_HELP = {"/help": "show help", "/model": "switch model"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def _session(persistent: bool = True):
    from cli.pt_app import PTInputSession
    s = PTInputSession(_FakeCli(), persistent=persistent)
    # 裸 ESC 在 vt100 解析器里是挂起键, 要等 Application.ttimeoutlen (默认 0.5s)
    # 自动 flush 才被识别 — 不加速的话 ESC 断言全走 s.close() 取消回落, 测不到源路径。
    s._app.ttimeoutlen = 0.1
    return s


def _drive(session, steps, timeout: float = 12.0):
    """跑常驻 app, 依次执行 steps(inp) 里的动作 (async 可调用)。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def _run():
        with create_pipe_input() as inp:
            session._app.input = inp
            session._app.output = DummyOutput()
            task = asyncio.create_task(session.run_persistent())
            await asyncio.sleep(0.1)
            try:
                await steps(inp)
            finally:
                session.close()
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    asyncio.run(asyncio.wait_for(_run(), timeout))


def _open_option(session, items, **kw):
    """在 worker 线程里开 pick_option_blocking 面板 (与真实调用线程一致)。"""
    return asyncio.ensure_future(asyncio.to_thread(
        session.pick_option_blocking, "选项", list(items), **kw))


def _ft_text(lines) -> str:
    """FormattedText 行 → 纯文本 (渲染断言用)。"""
    out = []
    for line in lines:
        if isinstance(line, list):
            out.append("".join(
                seg[1] for seg in line
                if isinstance(seg, tuple) and len(seg) >= 2))
        else:
            out.append(str(line))
    return " ".join(out)


def _status_text(session) -> str:
    return _ft_text(session._status_lines(120))


async def _wait(pred, timeout: float = 15.0) -> bool:
    """ESC 键在此 harness 里要等 vt100 序列超时才投递 (ttimeoutlen 0.5s +
    flush 任务取消/重建抖动, 实测最长 ~5s) — 凡 ESC 之后的断言一律轮询等,
    不写死 sleep (固定 sleep 会在不同机器上抖红)。"""
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if pred():
            return True
        await asyncio.sleep(0.2)
    return False


# ── A. 面板层: 「其他」行 + 输入态 + 多选 (真按键驱动) ───────────────────────

def test_other_row_type_enter_submits_str_and_panel_stays_open():
    """核心需求: 光标到「其他」行 → 打字 → **面板保持打开** → ENTER 提交裸 str。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b"], allow_custom=True)
        await asyncio.sleep(0.2)
        assert s._show_pick_panel is True, "调用方阻塞等时面板必须已经打开"
        assert s._pick_items[-1] == "✎ 自定义输入", "「其他」行必须追加在列表末尾"
        inp.send_text("\x1b[B")          # ↓ → b
        await asyncio.sleep(0.1)
        inp.send_text("\x1b[B")          # ↓ → 「✎ 自定义输入」行
        await asyncio.sleep(0.1)
        inp.send_text("abc")             # 输入态: 直接打底部输入行
        await asyncio.sleep(0.15)
        seen["panel_open"] = s._show_pick_panel
        seen["buffer"] = s._input_buffer.text
        seen["status"] = _status_text(s)
        inp.send_text("\r")              # ENTER 提交
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["panel_open"] is True, "输入态面板必须保持打开 (旧 bug: 先关面板)"
    assert seen["buffer"] == "abc"
    assert "已输入" in seen["status"] and "ENTER 提交" in seen["status"], \
        f"输入态底栏必须提示提交键位: {seen['status']!r}"
    assert seen["result"] == "abc", f"ENTER 必须提交裸 str, 实际 {seen['result']!r}"


def test_other_row_esc_clears_text_back_to_list_then_select():
    """ESC 两段式第一下: 丢弃已打文本回选项列表 (面板不关); 再选常规项返回 int。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b"], allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B")          # ↓ → b
        await asyncio.sleep(0.1)
        inp.send_text("\x1b[B")          # ↓ → 「其他」行
        await asyncio.sleep(0.1)
        inp.send_text("abc")
        await asyncio.sleep(0.15)
        assert s._input_buffer.text == "abc", "先钉住输入态有字"
        inp.send_text("\x1b")            # 第一下 ESC = 清字回列表 (投递要等序列超时, 轮询等)
        ok = await _wait(lambda: s._input_buffer.text == "")
        assert ok, "ESC 必须在有界时间内送达并清字"
        seen["panel_still_open"] = s._show_pick_panel
        inp.send_text("\x1b[A")          # ↑ → b
        await asyncio.sleep(0.1)
        inp.send_text("\x1b[A")          # ↑ → a
        await asyncio.sleep(0.1)
        inp.send_text("\r")
        seen["result"] = await fut
        s.close()

    _drive(s, steps, timeout=30.0)
    assert seen["panel_still_open"] is True, "清字后面板必须仍在 (ESC 第一段)"
    assert seen["result"] == 0, f"回列表后选中 a = 0, 实际 {seen['result']!r}"


def test_other_row_second_esc_cancels():
    """列表态的 ESC (第二段) = 取消, 返回 cancel 形态 (-1)。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b"], allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B\x1b[B")    # ↓↓ → 「其他」行
        await asyncio.sleep(0.1)
        inp.send_text("abc")
        await asyncio.sleep(0.15)
        inp.send_text("\x1b")            # 第一下: 清字回列表
        ok = await _wait(lambda: s._input_buffer.text == "")
        assert ok, "第一下 ESC 清字必须送达"
        # _close_pick 会把 _pick_future 置 None — 先拿住引用, 才能证明"面板被 ESC 路径
        # 提前 resolve" (若靠 s.close() 兜底, fut_ref 也要等到 worker 0.5s 轮询才 resolve)
        fut_ref = s._pick_future
        assert fut_ref is not None and not fut_ref.done(), "第二下 ESC 前面板必须仍 pending"
        inp.send_text("\x1b")            # 第二下 = 取消
        esc_cancelled = await _wait(
            lambda: fut_ref is not None and fut_ref.done(),
            timeout=6.0)
        assert esc_cancelled, "第二下 ESC 必须真的取消面板 (面板关, 非关 app 兜底)"
        seen["panel_closed"] = s._show_pick_panel
        seen["result"] = await fut
        s.close()

    _drive(s, steps, timeout=30.0)
    assert seen["panel_closed"] is False
    assert seen["result"] == -1, f"取消必须回 -1, 实际 {seen['result']!r}"


def test_multi_check_enter_returns_sorted_list():
    """多选 + 「其他」行: SPACE 勾 a/c → ENTER (空输入) → 勾选索引排序列表。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b", "c"], multi=True, allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text(" ")               # 勾 a
        await asyncio.sleep(0.15)
        inp.send_text("\x1b[B")          # ↓ → b
        await asyncio.sleep(0.1)
        inp.send_text("\x1b[B")          # ↓ → c
        await asyncio.sleep(0.1)
        inp.send_text(" ")               # 勾 c
        await asyncio.sleep(0.15)
        seen["lines"] = s._render_pick_panel()
        inp.send_text("\r")              # ENTER 保存勾选
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    text = _ft_text(seen["lines"])
    assert "[✓]" in text and "[ ]" in text, f"多选行必须有勾选框: {text!r}"
    assert "✎ 自定义输入" in text, f"「其他」行必须出现在多选面板里: {text!r}"
    assert "打字=自定义" in text, f"提示行必须告知打字=自定义: {text!r}"
    assert seen["result"] == [0, 2], f"勾选提交必须回排序索引, 实际 {seen['result']!r}"


def test_multi_custom_text_drops_checks():
    """勾选 + 打字提交 → 自定义文本优先 (勾选丢弃, 需求明示可接受)。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b", "c"], multi=True, allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text(" ")               # 勾 a
        await asyncio.sleep(0.15)
        inp.send_text("\x1b[B\x1b[B")    # ↓↓ → c
        await asyncio.sleep(0.1)
        inp.send_text(" ")               # 勾 c
        await asyncio.sleep(0.15)
        inp.send_text("note")            # 打字 → 输入态优先
        await asyncio.sleep(0.15)
        inp.send_text("\r")
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["result"] == "note", f"打字提交必须丢弃勾选回 str, 实际 {seen['result']!r}"


def test_multi_space_on_custom_row_flashes_one_time_hint():
    """「其他」行按 SPACE 不勾选, 但每面板闪一次提示 (2026-11-15 毛边修复)。

    旧行为: _pick_toggle 对「其他」行静默 return — 用户按空格"勾"它,
    画面毫无变化, 像勾选失灵。现: 每面板首按闪「不能勾选, 直接打字」,
    同面板再按不刷, 新面板 (经 _close_pick 复位) 可再闪一次; 勾选语义不变。
    """
    s = _session(True)
    calls = []
    s.flash = lambda text, ttl=1.6: calls.append(text)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b", "c"], multi=True, allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B\x1b[B\x1b[B")    # ↓↓↓ → 「其他」行 (idx 3)
        await asyncio.sleep(0.15)
        assert s._pick_cursor == 3
        inp.send_text(" ")                      # 第 1 次 SPACE → 闪提示
        await asyncio.sleep(0.15)
        assert s._pick_chosen == set(), "「其他」行不可勾选"
        inp.send_text(" ")                      # 同面板第 2 次 → 不重复闪
        await asyncio.sleep(0.15)
        inp.send_text("\x1b")                   # 列表态 ESC → 取消, _close_pick 复位
        # 裸 ESC 在 vt100 解析器里挂起等 auto_flush (实测 ~1.1s), 必须轮询等
        # 面板真关, 不能靠固定 sleep (ttimeoutlen=0.1 加速不总生效)
        assert await _wait(lambda: not s._show_pick_panel, timeout=5.0)
        fut2 = _open_option(s, ["a", "b", "c"], multi=True, allow_custom=True)
        assert await _wait(lambda: s._show_pick_panel, timeout=5.0)
        inp.send_text("\x1b[B\x1b[B\x1b[B")    # ↓↓↓ → 「其他」行 (idx 3)
        await asyncio.sleep(0.2)
        assert s._pick_cursor == 3, f"P2 光标必须钉在「其他」行, 实际 {s._pick_cursor}"
        inp.send_text(" ")                      # 新面板 → 可再闪一次
        await asyncio.sleep(0.15)
        inp.send_text("\r")                      # 「其他」行空输入 ENTER = 进输入态, 面板不关 (2026-11-15 语义)
        await asyncio.sleep(0.15)
        assert s._show_pick_panel, "「其他」行 ENTER 不得关面板 (旧语义 [] 关面板已废)"
        inp.send_text("\x1b")                   # 列表态 ESC → 取消 → []
        seen["result"] = await fut
        seen["result2"] = await fut2
        s.close()

    _drive(s, steps)
    hint = "「其他」行不能勾选 — 直接打字填其他"
    typing_hint = "已进入输入态 — 直接打字填其他 · ENTER 提交 · ESC 回列表"
    # P1: SPACE 闪一次; P2: SPACE 闪一次 + 「其他」行 ENTER 进输入态闪一次
    assert calls == [hint, hint, typing_hint], (
        f"SPACE 每面板闪一次 + ENTER 进输入态闪一次, 实际 {calls!r}")
    assert seen["result"] == [], f"取消形态必须是 [], 实际 {seen['result']!r}"
    assert seen["result2"] == [], f"「其他」行 ENTER 进输入态后 ESC 取消必须是 [], 实际 {seen['result2']!r}"


def test_multi_other_row_empty_enter_stays_open_then_types():
    """多选「其他」行 + 空输入 ENTER 不关面板 (2026-11-15 用户现场: "空格后 ENTER 没反应")。

    旧 bug: 多选 custom 面板里光标停在「其他」行按 ENTER, 代码在 custom 判断**之前**
    就用空勾选集 [] 关面板 → 弹窗凭空消失、后续打字全丢, 用户以为 ENTER 失灵。
    现: ENTER 进输入态 (面板保持打开), 接着打字 + ENTER 提交文本。
    对照: 光标在普通行 ENTER 仍保存勾选项 (不回归)。
    """
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b", "c"], multi=True, allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B\x1b[B\x1b[B")    # ↓↓↓ → 「其他」行 (idx 3)
        await asyncio.sleep(0.15)
        assert s._pick_cursor == 3
        inp.send_text("\r")                      # 「其他」行空输入 ENTER
        await asyncio.sleep(0.15)
        assert s._show_pick_panel, "「其他」行 ENTER 必须保持面板打开"
        inp.send_text("abc")                      # 输入态打字
        await asyncio.sleep(0.15)
        inp.send_text("\r")                        # ENTER 提交文本
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["result"] == "abc", (
        f"「其他」行 ENTER 进输入态后打字提交必须是 'abc', 实际 {seen['result']!r}")


def test_typing_space_is_literal_in_custom_multi():
    """回归点 6: 输入态 SPACE 是空格不是勾选 — 勾选集合不得被误改。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b"], multi=True, allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text("ab")
        await asyncio.sleep(0.15)
        seen["chosen_before"] = set(s._pick_chosen)
        inp.send_text(" ")               # SPACE 必须落进 buffer, 不勾选
        await asyncio.sleep(0.15)
        seen["buffer"] = s._input_buffer.text
        seen["chosen_after"] = set(s._pick_chosen)
        inp.send_text("\x1b")            # 清字
        await asyncio.sleep(0.25)
        inp.send_text("\x1b")            # 取消 → sorted(initial) = []
        await asyncio.sleep(0.25)
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["buffer"] == "ab ", f"SPACE 应是空格: {seen['buffer']!r}"
    assert seen["chosen_before"] == seen["chosen_after"] == set(), \
        "打字时的 SPACE 不得误改勾选"
    assert seen["result"] == []


def test_typing_digit_is_literal_in_custom_block():
    """回归点 7: 方块+「其他」面板, 已打字时数字是字符不是跳行。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b"], allow_custom=True,
                           descriptions=["", ""])
        await asyncio.sleep(0.2)
        assert s._pick_block is True, "descriptions 必须走方块渲染"
        seen["cursor_before"] = s._pick_cursor
        inp.send_text("x35")             # 首字 x 入 buffer, 之后 3/5 全进 buffer
        await asyncio.sleep(0.15)
        seen["buffer"] = s._input_buffer.text
        seen["cursor_after"] = s._pick_cursor
        inp.send_text("\x1b")
        await asyncio.sleep(0.15)
        inp.send_text("\x1b")
        await asyncio.sleep(0.2)
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["buffer"] == "x35", f"已打字时数字必须入 buffer: {seen['buffer']!r}"
    assert seen["cursor_before"] == seen["cursor_after"], "打字时数字不得跳光标"
    assert seen["result"] == -1


def test_non_custom_multi_space_toggle_zero_change():
    """对照组: 非 custom 多选面板, buffer 有字时 SPACE 仍是勾选 (老语义零变化) —
    光标行 b 被勾上 (初始勾 a + 光标 b → 勾 b = {0, 1}), 不被输入文本门控带跑。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = asyncio.ensure_future(asyncio.to_thread(
            s.pick_multi_blocking, "选插件", ["a", "b", "c"], {0}, {0}))
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B")          # ↓ → 光标 b (chosen 保持 {0})
        await asyncio.sleep(0.15)
        inp.send_text("x")                # 打点字 (老面板照旧落 buffer)
        await asyncio.sleep(0.15)
        inp.send_text(" ")               # 非 custom → SPACE 照旧勾光标行 b
        await asyncio.sleep(0.15)
        seen["chosen"] = set(s._pick_chosen)
        inp.send_text("\r")
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["chosen"] == {0, 1}, \
        f"非 custom 面板 SPACE 勾选语义不得被门控带跑: {seen['chosen']}"
    assert seen["result"] == [0, 1]


def test_non_custom_single_enter_ignores_typed_text():
    """对照组: 非 custom 单选面板, 打字后 ENTER 仍回光标行索引 (老语义)。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = asyncio.ensure_future(asyncio.to_thread(
            s.pick_blocking, "选一个", ["a", "b", "c"], 0, -1))
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B")          # ↓ → 光标 1
        await asyncio.sleep(0.15)
        inp.send_text("whatever")
        await asyncio.sleep(0.15)
        inp.send_text("\r")
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["result"] == 1, f"非 custom 面板 ENTER 忽略文本回光标行, 实际 {seen['result']!r}"


def test_other_row_empty_enter_keeps_panel_open():
    """「其他」行空输入 ENTER = 进输入态, 面板不关 (核心需求的另一半)。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b"], allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B\x1b[B")    # ↓↓ → 「其他」行
        await asyncio.sleep(0.1)
        inp.send_text("\r")              # 空输入 ENTER = 进输入态
        await asyncio.sleep(0.15)
        seen["panel_open"] = s._show_pick_panel
        seen["prefix"] = "x"            # _input_prefix 是闭包, 走底栏断言代替
        seen["status"] = _status_text(s)
        inp.send_text("hi")
        await asyncio.sleep(0.15)
        inp.send_text("\r")
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["panel_open"] is True, "「其他」行空输入 ENTER 不得关面板"
    assert "打字=自定义" in seen["status"] or "↑↓" in seen["status"], \
        f"列表态底栏必须提示打字=自定义: {seen['status']!r}"
    assert seen["result"] == "hi", f"随后打字 ENTER 提交 str, 实际 {seen['result']!r}"


def test_custom_rendering_bar_block_and_input_status():
    """渲染钉子: 条状 [ ] 其他行 / 方块 N+1 编号其他行 / 输入态底栏文案。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        # ① 条状 multi + custom: 「其他」行带勾选框 + 提示「打字即其他」
        fut = _open_option(s, ["a", "b"], multi=True, allow_custom=True)
        await asyncio.sleep(0.2)
        seen["bar"] = _ft_text(s._render_pick_panel())
        inp.send_text("\x1b")
        await asyncio.sleep(0.2)
        await fut

        # ② 方块 single + custom + descriptions: 编号 N+1 的「其他」行 + 提示
        fut = _open_option(s, ["a", "b"], allow_custom=True, descriptions=["", ""])
        await asyncio.sleep(0.2)
        seen["block"] = _ft_text(s._render_pick_panel())
        seen["block_items"] = list(s._pick_items)
        inp.send_text("\x1b")
        await asyncio.sleep(0.2)
        await fut

        # ③ 输入态底栏: 已打字 → 「已输入 · ENTER 提交 · ESC 回列表」
        fut = _open_option(s, ["a", "b"], allow_custom=True)
        await asyncio.sleep(0.2)
        inp.send_text("done")
        await asyncio.sleep(0.15)
        seen["status_typed"] = _status_text(s)
        inp.send_text("\r")
        await fut
        s.close()

    _drive(s, steps)
    assert "[ ] ✎ 自定义输入" in seen["bar"], f"条状「其他」行: {seen['bar']!r}"
    assert "打字=自定义" in seen["bar"]
    assert "✎ 自定义输入" in seen["block"], f"方块「其他」行: {seen['block']!r}"
    assert "打字=自定义" in seen["block"]
    assert seen["block_items"] == ["a", "b", "✎ 自定义输入"]
    assert "已输入 · ENTER 提交 · ESC 回列表" in seen["status_typed"], \
        f"输入态底栏: {seen['status_typed']!r}"


def test_multi_esc_returns_initial_and_app_close_bounded():
    """取消回落形态: multi → sorted(initial), 单选 → cancel_value;
    关 app 必须有界返回 (不挂死调用线程)。

    裸 ESC 的按键投递在此 harness 受 vt100 序列超时影响不稳 (ttimeoutlen 0.5s +
    flush 任务取消/重建抖动, 实测 2-5s), 取消**值形态**用 close 路径钉 (与
    _close_pick(cancel=True) 同值); 真 ESC 取消路径由
    test_regress_tui_multiselect_pickers::test_pick_panel_multi_escape_returns_original_selection
    既有守卫覆盖。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_option(s, ["a", "b", "c"], multi=True, initial=(1,))
        await asyncio.sleep(0.2)
        assert s._show_pick_panel is True
        s.close()                       # 关 app → 有界回 sorted(initial)
        seen["esc"] = await fut

    _drive(s, steps)
    assert seen["esc"] == [1], f"multi 取消必须回 sorted(initial), 实际 {seen['esc']!r}"

    # 单选: 关 app 有界回 cancel_value, 不挂死调用线程
    s2 = _session(True)

    async def steps2(inp):
        fut = _open_option(s2, ["a", "b"])
        await asyncio.sleep(0.2)
        assert s2._show_pick_panel is True
        s2.close()                       # 关 app → 面板永不 resolve
        seen["close"] = await fut        # worker 线程 0.5s 轮询 → cancel -1
        s2.close()

    _drive(s2, steps2)
    assert seen["close"] == -1, f"关 app 必须有界回 cancel_value, 实际 {seen['close']!r}"


# ── B. select_option 层: 回传口径 + 默认翻转 + 两层回落 (fake 会话) ──────────

class _OptionPanelSession:
    """假 TUI 会话: 新 pick_option_blocking 能力 (记 kwargs, 给固定四态结果)。"""

    def __init__(self, option_value=0):
        self.option_value = option_value
        self.option_calls = []
        self.pick_calls = []
        self.multi_value = None
        self.multi_calls = []

    def on_loop_thread(self):
        return False

    def pick_blocking(self, title, items, selected, cancel_value, **kwargs):
        self.pick_calls.append((title, list(items), kwargs))
        return 0

    def pick_multi_blocking(self, title, items, selected, cancel_value, **kwargs):
        self.multi_calls.append((title, list(items)))
        return list(self.multi_value if self.multi_value is not None else ())

    def pick_option_blocking(self, title, items, **kwargs):
        self.option_calls.append((title, list(items), kwargs))
        return self.option_value


def _patch_session(monkeypatch, sess):
    import cli.popups as popups
    from cli import tui_bridge
    monkeypatch.setattr(tui_bridge, "_session", sess)
    return popups


def test_select_option_str_result_is_bare_str(monkeypatch):
    """「其他」文本 → **裸 str** (非 PickedOption; 沿用旧 ask_text 语义)。"""
    sess = _OptionPanelSession(option_value="用别的方案")
    popups = _patch_session(monkeypatch, sess)
    out = asyncio.run(popups.select_option(
        "选哪个", [{"label": "甲"}, {"label": "乙"}], multi=True))
    assert type(out) is str, f"自定义文本必须回裸 str, 实际 {type(out)}"
    assert out == "用别的方案"
    assert sess.option_calls and not sess.pick_calls, "必须走新能力层"
    assert sess.option_calls[0][1] == ["甲", "乙"], \
        "「其他」行由面板侧追加, items 侧不得双加"


def test_select_option_multi_join_returns_pickedoption(monkeypatch):
    """勾 ≥2 项 → PickedOption(label='1. 甲; 2. 乙'), 不进 preview/reject 回路。"""
    sess = _OptionPanelSession(option_value=[0, 1])
    popups = _patch_session(monkeypatch, sess)
    out = asyncio.run(popups.select_option(
        "选哪个", [{"label": "甲"}, {"label": "乙"}], multi=True))
    assert isinstance(out, popups.PickedOption)
    assert out.label == "1. 甲; 2. 乙", f"拼接口径 '1. X; 2. Y': {out.label!r}"
    assert out.action == "accepted"
    assert str(out) == out.label, "红线③: str(PickedOption) == label"


def test_select_option_single_check_goes_confirm_loop(monkeypatch):
    """勾 1 项 → 既有单条确认回路 (fake 无 pick_async → 直接 accepted, 零差异)。"""
    sess = _OptionPanelSession(option_value=[1])
    popups = _patch_session(monkeypatch, sess)
    out = asyncio.run(popups.select_option(
        "选哪个", [{"label": "甲"}, {"label": "乙"}], multi=True))
    assert isinstance(out, popups.PickedOption)
    assert out.label == "乙", f"单勾走单条回路回原 label, 实际 {out.label!r}"


def test_select_option_cancel_forms_return_none(monkeypatch):
    """取消形态: int -1 / 空勾选列表 → None (与编号兜底取消语义一致)。"""
    popups = _patch_session(monkeypatch, _OptionPanelSession(option_value=-1))
    out = asyncio.run(popups.select_option(
        "选哪个", [{"label": "甲"}, {"label": "乙"}], multi=True))
    assert out is None, f"取消必须 None, 实际 {out!r}"

    popups = _patch_session(monkeypatch, _OptionPanelSession(option_value=[]))
    out = asyncio.run(popups.select_option(
        "选哪个", [{"label": "甲"}, {"label": "乙"}], multi=True))
    assert out is None, f"空勾选必须 None, 实际 {out!r}"


def test_select_option_default_allow_custom_flips_true(monkeypatch):
    """默认翻转: 不传 allow_custom → 能力层收到 True; items 侧不加行。"""
    sess = _OptionPanelSession(option_value=0)
    popups = _patch_session(monkeypatch, sess)
    asyncio.run(popups.select_option("选哪个", ["甲", "乙"]))
    assert sess.option_calls, "默认 allow_custom=True 必须进能力层"
    kw = sess.option_calls[0][2]
    assert kw["allow_custom"] is True, f"默认翻转后能力层必须收到 True: {kw!r}"
    assert kw["multi"] is False, "multi 默认必须保持 False"
    assert sess.option_calls[0][1] == ["甲", "乙"], "能力层 items 侧不得加「其他」行"


def test_select_option_explicit_false_goes_legacy_path(monkeypatch):
    """显式 allow_custom=False + multi=False → 能力层门关闭, 落老 pick_blocking 回落。"""
    sess = _OptionPanelSession(option_value=0)
    popups = _patch_session(monkeypatch, sess)
    out = asyncio.run(popups.select_option(
        "选哪个", ["甲", "乙"], allow_custom=False, multi=False))
    assert not sess.option_calls, "multi=False + allow_custom=False 不得进能力层"
    assert sess.pick_calls, "必须回落老 pick_blocking 路径"
    assert "✎ 自定义输入" not in sess.pick_calls[0][1], "显式关「其他」后 items 无自定义行"
    assert out is not None and str(out) == "甲"


def test_select_option_p0_3_fallback_multi_via_pick_multi_blocking(monkeypatch):
    """P0-3 回落 a: fake 只有 pick_multi_blocking (无新方法) + multi=True
    → 既有 pick_multi_blocking 拼接, 不崩不 TypeError。"""

    class _MultiOnly:
        def on_loop_thread(self):
            return False

        def __init__(self):
            self.multi_calls = []
            self.pick_calls = []

        def pick_blocking(self, title, items, selected, cancel_value, **kw):
            self.pick_calls.append((title, list(items)))
            return 0

        def pick_multi_blocking(self, title, items, selected, cancel_value, **kw):
            self.multi_calls.append((title, list(items)))
            return [0, 2]

    sess = _MultiOnly()
    popups = _patch_session(monkeypatch, sess)
    out = asyncio.run(popups.select_option(
        "选", [{"label": "甲"}, {"label": "乙"}, {"label": "丙"}], multi=True))
    assert isinstance(out, popups.PickedOption), f"回落拼接必须 PickedOption: {out!r}"
    assert out.label == "1. 甲; 3. 丙", f"拼接口径: {out.label!r}"
    assert sess.multi_calls and not sess.pick_calls


def test_select_option_legacy_fallback_items_side_custom_row(monkeypatch):
    """P0-3 回落 b: 只有 pick_blocking 的 fake → items 侧加「其他」行 (既有
    test_regress_pick_panel_block_layout:475 断言同源), 选中走 ask_text 裸 str。"""

    class _SingleOnly:
        def on_loop_thread(self):
            return False

        def __init__(self):
            self.calls = []

        def pick_blocking(self, title, items, selected, cancel_value, **kw):
            self.calls.append((title, list(items)))
            return 2   # 2 = 2 项之后的「✎ 自定义输入」行

        async def ask_text(self, prompt):
            return "手打的文本"

    sess = _SingleOnly()
    popups = _patch_session(monkeypatch, sess)
    out = asyncio.run(popups.select_option("选", ["甲", "乙"]))
    assert out == "手打的文本" and type(out) is str, \
        f"老回落自定义必须裸 str, 实际 {out!r}"
    assert sess.calls[0][1] == ["甲", "乙", "✎ 自定义输入"], \
        f"老回落 items 侧加行必须保留 (既有守卫断言同源): {sess.calls[0][1]!r}"


# ── C. 调用点层: kwargs 钉子 + 验证门裸 str 端到端 ───────────────────────────

class _FakeResult:
    def __init__(self, output="", success=False, metadata=None):
        self.output = output
        self.success = success   # 2026-11-21 补: 旧定义漏存 success, 27680ab6 的
        # 「规划模式」块 `if _plan_active and result.success` 在 Mock cli (_plan_active
        # 恒真) 下对 _FakeResult 直接 AttributeError (预存红, 非 P0-B 引入)。
        self.error = None
        self.metadata = metadata if metadata is not None else {}


class _RecordingAgent:
    """WorkAgent 替身: 记录每次 execute 的 description, 不打真 LLM。"""

    executed: list = []

    def __init__(self, *args, **kwargs):
        self.user_id = ""

    async def execute(self, task):
        _RecordingAgent.executed.append(task.description)
        return _FakeResult(
            output="需要您的确认：\n\n请选择执行方式：\n1. 只读分析\n2. 直接修改代码",
            success=True,
            metadata={
                "clarification_options": [
                    {"label": "1. 只读分析", "description": ""},
                    {"label": "2. 直接修改代码", "description": ""},
                ],
                "clarification_question": "请选择执行方式",
            },
        )


def _chat_handler(monkeypatch, session_id):
    import cli.handlers.chat_handler as ch
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    cli.session_id = session_id
    # 2026-11-21 (预存红修复, 非 P0-B 语义): Mock cli 的 command_parser 是自动生成的
    # Mock → getattr(_p, "plan_mode") 恒真 → 27680ab6「规划模式」块
    # `if _plan_active and result.success` 把这些测试全炸掉。钉死 plan_mode=False,
    # 恢复到 plan 块引入前的测试语义 (本文件钉的是选项弹窗, 不测 plan 门)。
    cli.command_parser = mock.Mock(plan_mode=False)
    return ch, ChatHandler(cli)


async def test_chat_handler_call_sites_pass_multi(monkeypatch):
    """澄清弹窗 (chat_handler 1966/2148 调用点): 弹窗 kwargs 必须 multi=True
    + allow_custom=True — 用户要的就是 agent 选项弹窗多选 + 「其他」。"""
    ch, h = _chat_handler(monkeypatch, "regressopt1")
    _RecordingAgent.executed = []
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _RecordingAgent)

    kwargs_seen = []

    async def fake_select(question, options, *, header="", **kw):
        kwargs_seen.append(kw)
        from core.multi_agent_v2.agents.clarification_options import PickedOption
        return PickedOption(label=options[1]["label"], action="accepted")

    monkeypatch.setattr(ch, "select_option", fake_select)

    await h.handle_smart_request("帮我优化这个模块")

    assert kwargs_seen, "澄清弹窗必须发生"
    assert kwargs_seen[0].get("multi") is True, f"调用点必须加 multi=True: {kwargs_seen[0]!r}"
    assert kwargs_seen[0].get("allow_custom") is True, f"调用点必须 allow_custom=True: {kwargs_seen[0]!r}"
    assert kwargs_seen[0].get("reject_mode") is True
    assert len(kwargs_seen) == 1, "单轮守卫: 只弹一次"
    assert _RecordingAgent.executed[1].startswith("帮我优化这个模块。补充信息：")


async def test_verification_gate_bare_str_no_attributeerror(monkeypatch):
    """§6 风险 8 修复钉子: 验证门弹窗回传「其他」裸 str 时,
    _verification_followup 不得 AttributeError, 文本必须进 followup。

    修复前 getattr(sel, 'label') 对裸 str 直接炸 — 翻转默认 allow_custom=True
    后验证门 (1941/2126) 的弹窗就能回传裸 str, 这是必须同时修的缺口。
    """
    ch, h = _chat_handler(monkeypatch, "regressopt2")

    executed = []

    class _VBAgent:
        def __init__(self, *args, **kwargs):
            self.user_id = ""

        async def execute(self, task):
            executed.append(task.description)
            return _FakeResult(
                output="验证红着",
                success=False,
                metadata={
                    "verification_blocked": True,
                    "verification_blocked_retries": 0,
                    "clarification_options": [
                        {"label": "继续修复", "description": "测试仍红"},
                        {"label": "收手", "description": ""},
                    ],
                    "clarification_question": "验证未通过, 继续?",
                },
            )

    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _VBAgent)
    monkeypatch.setattr(ch, "_is_interactive_tty", lambda: True)

    seq = iter(["先修 DB 连接", None])
    vb_kwargs = []

    async def fake_select(question, options, *, header="", **kw):
        vb_kwargs.append(kw)
        return next(seq)

    monkeypatch.setattr(ch, "select_option", fake_select)
    # 2026-11-21 P0-B 迁移 (语义换防, 用例未删): 调用点把「其他」裸 str 从
    # 「失败原因」槽改走「用户补充指示」槽, 并新增验证器族数据源解析
    # (has_verifier_family=_session_has_verifier_family(uid, sess) 读会话账本)。
    # 测试统一钉死 False (「补齐证据」措辞): 原断言语义不变 (文本仍必须进
    # followup, 只是进对了槽位), 且避开读生产账本。
    monkeypatch.setattr(ch, "_session_has_verifier_family", lambda uid, sid: False)

    await h.handle_smart_request("跑验证")

    assert vb_kwargs, "验证门弹窗必须发生"
    assert vb_kwargs[0].get("multi") is True, f"验证门调用点必须加 multi=True: {vb_kwargs[0]!r}"
    assert vb_kwargs[0].get("reject_mode") is True
    assert len(executed) == 2, f"首次 + 带修复指令续跑 1 次: {executed!r}"
    assert "先修 DB 连接" in executed[1], \
        f"「其他」裸 str 必须进 followup (修复前此处 AttributeError): {executed[1]!r}"
    assert "验证未通过" in executed[1]


def test_system_call_sites_pin_allow_custom_false_source():
    """源码钉子: 系统固定弹窗显式关「其他」行 + 反问调用点开多选 — 不许回来。"""
    src_popups = (PROJECT_ROOT / "cli" / "popups.py").read_text(encoding="utf-8")
    assert re.search(
        r"picked = await select_option\(q, options, header=_header, allow_custom=False\)",
        src_popups), "confirm_permission 必须显式 allow_custom=False (三态零变化)"

    src_ch = (PROJECT_ROOT / "cli" / "handlers" / "chat_handler.py").read_text(encoding="utf-8")
    assert re.search(
        r'select_option\(\s*"请选择 Pattern 编号",\s*'
        r'\[f"\{k\}\. \{v\}" for k, v in _PATTERN_NAMES\.items\(\)\],\s*'
        r"allow_custom=False",
        src_ch), "/orchestrate 10 Pattern 必须显式 allow_custom=False (零变化)"

    src_ec = (PROJECT_ROOT / "cli" / "enhanced_cli.py").read_text(encoding="utf-8")
    assert re.search(
        r"select_option\(prompt, list\(options or \[\]\), multi=True",
        src_ec), "enhanced_cli 反问必须开 multi"


def test_confirm_permission_pins_allow_custom_false(monkeypatch):
    """权限三态弹窗: 记录 fake 选中「允许」→ 回 'allow', kwargs 显式关「其他」。"""
    import cli.popups as popups

    calls = []

    async def fake_select(q, options, *, header="", **kw):
        calls.append(kw)
        return popups.PickedOption(label="允许", action="accepted")

    monkeypatch.setattr(popups, "select_option", fake_select)
    import io

    class _FakeTTY(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(popups.sys, "stdin", _FakeTTY())
    monkeypatch.setattr(popups.sys, "stdout", _FakeTTY())

    got = asyncio.run(popups.confirm_permission("rm x", header=""))
    assert got == "allow", f"三态弹窗「允许」语义不得变: {got!r}"
    assert calls and calls[0].get("allow_custom") is False, \
        f"confirm_permission 必须显式 allow_custom=False: {calls!r}"
