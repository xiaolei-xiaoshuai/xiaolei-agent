"""回归守卫: spec_reconcile file kind 应认可 tool_results 里的命令访问证据 (2026-12-11)。

场景: Agent 执行了 `curl http://localhost:8100/health` 访问了某个端点，
但 spec 的 file kind 准则 (如 `8100/health` / `http://localhost:8100/health`)
只检查 written_paths / git_changed / 磁盘存在性，不读 tool_results，
导致「明明访问过了，质检门却判缺 → FAIL」。

修法: `_find_criterion_kind` 的 file kind 分支在 ①②③ 全落空后，再检查
`_command_references_path` —— 遍历 evidence.tool_results，若有 execute_shell /
execute_python 的命令文本包含该路径/URL（子串匹配）且成功，返回 True。

守卫:
  1. 含完整协议的 URL, 命令里有且成功 → True
  2. 不含协议的路径片段, 命令里有且成功 → True
  3. 无 tool_results 证据 → False (矛盾 → FAIL, 保留原行为)
  4. 命令执行失败 (success=False) → False (不匹配)
  5. 文件真在磁盘上 → True (原有兜底不变)
  6. 非 shell 工具命中路径 → 不匹配 (只查 _SHELL_TOOL_NAMES)
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

import core.multi_agent_v2.agents.spec_evidence as mw  # noqa: E402
from core.multi_agent_v2.agents.spec_evidence import SpecEvidence  # noqa: E402


def _evidence(tool_results):
    return SpecEvidence(
        tool_results=tool_results,
        written_paths=set(),
        git_changed=None,
        repo_root=None,
    )


def _shell_success(command: str):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": True,
    }


def _shell_fail(command: str):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": False,
    }


class TestFileKindToolResultEvidence:
    def test_full_url_matched_by_command(self):
        """URL 含完整协议, 命令文本里有该 URL 且成功 → True."""
        ev = _evidence([_shell_success("curl http://localhost:8100/health")])
        assert mw._find_criterion_kind("file", "http://localhost:8100/health", ev, "", None) == (True, False)

    def test_path_fragment_matched_by_command(self):
        """不含协议的路径片段, 命令文本里包含该片段且成功 → True."""
        ev = _evidence([_shell_success("curl http://localhost:8100/health")])
        assert mw._find_criterion_kind("file", "8100/health", ev, "", None) == (True, False)

    def test_no_evidence_false(self):
        """无 tool_results → False (矛盾证据, FAIL)."""
        ev = _evidence([])
        assert mw._find_criterion_kind("file", "8100/health", ev, "", None) == (False, False)

    def test_command_failed_not_matched(self):
        """命令执行失败 (success=False) → 不匹配."""
        ev = _evidence([_shell_fail("curl http://localhost:8100/health")])
        assert mw._find_criterion_kind("file", "http://localhost:8100/health", ev, "", None) == (False, False)

    def test_disk_file_still_true_without_command(self, tmp_path):
        """文件真在磁盘上 → True (原有兜底不变)."""
        f = tmp_path / "demo.txt"
        f.write_text("hello\n", encoding="utf-8")
        ev = _evidence([])
        assert mw._find_criterion_kind("file", str(f), ev, "", str(tmp_path)) == (True, False)

    def test_non_shell_tool_not_matched(self):
        """write_file 等非 shell 工具命中路径 → 不匹配 (只查 _SHELL_TOOL_NAMES)."""
        ev = _evidence([
            {
                "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/8100/health"}},
                "success": True,
            }
        ])
        assert mw._find_criterion_kind("file", "8100/health", ev, "", None) == (False, False)

    def test_execute_python_counts(self):
        """execute_python 也是 shell 工具名, 命令里含 URL 且成功 → True."""
        ev = _evidence([{
            "tool_call": {"name": "execute_python", "arguments": {"code": "import urllib; urllib.request.urlopen('http://localhost:8100/health')"}},
            "success": True,
        }])
        assert mw._find_criterion_kind("file", "http://localhost:8100/health", ev, "", None) == (True, False)


class TestSpecReconcileFileKindEndToEnd:
    """通过 spec_reconcile 的端到端路径验证。"""

    def test_url_token_pass_with_curl_evidence(self):
        """spec_reconcile 传入带 curl evidence，URL file token 应 PASS。"""
        snap = {
            "items": ["http://localhost:8100/health"],
            "sources": {"http://localhost:8100/health": "path"},
            "raw": "",
        }
        ev = _evidence([_shell_success("curl http://localhost:8100/health")])
        rep = mw.spec_reconcile(snap, "已访问健康端点。", repo_root=None, evidence=ev)
        assert rep["verdict"] == "PASS"
        assert "http://localhost:8100/health" in rep["implemented"]

    def test_url_token_fail_without_curl_evidence(self):
        """不带 curl evidence，URL file token 仍 FAIL。"""
        snap = {
            "items": ["http://localhost:8100/health"],
            "sources": {"http://localhost:8100/health": "path"},
            "raw": "",
        }
        ev = _evidence([])
        rep = mw.spec_reconcile(snap, "已访问健康端点。", repo_root=None, evidence=ev)
        assert rep["verdict"] == "FAIL"
        assert "http://localhost:8100/health" in rep["missing_in_deliverable"]
