"""回归: `search_files` 对同一目标反复换正则必须被引导换工具。

2026-10-22 dive 真机 (`9c67867c` / 内层 `03bb3eee6301`):
  chapter7-11 子代理把 `search_files(content_pattern=...)` 当成 `.ipynb` 解析器,
  在 chapter7 上连续换了 13 个正则 (`^#` / `"cell_type"` / `import` / `torch` …),
  grep 每次返回同一批行/无匹配, 它继续微调; 最终 `search_files` 累计 30 次,
  被 `middleware_kill_plan` 强杀 (19:16:22), chapter7/9/10/11 notebook 没读。

根因: `search_files` 只是文本 grep, 不解析 notebook JSON。同一 path+include
连续 2 次无新结果后, 第 3 次换正则仍是撞墙, 应直接告诉模型:
"改用 execute_shell 提取 / read_file 已知路径", 而不是让它撞到 30 次被 middleware 杀。

守卫目标 (hermetic: tmp_path, 不碰生产):
  1) 同一 path+include 连续 2 次 no-match → 第 3 次 (即使 pattern 不同) 直接 err,
     带 execute_shell / read_file 的明确下一步, 不再真跑 grep
  2) 不同 path 不受影响 (chapter7 的循环不能误伤 chapter8)
  3) 结果确实在变化 (不同匹配) 时不拦截 — 只挡"换写法撞同一堵墙"
  4) 会话隔离: s1 的循环不挡 s2
"""
import pytest

import core.multi_agent_v2.tools.tool_registry as tr


def _reset():
    st = getattr(tr._handle_search_files, "_search_loop_state", None)
    if st is not None:
        st.clear()


def _args(tmp_path, pattern, sid="s1", sub=""):
    p = tmp_path / sub if sub else tmp_path
    return {
        "path": str(p),
        "include": "*.ipynb",
        "content_pattern": pattern,
        "_session_id": sid,
    }


@pytest.mark.asyncio
async def test_third_same_target_no_match_is_blocked_with_guidance(tmp_path):
    (tmp_path / "a.ipynb").write_text('{"cell_type": "code", "source": ["print(1)"]}')

    _reset()
    r1 = await tr._handle_search_files(_args(tmp_path, "^NOPE_ONE"))
    assert r1.get("ok") is True

    r2 = await tr._handle_search_files(_args(tmp_path, "^NOPE_TWO"))
    assert r2.get("ok") is True

    # 第 3 次换了正则, 但同一 path+include 前两次都无新结果 → 直接拦截
    r3 = await tr._handle_search_files(_args(tmp_path, "^NOPE_THREE"))
    assert r3.get("ok") is False, f"第 3 次同目标 no-match 应被拦截: {r3!r}"
    msg = r3.get("error") or ""
    assert "execute_shell" in msg and "read_file" in msg, (
        f"拦截文案必须给下一步 (execute_shell / read_file): {msg!r}"
    )
    assert "search_files" in msg, f"要点名是 search_files 的局限: {msg!r}"


@pytest.mark.asyncio
async def test_different_path_not_blocked(tmp_path):
    (tmp_path / "a.ipynb").write_text("{}")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.ipynb").write_text("{}")

    _reset()
    await tr._handle_search_files(_args(tmp_path, "^NOPE_ONE"))
    await tr._handle_search_files(_args(tmp_path, "^NOPE_TWO"))
    r3 = await tr._handle_search_files(_args(tmp_path, "^NOPE_THREE"))
    assert r3.get("ok") is False

    # 换目录 → 新桶, 不继承 chapter7 的循环状态
    r4 = await tr._handle_search_files(_args(tmp_path, "^NOPE_ONE", sub="sub"))
    assert r4.get("ok") is True, f"不同 path 不能误伤: {r4!r}"


@pytest.mark.asyncio
async def test_changing_results_not_blocked(tmp_path):
    f = tmp_path / "a.ipynb"
    f.write_text('{"a": "AAA"}\n{"b": "BBB"}\n')

    _reset()
    r1 = await tr._handle_search_files(_args(tmp_path, "AAA"))
    assert r1.get("ok") is True and "AAA" in (r1.get("data") or "")

    r2 = await tr._handle_search_files(_args(tmp_path, "BBB"))
    assert r2.get("ok") is True and "BBB" in (r2.get("data") or "")

    # 前两次结果不同 = 有进展, 第 3 次仍允许执行 (不能把正常多关键词搜索挡死)
    r3 = await tr._handle_search_files(_args(tmp_path, "CCC"))
    assert r3.get("ok") is True, f"结果在变化时不应拦截: {r3!r}"


@pytest.mark.asyncio
async def test_session_isolation(tmp_path):
    (tmp_path / "a.ipynb").write_text("{}")

    _reset()
    for pat in ("^N1", "^N2"):
        await tr._handle_search_files(_args(tmp_path, pat, sid="s1"))
    r_s1 = await tr._handle_search_files(_args(tmp_path, "^N3", sid="s1"))
    assert r_s1.get("ok") is False

    # s2 独立桶: 两次 no-match 后才拦, 第一次必须放行
    r_s2_first = await tr._handle_search_files(_args(tmp_path, "^N1", sid="s2"))
    assert r_s2_first.get("ok") is True, f"s2 不应继承 s1 的循环状态: {r_s2_first!r}"
    _reset()
