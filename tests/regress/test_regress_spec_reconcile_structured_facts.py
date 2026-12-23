"""回归守卫: P0 (2026-12-06) spec_reconcile 结构化分类 + continuation popup 结构化 FACTS.

## 钉住的行为

1. `_spec_token_present`：单条 spec token 是否落地 + 缺失原因分类
   (present / cross_repo / sub_path / regex_garbage / system_self_ref / not_found)。
2. `build_spec_snapshot`：在快照里记录 `sources` (per-token 来源类型 flag/path/code/feature)。
3. `spec_reconcile`：返回结构化 `classified` [{category, token, source, found}]，既有字段
   (implemented / missing_in_deliverable / tested / verdict) 保持不变，不回归。
4. `_handle_spec_reconcile`：通过 ok() metadata 结构化输出，metadata.fail_detail 为
   未落地项的 {category, token, source, found}；PASS/NO_SPEC 时 fail_detail 为空。
5. `_attach_verification_blocked`：弹窗 description 增加
   ① spec_reconcile 结构化 FAIL 列表（【规格缺项】 token(category)），
   ② agent 上一轮动作摘要（【上一轮动作】），
   ③ 「继续修复」会做什么（针对缺项下一步）；无 spec_snapshot 时不崩溃、降级兜底。
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    SPEC_CAT_CROSS_REPO,
    SPEC_CAT_NOT_FOUND,
    SPEC_CAT_PRESENT,
    SPEC_CAT_REGEX_GARBAGE,
    SPEC_CAT_SUB_PATH,
    SPEC_CAT_SYSTEM_SELF_REF,
    _spec_token_present,
    _spec_token_source,
    build_spec_snapshot,
    spec_reconcile,
)
from core.multi_agent_v2.agents.react_core import _attach_verification_blocked  # noqa: E402
from core.multi_agent_v2.tools.tool_registry import _handle_spec_reconcile  # noqa: E402

# 任务书里用反引号包住路径/代码，才会被 _SPEC_ITEM_TOKEN_RE 抽成 items（"输出写入"本身
# 不是触发词，必须反引号或 --flag）。`calc` → feature 源，`app/result.json` → path 源，
# --dry → flag 源。
TASK = "实现函数 `calc`，输出写入 `app/result.json`，支持 --dry 选项。"


# ── ① _spec_token_present 单条落地判定（bool）+ 来源分类 ──────────────

def test_spec_token_present_found_in_text():
    """token 出现在交付物文本里 → True。"""
    assert _spec_token_present("calc", "已实现函数 calc 支持加法。") is True


def test_spec_token_present_text_miss_is_false():
    """token 未出现在文本里 → False。"""
    assert _spec_token_present("dashboard", "交付物只写了 calc") is False


def test_spec_token_flag_no_repo_root_degrades_text_match():
    """--dry 无 repo_root 时退化为文本子串匹配。"""
    assert _spec_token_present("--dry", "支持 --dry 选项") is True
    assert _spec_token_present("--dry", "未落地") is False


def test_spec_token_flag_with_repo_root_searches_code(tmp_path):
    """--flag 有 repo_root 时搜代码文件里的旗名（子串命中即已实现）。"""
    (tmp_path / "cli.py").write_text("if args.dry: print('dry')", encoding="utf-8")
    assert _spec_token_present("--dry", "whatever", str(tmp_path)) is True
    (tmp_path / "cli.py").write_text("print('hello')", encoding="utf-8")
    assert _spec_token_present("--dry", "whatever", str(tmp_path)) is False


def test_spec_token_path_exists_is_true(tmp_path):
    """文件路径类 token 存在 → True。"""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("print(1)", encoding="utf-8")
    assert _spec_token_present("pkg/mod.py", "whatever", str(tmp_path)) is True


def test_spec_token_path_missing_is_false(tmp_path):
    """文件路径类 token 不存在 → False。"""
    assert _spec_token_present("pkg/ghost.py", "whatever", str(tmp_path)) is False


def test_spec_token_source_classification():
    """_spec_token_source 把 token 分为 flag/path/code/feature。"""
    assert _spec_token_source("--dry") == "flag"
    assert _spec_token_source("app/result.json") == "path"
    assert _spec_token_source("`calc`") == "code"
    assert _spec_token_source("calc") == "feature"


# ── ② build_spec_snapshot 记录 sources ──────────────────────────────────

def test_build_spec_snapshot_records_sources():
    """快照带 sources，每条 item 映射来源类型。"""
    snap = build_spec_snapshot(TASK)
    assert "sources" in snap and isinstance(snap["sources"], dict)
    sources = snap["sources"]
    # --dry → flag，`app/result.json` → path，`calc` → feature
    assert sources.get("--dry") == "flag", sources
    assert sources.get("app/result.json") == "path", sources
    assert sources.get("calc") == "feature", sources
    # 任意 item 都有来源记录
    for it in snap["items"]:
        assert it in sources, f"{it} 缺 sources 记录"


# ── ③ spec_reconcile classified / fail_detail ───────────────────────────

def test_spec_reconcile_returns_classified():
    """spec_reconcile 返回 classified；落地项 present，缺项带原因分类。"""
    snap = build_spec_snapshot(TASK)
    rep = spec_reconcile(
        snap,
        "已实现函数 calc。",  # calc 落地；app/result.json、--dry 未落地
    )
    assert "classified" in rep and isinstance(rep["classified"], list)
    by_token = {e["token"]: e for e in rep["classified"]}
    assert by_token["calc"]["found"] is True
    assert by_token["calc"]["category"] == SPEC_CAT_PRESENT
    assert by_token["app/result.json"]["found"] is False
    assert by_token["app/result.json"]["category"] == SPEC_CAT_SUB_PATH
    assert by_token["--dry"]["found"] is False
    assert by_token["--dry"]["category"] == SPEC_CAT_NOT_FOUND
    # 既有字段不回归
    assert "implemented" in rep and "calc" in rep["implemented"]
    assert "missing_in_deliverable" in rep and "app/result.json" in rep["missing_in_deliverable"]
    assert rep["verdict"] == "FAIL"


def test_spec_reconcile_pass_has_no_fail_detail():
    """全部落地 → classified 全 present，fail_detail 为空，verdict PASS。"""
    snap = build_spec_snapshot("实现 `calc`。")
    rep = spec_reconcile(snap, "已实现 calc。")
    assert rep["verdict"] == "PASS"
    assert all(e["found"] for e in rep["classified"])
    fail_detail = [e for e in rep["classified"] if not e["found"]]
    assert fail_detail == []


def test_spec_reconcile_nospec_no_classified():
    """无 spec → NO_SPEC，classified 为空（早期返回分支不带 classified 键）。"""
    rep = spec_reconcile(None, "任意文本")
    assert rep["verdict"] == "NO_SPEC"
    assert rep.get("classified", []) == []


# ── ④ _handle_spec_reconcile 结构化 metadata 输出 ───────────────────────

def _make_ctx(snap, final_answer: str, tool_results=None):
    return SimpleNamespace(
        spec_snapshot=snap,
        final_answer=final_answer,
        tool_results=tool_results or [],
        interrupted=False,
        _verification_blocked_retries=0,
        _verification_blocked=False,
        _is_subagent=False,
        clarification_options=None,
        clarification_question=None,
        last_error="",
        exit_reason="",
    )


def _run_handle(snap, final_answer: str, tool_results=None):
    ctx = _make_ctx(snap, final_answer, tool_results)
    res = asyncio.run(_handle_spec_reconcile({}, ctx))
    return res, ctx


def test_handle_spec_reconcile_fail_metadata_has_fail_detail():
    """FAIL 时 metadata.fail_detail 为未落地项的 {category, token, source, found}。"""
    snap = build_spec_snapshot("实现 `calc`，写入 `app/result.json`，支持 --dry。")
    res, _ = _run_handle(snap, "只写了 calc，没写 result.json。")
    assert res["ok"] is True
    md = res["metadata"]
    assert md["verdict"] == "FAIL"
    fd = md["fail_detail"]
    assert isinstance(fd, list) and len(fd) >= 1
    result_json = next(e for e in fd if e["token"] == "app/result.json")
    assert result_json["found"] is False
    assert result_json["category"] == SPEC_CAT_SUB_PATH
    assert result_json["source"] == "path"
    assert "token" in result_json and "category" in result_json and "source" in result_json and "found" in result_json
    # data 里仍保留人话
    assert "FAIL" in res["data"] or "FAIL" in res.get("title", "")


def test_handle_spec_reconcile_pass_fail_detail_empty():
    """PASS 时 metadata.fail_detail 为空。"""
    snap = build_spec_snapshot("实现 `calc`。")
    res, _ = _run_handle(snap, "已实现 calc。")
    md = res["metadata"]
    assert md["verdict"] == "PASS"
    assert md["fail_detail"] == []


def test_handle_spec_reconcile_nospec_fail_detail_empty():
    """NO_SPEC 时 metadata.fail_detail 为空，不崩。"""
    res, _ = _run_handle(None, "任意文本")
    md = res["metadata"]
    assert md["verdict"] == "NO_SPEC"
    assert md["fail_detail"] == []


# ── ⑤ _attach_verification_blocked 结构化 FACTS ─────────────────────────

def _popup_ctx(snap=None, final_answer="验证通过", tool_results=None):
    return SimpleNamespace(
        spec_snapshot=snap,
        final_answer=final_answer,
        tool_results=tool_results or [],
        last_error="",
        exit_reason="",
        interrupted=False,
        _verification_blocked_retries=0,
        _verification_blocked=False,
        _is_subagent=False,
        clarification_options=None,
        clarification_question=None,
    )


def test_attach_verification_blocked_description_has_spec_fail_list():
    """spec_snapshot 有缺项时，description 含【规格缺项】 token(category)。"""
    snap = build_spec_snapshot(TASK)
    ctx = _popup_ctx(snap, final_answer="只写了 calc。")
    _attach_verification_blocked(ctx, "verification_failed", "3/5 仍红")
    desc = ctx.clarification_options[0]["description"]
    assert "【规格缺项】" in desc, desc
    assert "app/result.json(sub_path)" in desc, desc


def test_attach_verification_blocked_description_has_last_action():
    """tool_results 里有上一轮动作时，description 含【上一轮动作】。"""
    snap = build_spec_snapshot("实现 `calc`。")
    tool_results = [
        {
            "tool_call": {"name": "write_file", "arguments": {"path": "app/x.py", "content": "print(1)"}},
            "success": True,
            "result": {},
            "quality": {},
        }
    ]
    ctx = _popup_ctx(snap, final_answer="已写。", tool_results=tool_results)
    _attach_verification_blocked(ctx, "verification_failed", "x")
    desc = ctx.clarification_options[0]["description"]
    assert "【上一轮动作】" in desc, desc
    assert "write_file" in desc, desc


def test_attach_verification_blocked_description_has_continue_fix():
    """description 含「继续修复」会做什么的下一步。"""
    ctx = _popup_ctx(None, "验证通过")
    _attach_verification_blocked(ctx, "verification_failed", "x")
    desc = ctx.clarification_options[0]["description"]
    assert "按验证器证据" in desc or "针对缺项" in desc, desc


def test_attach_verification_blocked_no_spec_no_crash():
    """无 spec_snapshot 时不崩溃，弹窗照常挂，FAIL 列表为空。"""
    ctx = _popup_ctx(None, "验证通过")
    _attach_verification_blocked(ctx, "verification_stale", "红了改了文件")
    opts = ctx.clarification_options
    assert opts and len(opts) == 2
    assert ctx.clarification_options[0]["action"] == "accepted"
    assert ctx.interrupted is False
