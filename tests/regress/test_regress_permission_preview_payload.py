"""回归守卫: T4 权限弹窗预览 payload (2026-10-08 T4, 对标 OpenCode 知情同意预览)

根因: 权限拍只有文字描述, 用户盲签; OpenCode 在权限请求里带 diff/命令/URL
预览让用户看清"将要发生什么"再签字。我们此前 preview 完全没有。
修复位置:
  - core/multi_agent_v2/tools/permission_gate.py build_preview
    shell=命令原文 / fetch=URL / write+edit=写前 unified diff (新文件按空起算)
  - core/services/clarification_service.py ask_permission question["preview"]
    (preview 非空时随问题携带)
契约:
  - preview 在副作用发生**之前**生成 (build_preview 只读文件, 不写不执行)
  - deny 时零副作用 (复用 T2 断言: check_tool_permission 拒绝不触发 handler)
"""
import pytest

from core.multi_agent_v2.tools.permission_gate import (
    build_preview,
    check_tool_permission,
)
from core.services.clarification_service import get_clarification_service


def _cs():
    return get_clarification_service()


class TestBuildPreview:
    """build_preview 各工具类型产出正确 kind + text"""

    def test_shell_preview_command(self):
        p = build_preview("execute_shell", {"command": "ls -la"})
        assert p["kind"] == "command"
        assert p["text"] == "ls -la"

    def test_fetch_preview_url(self):
        p = build_preview("fetch_url", {"url": "https://example.com/x"})
        assert p["kind"] == "url"
        assert p["text"] == "https://example.com/x"

    def test_write_file_preview_new_diff(self, tmp_path):
        path = tmp_path / "new.txt"
        p = build_preview(
            "write_file", {"path": str(path), "content": "hello\nworld\n"}
        )
        assert p["kind"] == "diff"
        # 新文件按空起算: 全文都是 + 行
        assert "+hello" in p["text"]
        assert "+world" in p["text"]

    def test_edit_file_preview_diff(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("alpha\nbeta\n", encoding="utf-8")
        p = build_preview(
            "edit_file",
            {"path": str(path), "old_string": "alpha", "new_string": "gamma"},
        )
        assert p["kind"] == "diff"
        assert "-alpha" in p["text"]
        assert "+gamma" in p["text"]
        # 文件内容本身不得被修改 (只读生成预览)
        assert path.read_text(encoding="utf-8") == "alpha\nbeta\n"

    def test_preview_readonly_does_not_mutate(self, tmp_path):
        """build_preview 对 edit_file 只读文件, 绝不写盘 (副作用为零)"""
        path = tmp_path / "keep.txt"
        path.write_text("original", encoding="utf-8")
        build_preview(
            "edit_file",
            {"path": str(path), "old_string": "original", "new_string": "MUTATED"},
        )
        assert path.read_text(encoding="utf-8") == "original"


class TestPreviewCarriedIntoQuestion:
    """ask_permission 的 question 携带 preview 字段 (非空时)"""

    async def test_question_has_preview_when_passed(self):
        cs = get_clarification_service()
        seen = {}

        async def cb(question):
            seen.update(question)
            return "allow"

        cs.set_permission_ask_callback(cb, requires_tty=False)
        await cs.ask_permission(
            permission_type=None,
            description="写入文件: /tmp/x",
            preview={"kind": "diff", "text": "+hello"},
        )
        assert seen.get("preview") == {"kind": "diff", "text": "+hello"}

    async def test_question_no_preview_key_when_none(self):
        cs = get_clarification_service()
        seen = {}

        async def cb(question):
            seen.update(question)
            return "allow"

        cs.set_permission_ask_callback(cb, requires_tty=False)
        await cs.ask_permission(
            permission_type=None,
            description="写入文件: /tmp/x",
        )
        assert "preview" not in seen


class TestPreviewGeneratedBeforeSideEffect:
    """check_tool_permission 拒绝时 preview 已生成但 handler 未执行 (零副作用)"""

    async def test_deny_carries_preview_not_executed(self, monkeypatch, tmp_path):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        target = tmp_path / "do_not_write.txt"
        assert not target.exists()

        async def deny_cb(q):
            return "deny"

        get_clarification_service().set_permission_ask_callback(deny_cb, requires_tty=False)

        out = await check_tool_permission(
            "write_file",
            {"path": str(target), "content": "should-not-appear"},
            ctx=None,
        )
        assert out.allowed is False
        assert out.preview is not None and out.preview["kind"] == "diff"
        # 关键: 拒绝后文件绝未被写入
        assert not target.exists(), "deny 后不得产生副作用"
