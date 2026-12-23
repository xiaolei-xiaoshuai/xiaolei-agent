"""2026-11-29 edit_file「空 new_string = 删除」校验器放行回归守卫。

根因（现场 0d47ab51 实测报告 §6）：模型想删 pending.txt 里 task-1 行（把
待办挪到 done.txt），传 `edit_file(path, old_string="<task-1 行>",
new_string="")` 被 `validate_arguments` 双重报错——① `new_string` 在 required
里且空串被判「缺少必需参数」，② string 空串通用检测再报「为空字符串」。
模型只能降级 `execute_python` 才删掉，白烧一轮 LLM。

修法（tool_registry）：
  - schema `new_string` 文案注明「删除行/段时传空字符串 = 删除 old_string」；
  - 校验器对 edit_file 的 new_string 特例：缺省/None 归一为 ""、空串放行
    （handler 删除安全——new="" 且 old 非空即删段，仅 old==new 双空才 no-op）；
  - 门控 XIAOLEI_EDIT_FILE_EMPTY_NEW=0/off → 旧严口径（空串拒收）。
  - 其它工具的 string 空串检测照旧（全局规则不动，只特例 edit_file）。

红线：
  - 只放行 edit_file.new_string，其它字段（含 old_string）空串照旧拒；
  - 其它工具的空串 string 字段照旧拒（全局规则不回归）；
  - 门控关（=0）→ 回滚旧严口径。
"""
from __future__ import annotations

import pytest

from core.multi_agent_v2.tools.tool_registry import (
    ToolRegistry,
    _SANDBOX_TOOL_DEFS,
)


def _reg_with_editfile():
    """拿真实的 edit_file ToolDefinition 建一个最小 registry。"""
    reg = ToolRegistry()
    reg._initialized = True
    reg._mcp_registry = {}
    reg._tools = {}
    for td in _SANDBOX_TOOL_DEFS:
        if td.name == "edit_file":
            reg._tools["edit_file"] = td
    return reg


EDIT_ARGS = {
    "path": "/tmp/xf.txt",
    "old_string": "task-1 行内容",
    "new_string": "",
}


class TestEditFileEmptyNewAllowed:
    def test_empty_new_string_passes(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = _reg_with_editfile()
        args = dict(EDIT_ARGS)
        ok, err = reg.validate_arguments("edit_file", args)
        assert ok is True, f"空 new_string 应放行(删除语义): {err}"

    def test_missing_new_string_normalized_to_empty(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = _reg_with_editfile()
        args = {"path": EDIT_ARGS["path"], "old_string": EDIT_ARGS["old_string"]}
        ok, err = reg.validate_arguments("edit_file", args)
        assert ok is True, f"缺省 new_string 应放行: {err}"
        assert args.get("new_string", "") == "", "缺省应归一为空串(handler 删除安全)"

    def test_none_new_string_normalized(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = _reg_with_editfile()
        args = dict(EDIT_ARGS)
        args["new_string"] = None
        ok, err = reg.validate_arguments("edit_file", args)
        assert ok is True, f"None new_string 应归一放行: {err}"
        assert args["new_string"] == ""

    def test_nonempty_new_string_unaffected(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = _reg_with_editfile()
        args = dict(EDIT_ARGS)
        args["new_string"] = "task-1 已挪到 done.txt"
        ok, err = reg.validate_arguments("edit_file", args)
        assert ok is True, err
        assert args["new_string"] == "task-1 已挪到 done.txt"


class TestEditFileOtherFieldsStillStrict:
    def test_empty_old_string_still_rejected(self, monkeypatch):
        # old_string 是真正必需的非空字段 —— 空串照旧拒（防 no-op 静默删除）
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = _reg_with_editfile()
        args = {"path": EDIT_ARGS["path"], "old_string": "", "new_string": "x"}
        ok, err = reg.validate_arguments("edit_file", args)
        assert ok is False, "空 old_string 应仍拒"
        assert "old_string" in err

    def test_missing_path_still_rejected(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = _reg_with_editfile()
        args = {"old_string": "x", "new_string": "y"}
        ok, err = reg.validate_arguments("edit_file", args)
        assert ok is False, "缺 path 应仍拒"


class TestOtherToolsUnaffected:
    def test_other_tool_empty_string_still_rejected(self, monkeypatch):
        """全局空串检测只特例 edit_file.new_string，其它工具不受影响。"""
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = ToolRegistry()
        reg._initialized = True
        reg._mcp_registry = {}
        from core.multi_agent_v2.tools.tool_registry import ToolDefinition
        reg._tools = {"demo": ToolDefinition(
            name="demo", description="d", server="__builtin__",
            parameters={
                "type": "object",
                "properties": {"note": {"type": "string", "description": "备注"}},
                "required": ["note"],
            },
        )}
        ok, err = reg.validate_arguments("demo", {"note": ""})
        assert ok is False, f"其它工具空串应仍拒: {err}"

    def test_edit_file_gate_not_applied_to_other_string_fields(self, monkeypatch):
        """edit_file 里除 new_string 外的空串字段仍拒（特例只认 new_string）。"""
        monkeypatch.delenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", raising=False)
        reg = _reg_with_editfile()
        args = {"path": "", "old_string": "x", "new_string": "y"}
        ok, err = reg.validate_arguments("edit_file", args)
        # path 空串是其它字段 → 特例不覆盖，应拒
        assert ok is False, f"edit_file 的 path 空串不应被特例放行: {err}"


class TestGateRollback:
    def test_gate_off_empty_new_rejected(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", "0")
        reg = _reg_with_editfile()
        args = dict(EDIT_ARGS)
        ok, err = reg.validate_arguments("edit_file", args)
        assert ok is False, "门控关(=0)应回滚旧严口径: 空 new_string 拒收"

    def test_gate_off_variants(self, monkeypatch):
        for v in ("0", "off", "false", "no"):
            monkeypatch.setenv("XIAOLEI_EDIT_FILE_EMPTY_NEW", v)
            reg = _reg_with_editfile()
            ok, err = reg.validate_arguments("edit_file", dict(EDIT_ARGS))
            assert ok is False, f"gate={v} 应回滚旧严口径"
