"""回归守卫: spec_reconcile 垃圾 token 过滤 + 目录/符号存在性检查 (2026-12-07)。

来源: 真机 12-07 连续三轮撞「规格对账未过」墙 —— 今天没解决任何问题，
就是换了一组垃圾 token 又撞一遍。四类漏网:
  A) 多词命令 (`npm run build` / `ls agent-service/app/eval/` / `go test ./...`)
     被反引号切出后照旧当验收基准 —— 旧 _EVIDENCE_SHELL_TOKENS 只精确匹配
     裸动词名, 挡不住「动词 + 参数」形态;
  B) CJK 条件/括号碎片 (`（若已存在则` / `如果已存在则跳过`) —— 旧
     _NARRATIVE_TOKEN_RE 无 若/则/（ 覆盖;
  C) 目录 token (`docs/bot-mode/`) —— 旧 _file_exists 只认 isfile +
     filenames, 目录永远判缺;
  D) 裸符号 token (`plan_bot_replies`) —— 旧存在性检查只查
     os.path.isfile(符号名), 函数名永远判缺; 且 _flag_implemented
     生产上因 repo_root 零传全是死码。

修法 (middleware.py):
  - _NARRATIVE_TOKEN_RE 加行首锚点 `^[（(若则]` / `^如果`;
  - 新增 _EVIDENCE_COMMAND_RE 挡「动词 + 至少一个参数」的多词命令;
  - is_actionable_spec_token 统一在剥掉外层反引号后的 core 上跑判定;
  - _file_exists 支持目录 (isdir + dirnames 命中);
  - 新增 _SPEC_SYMBOL_RE / _iter_code_files(剪枝) / _symbol_implemented(词边界),
    _flag_implemented 从 rglob(含 node_modules) 改为剪枝 walk;
  - _spec_token_present 加符号分支 (字面缺失 + repo_root 时搜代码词边界);
  - 生产 6 调用点接通 repo_root=os.getcwd()。

本守卫: A 抽取过滤 / B 目录存在性 / C 符号存在性 / D 调用点接线源码守卫 /
E 用户现场端到端(正例 + 反例)。
"""
import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.agents.spec_evidence as mw  # noqa: E402
from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    build_spec_snapshot,
    is_actionable_spec_token,
    spec_reconcile,
)


# ───────────────────────────────────────────────────────────────
# A) 垃圾 token 抽取过滤
# ───────────────────────────────────────────────────────────────

class TestGarbageTokenExtraction:
    """多词命令 + CJK 条件碎片 不得进入 spec items; 真功能 token 保留。"""

    def test_multitoken_commands_filtered(self):
        assert is_actionable_spec_token("npm run build") is False
        assert is_actionable_spec_token("npm run build && npm test") is False
        assert is_actionable_spec_token("ls agent-service/app/eval/") is False
        assert is_actionable_spec_token("git status") is False
        assert is_actionable_spec_token("cat README.md") is False
        assert is_actionable_spec_token("go test ./...") is False
        assert is_actionable_spec_token("python -m pytest") is False

    def test_bare_verb_still_filtered(self):
        # 既有 _EVIDENCE_SHELL_TOKENS 精确匹配口径不变
        assert is_actionable_spec_token("grep") is False
        assert is_actionable_spec_token("pytest") is False

    def test_cjk_conditional_fragments_filtered(self):
        assert is_actionable_spec_token("（若已存在则") is False
        assert is_actionable_spec_token("（若已存在则跳过）") is False
        assert is_actionable_spec_token("如果已存在则跳过") is False
        # 带外层反引号也要滤（行首锚点在剥引号后的 core 上跑）
        assert is_actionable_spec_token("（若已存在则`") is False

    def test_legit_tokens_kept(self):
        assert is_actionable_spec_token("--dry") is True
        assert is_actionable_spec_token("activity.review") is True
        assert is_actionable_spec_token("app/tools/admin.yaml") is True
        assert is_actionable_spec_token("plan_bot_replies") is True
        assert is_actionable_spec_token("docs/bot-mode/") is True
        assert is_actionable_spec_token("深色模式") is True
        # 短词 golang 不误伤（go + 非空白, 不命中命令形态）
        assert is_actionable_spec_token("golang") is True

    def test_snapshot_extraction_user_scenario(self):
        task = (
            "实现 `plan_bot_replies` 函数, 在 `docs/bot-mode/` 下写验收清单, "
            "支持 `run <name> --dry` 模式。"
            "上次验证: `npm run build` 通过, `ls agent-service/app/eval/` "
            "确认目录, `（若已存在则` 跳过, `如果已存在则跳过`, "
            "`go test ./...` 全绿, 参考 `app/tools/admin.yaml` 与 `golang`。"
        )
        snap = build_spec_snapshot(task)
        items = set(snap["items"])
        # 垃圾全滤
        assert "npm run build" not in items
        assert "ls agent-service/app/eval/" not in items
        assert "（若已存在则" not in items
        assert "go test ./..." not in items
        # 真功能保留; `run <name> --dry` 收敛为 --dry
        assert "plan_bot_replies" in items
        assert "docs/bot-mode/" in items
        assert "--dry" in items
        assert "run <name> --dry" not in items
        assert "app/tools/admin.yaml" in items


# ───────────────────────────────────────────────────────────────
# B) 目录 token 存在性
# ───────────────────────────────────────────────────────────────

class TestDirTokenExistence:
    def test_dir_token_found(self, tmp_path):
        (tmp_path / "docs" / "bot-mode").mkdir(parents=True)
        assert mw._file_exists("docs/bot-mode/", str(tmp_path)) is True
        # 无尾斜杠同样命中
        assert mw._file_exists("docs/bot-mode", str(tmp_path)) is True

    def test_absent_dir_false(self, tmp_path):
        (tmp_path / "docs").mkdir()
        assert mw._file_exists("docs/not-here/", str(tmp_path)) is False

    def test_file_token_behavior_unchanged(self, tmp_path):
        (tmp_path / "bot_group.py").write_text("x = 1\n", encoding="utf-8")
        assert mw._file_exists("bot_group.py", str(tmp_path)) is True
        assert mw._file_exists("missing.py", str(tmp_path)) is False


# ───────────────────────────────────────────────────────────────
# C) 裸符号 token 存在性
# ───────────────────────────────────────────────────────────────

class TestSymbolExistence:
    def test_symbol_found_in_code(self, tmp_path):
        (tmp_path / "bot_group.py").write_text(
            "def plan_bot_replies():\n    return []\n", encoding="utf-8"
        )
        assert mw._spec_token_present(
            "plan_bot_replies", "无关正文（不逐字提符号）", str(tmp_path)
        ) is True

    def test_word_boundary_prevents_substring(self, tmp_path):
        (tmp_path / "a.py").write_text("def plan_bot_replies(): pass\n",
                                       encoding="utf-8")
        # `replies` 不得被 plan_bot_replies 误命中
        assert mw._spec_token_present("replies", "", str(tmp_path)) is False

    def test_longer_symbol_not_satisfied_by_shorter(self, tmp_path):
        (tmp_path / "a.py").write_text("def plan_bot_replies_v2(): pass\n",
                                       encoding="utf-8")
        assert mw._spec_token_present(
            "plan_bot_replies", "", str(tmp_path)
        ) is False

    def test_literal_mention_enough_without_repo_root(self):
        assert mw._spec_token_present(
            "plan_bot_replies", "已实现 plan_bot_replies 函数", None
        ) is True
        assert mw._spec_token_present("plan_bot_replies", "没提", None) is False

    def test_short_word_never_triggers_symbol_search(self, tmp_path):
        # 4 字符的 test 区分度太低, 不走符号搜索 → 字面缺失即 False
        (tmp_path / "a.py").write_text("test = 1\n", encoding="utf-8")
        assert mw._spec_token_present("test", "无关", str(tmp_path)) is False

    def test_flag_search_prunes_node_modules(self, tmp_path):
        (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
        (tmp_path / "node_modules" / "pkg" / "x.py").write_text("--dry here\n",
                                                                 encoding="utf-8")
        (tmp_path / "cli.py").write_text("def run(): pass\n", encoding="utf-8")
        assert mw._flag_implemented("--dry", str(tmp_path)) is False
        (tmp_path / "cli.py").write_text("flags = ['--dry']\n", encoding="utf-8")
        assert mw._flag_implemented("--dry", str(tmp_path)) is True


# ───────────────────────────────────────────────────────────────
# D) 生产调用点接通 repo_root（源码结构守卫）
# ───────────────────────────────────────────────────────────────

def _norm(rel_path):
    src = (PROJECT_ROOT / rel_path).read_text(encoding="utf-8")
    return re.sub(r"\s+", " ", src)


class TestCallSiteWiring:
    def test_update_goal_gate_has_repo_root_and_evidence(self):
        src = _norm("core/multi_agent_v2/tools/tool_registry.py")
        assert "spec_verify(_snap, _evidence, _goal_deliverable_text(ctx), os.getcwd())" in src, \
            "update_goal 前置门必须接通 repo_root + 证据面对账 (SpecEvidence)"

    def test_spec_reconcile_tool_has_repo_root_and_evidence(self):
        src = _norm("core/multi_agent_v2/tools/tool_registry.py")
        assert "spec_verify(_snap, _evidence, _sr_deliverable(ctx), os.getcwd())" in src, \
            "spec_reconcile 工具(agent 自查对账)必须同口径（含证据面）"

    def test_trim_invariant_has_repo_root_and_evidence(self):
        src = _norm("core/multi_agent_v2/agents/react_core.py")
        assert "spec_reconcile(spec_snapshot, deliverable_text, repo_root=os.getcwd(), evidence=_evidence)" in src, \
            "裁剪留痕记录必须同口径（含证据面）"

    def test_popup_fail_detail_has_repo_root_and_evidence(self):
        src = _norm("core/multi_agent_v2/agents/react_core.py")
        _needle = ("spec_reconcile(snap, str(_deliverable_text(ctx) or \"\"), "
                   "repo_root=os.getcwd(), evidence=_evidence)")
        assert _needle in src, \
            "弹窗 FAIL 列表必须与 update_goal 门同口径（含证据面，否则弹窗列的门已放行的项）"

    def test_qc_progress_has_repo_root_and_evidence(self):
        src = _norm("core/multi_agent_v2/agents/react_core.py")
        assert "spec_progress(_spec_snap, _deliverable_text(ctx), repo_root=os.getcwd(), evidence=_spec_evidence_now)" in src, \
            "QC prompt 的跨轮 spec 进展必须同口径（含证据面）"

    def test_outer_loop_progress_has_repo_root_and_evidence(self):
        src = _norm("core/multi_agent_v2/agents/react_core.py")
        _needle = ("spec_progress(getattr(ctx, \"spec_snapshot\", None), "
                   "_deliverable_text(ctx), repo_root=os.getcwd(), evidence=_spec_evidence)")
        assert _needle in src, "外层循环进展信号必须同口径（含证据面）"


# ───────────────────────────────────────────────────────────────
# E) 用户现场端到端（正例 / 反例）
# ───────────────────────────────────────────────────────────────

_TASK = (
    "实现 `plan_bot_replies` 函数, 在 `docs/bot-mode/` 下写验收清单, "
    "支持 `run <name> --dry` 模式。"
    "上次验证: `npm run build` 通过, `（若已存在则` 跳过。"
)


def _make_repo(tmp_path, with_flag=True):
    (tmp_path / "docs" / "bot-mode").mkdir(parents=True)
    (tmp_path / "bot_group.py").write_text(
        "def plan_bot_replies():\n    return []\n", encoding="utf-8"
    )
    if with_flag:
        (tmp_path / "cli.py").write_text("FLAGS = ['--dry']\n", encoding="utf-8")
    else:
        (tmp_path / "cli.py").write_text("def main(): pass\n", encoding="utf-8")


class TestUserScenarioE2E:
    def test_all_resolved_passes(self, tmp_path):
        _make_repo(tmp_path, with_flag=True)
        snap = build_spec_snapshot(_TASK)
        rep = spec_reconcile(snap, "验收清单已更新, §1.4/§1.5 已勾。",
                             repo_root=str(tmp_path))
        assert rep["verdict"] == "PASS"
        tokens = {e["token"] for e in rep["classified"]}
        # 垃圾 token 不进 items, 更不会被当缺项
        assert "npm run build" not in tokens
        assert "（若已存在则" not in tokens
        found = {e["token"]: e["found"] for e in rep["classified"]}
        assert found["docs/bot-mode/"] is True, "目录 token 必须命中目录"
        assert found["plan_bot_replies"] is True, "符号 token 必须命中代码定义"
        assert found["--dry"] is True

    def test_absent_repo_fails_with_categories(self, tmp_path):
        # 空仓: 目录/符号/flag 全缺 → FAIL, 分类如实
        snap = build_spec_snapshot(_TASK)
        rep = spec_reconcile(snap, "验收清单已更新。", repo_root=str(tmp_path))
        assert rep["verdict"] == "FAIL"
        by_token = {e["token"]: e for e in rep["classified"]}
        assert by_token["docs/bot-mode/"]["found"] is False
        assert by_token["docs/bot-mode/"]["category"] == "sub_path"
        assert by_token["plan_bot_replies"]["found"] is False
        assert by_token["plan_bot_replies"]["category"] == "not_found"
        missing = set(rep["missing_in_deliverable"])
        assert "docs/bot-mode/" in missing and "plan_bot_replies" in missing
        # 垃圾仍不在 items
        assert "npm run build" not in set(snap["items"])
