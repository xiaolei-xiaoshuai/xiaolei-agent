# tests/regress/test_regress_thinking_records_persist.py
"""P0-7 守卫: 逐轮思考落盘 —— 数据库 thinking 表 + 账本 role="thinking" +
session artifact reasoning.md (<thinking>…</thinking> 包裹)。

根因 (2026-11-30 ARC-14 d9635dff 取证): LLM 的中间思考文本在数据库 / 账本 /
session 目录三层**全部没记录** (DB messages 只有 3 条收尾自述且 model=None,
账本 llm_round 只有 {phase,step,round,elapsed_s} 标记, conversation_log 的
[assistant] 块全空) —— 事后复盘"它是怎么想的"只能从工具命令形状反推。
用户拍板: 思考记录必须在 ~/.xiaolei (数据库 + session) 里, 像 <thinking>… 格式。

守卫目标 (hermetic: 全部走 _hermetic_environment 重定向的 tmp, 不碰生产)：
  A. DB thinking 表 (record_thinking / get_thinking):
     1) 写一行, 读回含 <thinking> 包裹 + round/model 列；
     2) 空会话 get_thinking → []；
  B. react_core._thinking_persist (调用点三层写):
     3) 默认开 → thinking 表 + 账本行 + artifact 三处都有, 内容是 <thinking> 包裹；
     4) XIAOLEI_THINKING_LOG=0 → 三层都不写 (回滚开关)；
     5) XIAOLEI_THINKING_ENTRY_CAP=50 → 截断带标记；
     6) 无 session_id → 三层都不写；
     7) DB 侧炸掉 → 不外抛, 且账本行照写 (三层独立)；
  C. session_manager.append_artifact:
     8) 二次追加是"加在后面", 头只建一次 (record_artifact 是整文件覆盖, 不可用)；
  D. 源码结构钉 (防回退):
     9) react_core 在 reasoning 提取后有 _thinking_persist 调用点 + mock/JSON 守卫；
     10) task_continuation 续接回放剔除 thinking 行；
     11) messages 表 role CHECK 约束没被放宽 (thinking 不走 messages 表)。
旧实现必红: thinking 表不存在 / 无调用点 / thinking 行灌进续接上下文。
"""
import json
import sqlite3
import types

import pytest

import core.memory.conversation_ledger as cl
import core.memory.session_db_standard as sdb
import core.memory.session_manager as sm
import core.multi_agent_v2.agents.react_core as rc

SID = "ts-thinking-001"


def _ctx(**over):
    base = dict(
        _session_id=SID,
        react_depth=7,
        last_usage={"model": "deepseek-chat", "prompt_tokens": 10, "completion_tokens": 2},
        user_id="u-think",
        task_description="思考落盘测试",
    )
    base.update(over)
    return types.SimpleNamespace(**base)


@pytest.fixture
def _ledger_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
    cl._recent_writes.clear()
    yield
    cl._recent_writes.clear()


@pytest.fixture
def _sm_tmp(tmp_path, monkeypatch):
    """hermetic SessionManager: session_root 指 tmp, 新实例, get_session_manager 换掉。"""
    root = tmp_path / "sessions"
    monkeypatch.setattr(sm, "session_root", lambda: root)
    inst = sm.SessionManager()
    inst.create_session("思考落盘测试")
    monkeypatch.setattr(sm, "get_session_manager", lambda: inst)
    yield inst


# ── A. DB thinking 表 ──


def test_a1_record_and_get_thinking_roundtrip():
    db = sdb.StandardSessionDB()
    wrapped = "<thinking>\n第 8 轮: 5x5 窗口沿对角线扫, 参照块在 [7:12,9:14]。\n</thinking>"
    rid = db.record_thinking(SID, 8, "deepseek-chat", wrapped)
    assert isinstance(rid, int)
    rows = db.get_thinking(SID)
    assert len(rows) == 1
    r = rows[0]
    assert r["round"] == 8
    assert r["model"] == "deepseek-chat"
    assert r["content"].startswith("<thinking>") and r["content"].endswith("</thinking>")


def test_a2_get_thinking_unknown_session_empty():
    db = sdb.StandardSessionDB()
    assert db.get_thinking("no-such-session-zzz") == []


# ── B. _thinking_persist 三层写 ──


def test_b1_default_on_writes_all_three_layers(_ledger_tmp, _sm_tmp):
    rc._thinking_persist(_ctx(), "第 8 轮: 先读 puzzle.json 找 5x5 图案块。")
    # ① DB
    rows = sdb.StandardSessionDB().get_thinking(SID)
    assert len(rows) == 1 and rows[0]["content"].startswith("<thinking>")
    assert rows[0]["round"] == 8 and rows[0]["model"] == "deepseek-chat"
    # ② 账本
    entries = [e for e in cl._iter_entries("u-think") if e.get("role") == "thinking"]
    assert len(entries) == 1
    payload = json.loads(entries[0]["content"])
    assert payload["round"] == 8
    assert payload["thinking"].startswith("<thinking>")
    # ③ artifact
    art = _sm_tmp._current["dir"] / "artifacts" / "reasoning.md"
    assert art.exists()
    body = art.read_text(encoding="utf-8")
    assert "## Round 8" in body and "<thinking>" in body


def test_b2_gate_off_writes_nothing(monkeypatch, _ledger_tmp, _sm_tmp):
    monkeypatch.setenv("XIAOLEI_THINKING_LOG", "0")
    rc._thinking_persist(_ctx(), "应被门控掉")
    assert sdb.StandardSessionDB().get_thinking(SID) == []
    assert [e for e in cl._iter_entries("u-think") if e.get("role") == "thinking"] == []
    art = _sm_tmp._current["dir"] / "artifacts" / "reasoning.md"
    assert not art.exists()


def test_b3_entry_cap_truncates_with_marker(monkeypatch, _ledger_tmp, _sm_tmp):
    monkeypatch.setenv("XIAOLEI_THINKING_ENTRY_CAP", "50")
    rc._thinking_persist(_ctx(), "长思考" * 200)
    row = sdb.StandardSessionDB().get_thinking(SID)[0]
    assert "思考截断" in row["content"]
    assert "长思考" * 200 not in row["content"]


def test_b6_no_session_id_writes_nothing(monkeypatch, _ledger_tmp, _sm_tmp):
    rc._thinking_persist(_ctx(_session_id="", session_id=""), "没有 sid")
    assert sdb.StandardSessionDB().get_thinking(SID) == []
    art = _sm_tmp._current["dir"] / "artifacts" / "reasoning.md"
    assert not art.exists()


def test_b7_db_blowup_does_not_propagate_ledger_still_writes(
    monkeypatch, _ledger_tmp, _sm_tmp
):
    def _boom(self, *a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(sdb.StandardSessionDB, "record_thinking", _boom)
    # 不外抛
    rc._thinking_persist(_ctx(), "DB 挂了也得留账本")
    entries = [e for e in cl._iter_entries("u-think") if e.get("role") == "thinking"]
    assert len(entries) == 1
    assert "DB 挂了也得留账本" in json.loads(entries[0]["content"])["thinking"]


# ── C. append_artifact ──


def test_c8_append_artifact_appends_not_overwrites(_sm_tmp):
    d = _sm_tmp._current["dir"]
    _sm_tmp.append_artifact("reasoning", "## Round 1\n\n<thinking>一</thinking>\n\n---\n\n")
    _sm_tmp.append_artifact("reasoning", "## Round 2\n\n<thinking>二</thinking>\n\n---\n\n")
    body = (d / "artifacts" / "reasoning.md").read_text(encoding="utf-8")
    assert body.index("Round 1") < body.index("Round 2"), "追加必须在后面"
    assert body.count("# reasoning") == 1, "头只建一次"


# ── D. 源码结构钉 ──


def test_d9_call_site_after_reasoning_extraction_with_guards():
    src = open(rc.__file__, encoding="utf-8").read()
    i_reason = src.index("_extract_reasoning_from_reply(reply)")
    i_call = src.index("_thinking_persist(ctx, _thinking_text)")
    assert i_reason < i_call, "调用点必须在 reasoning 提取之后"
    # mock / 纯 JSON 回复不落盘
    seg = src[i_reason:i_call]
    assert "is_mock" in seg or "is_mock" in src[i_call - 400: i_call + 200]
    assert 'startswith("[LLM_MOCK]")' in src[i_reason:i_call + 600]


def test_d10_continuation_excludes_thinking_lines():
    import core.memory.task_continuation as tc

    src = open(tc.__file__, encoding="utf-8").read()
    assert 'in ("llm_round", "thinking")' in src, "续接回放必须剔除 thinking 机器行"


def test_d11_messages_role_check_not_loosened_for_thinking():
    db = sdb.StandardSessionDB()
    with pytest.raises(sqlite3.IntegrityError):
        db.record_message(SID, "thinking", "thinking 不走 messages 表")
    # 且 thinking 行确实落在独立表
    assert db.get_thinking(SID) == []


# ---------------------------------------------------------------------------
# E. 提示词侧 (thinking_lite): /think 没开但落盘门开着 → 注入 1–3 句轻量思考指令,
#    让普通模型把推理说出口, _thinking_persist 才有实质内容可记。
#    与落盘共用 XIAOLEI_THINKING_LOG 一个开关 (关落盘 = 撤指令, 不错位)。
# ---------------------------------------------------------------------------

def test_e12_thinking_lite_module_exists():
    """system/thinking_lite.txt 存在且可被 builder 加载, 内容是轻量版 (非四问框架)。"""
    from core.multi_agent_v2.prompts.builder import get_builder

    content = get_builder().load("system/thinking_lite")
    assert "<thinking>" in content
    # 轻量: 要求"1–3 句", 不含完整框架的"四个问题"
    assert "四个问题" not in content
    assert len(content) < 500, "thinking_lite 必须保持简短 (≤500 字符)"


def test_e13_lite_branch_mutually_exclusive_with_full():
    """结构钉: thinking_lite 挂在 thinking_mode 的 elif 上 —— 完整框架开时绝不叠 lite。"""
    src = open(rc.__file__, encoding="utf-8").read()
    pat = ('if getattr(ctx, "thinking_mode", False):\n'
           '            modules.append("thinking")\n'
           '        elif _thinking_log_enabled():')
    assert pat in src, "thinking_lite 必须 elif 于 thinking_mode 分支 (互斥, 完整框架优先)"


def test_e14_thinking_log_gate_default_on():
    """XIAOLEI_THINKING_LOG 未设 → 默认 on (落盘 + lite 指令都开)。"""
    import os

    os.environ.pop("XIAOLEI_THINKING_LOG", None)
    assert rc._thinking_log_enabled() is True


def test_e15_thinking_log_gate_off_values():
    """0/off/false = 关 (回滚旧行为), 其余值 = 开。"""
    import os

    for v in ("0", "off", "false", "FALSE", " Off"):
        os.environ["XIAOLEI_THINKING_LOG"] = v
        try:
            assert rc._thinking_log_enabled() is False, v
        finally:
            os.environ.pop("XIAOLEI_THINKING_LOG", None)
    os.environ["XIAOLEI_THINKING_LOG"] = "on"
    assert rc._thinking_log_enabled() is True
    os.environ.pop("XIAOLEI_THINKING_LOG", None)


# ---------------------------------------------------------------------------
# F. 哨兵垃圾不进落盘 (真机 9fcaa9cd 暴露): 空 content 的 JSON 工具调用回复
#    → _safe_extract 返 \u0000JSON_EMPTY_REPLY, 不以 "{" 开头躲过调用点过滤,
#    旧实现整条落进 DB/账本/artifact。
# ---------------------------------------------------------------------------

def test_f16_pure_sentinel_writes_nothing(_ledger_tmp, _sm_tmp):
    """整条就是提取失败哨兵 → 三层都不记 (没有真思考就不落)。旧实现必红: DB 会有 1 行。"""
    rc._thinking_persist(_ctx(), rc._JSON_EMPTY_REPLY)
    assert sdb.StandardSessionDB().get_thinking(SID) == []
    assert [e for e in cl._iter_entries("u-think") if e.get("role") == "thinking"] == []
    art = _sm_tmp._current["dir"] / "artifacts" / "reasoning.md"
    assert not art.exists()


def test_f17_sentinel_fragment_stripped_real_content_kept(_ledger_tmp, _sm_tmp):
    """哨兵被拼进真思考文本 → 只剔哨兵, 真内容照落 (子串剔除语义)。"""
    rc._thinking_persist(_ctx(), f"{rc._JSON_EMPTY_REPLY} 下一步读 puzzle.json")
    rows = sdb.StandardSessionDB().get_thinking(SID)
    assert len(rows) == 1
    assert "JSON_EMPTY_REPLY" not in rows[0]["content"]
    assert "\u0000" not in rows[0]["content"]
    assert "下一步读 puzzle.json" in rows[0]["content"]


# ---------------------------------------------------------------------------
# G. model 列回退 (11-30 真机遗留): 上游不带 usage 的模型 (agnes-flash 等)
#    last_usage.model 为空 → thinking 表/讫行/行头全落 "?"。
#    修法: LLM 调用点同步 ctx.last_model, 落盘回退取它; last_usage.model 优先。
# ---------------------------------------------------------------------------

def test_g18_model_falls_back_to_last_model(_ledger_tmp, _sm_tmp):
    """last_usage 缺失但 ctx.last_model 有值 → DB model 列 + artifact 行头都用它。"""
    ctx = _ctx(last_usage=None, last_model="agnes-3.0-flash")
    rc._thinking_persist(ctx, "第 2 轮: 交叉核对文件与运行输出。")
    rows = sdb.StandardSessionDB().get_thinking(SID)
    assert len(rows) == 1
    assert rows[0]["model"] == "agnes-3.0-flash"
    art = _sm_tmp._current["dir"] / "artifacts" / "reasoning.md"
    assert art.exists()
    assert "## Round 8 · agnes-3.0-flash" in art.read_text(encoding="utf-8")
    # 账本 thinking 行同样带 model (在 JSON payload 里, 非 entry 顶层)
    entries = [e for e in cl._iter_entries("u-think") if e.get("role") == "thinking"]
    assert entries
    assert json.loads(entries[0]["content"])["model"] == "agnes-3.0-flash"


def test_g19_usage_model_wins_over_last_model(_ledger_tmp, _sm_tmp):
    """上游带了 usage.model 时优先用后端实报的模型名 (可能是 failover 后的真名), 不回退。"""
    ctx = _ctx(
        last_usage={"model": "agnes-3.0-flash-real", "prompt_tokens": 1, "completion_tokens": 1},
        last_model="agnes-3.0-flash",
    )
    rc._thinking_persist(ctx, "第 8 轮: 验证通过。")
    rows = sdb.StandardSessionDB().get_thinking(SID)
    assert len(rows) == 1
    assert rows[0]["model"] == "agnes-3.0-flash-real"


def test_g20_call_sites_keep_ctx_last_model_current():
    """结构守卫: 两处 LLM 调用点都把本轮模型名同步进 ctx.last_model (failover 换模后不串轮)。"""
    import inspect

    src = inspect.getsource(rc)
    # 主循环调用点: get_model() → adjust_params 之前落 ctx.last_model
    assert "ctx.last_model = _model_name\n" in src
    # LLM 恢复重试环: 每轮同步 (failover 可能换模)
    assert "ctx.last_model = _model_name_r\n" in src
    # 回退点: _thinking_persist 与讫行 ledger 都读 last_model
    assert 'model = str(getattr(ctx, "last_model", "") or "")' in src


def test_e16_lite_instructs_structured_verbalized_frame():
    """thinking_lite 升级钉: 任务开始交代 目标/还缺, 复杂决策带 风险 ——
    非思考型模型的"出声推理"有结构骨架, 落盘才有可复盘的 CoT 形。"""
    from core.multi_agent_v2.prompts.builder import get_builder

    txt = get_builder().load("system/thinking_lite")
    for kw in ("目标", "还缺", "风险", "<thinking>"):
        assert kw in txt, f"thinking_lite 缺关键词 {kw!r}"
    assert len(txt) <= 500, "lite 必须轻量 (≤500 字), 别把完整四问框架塞进常驻 prompt"
