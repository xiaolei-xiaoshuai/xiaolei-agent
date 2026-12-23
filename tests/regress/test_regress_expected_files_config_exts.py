"""回归: 方案⑦-2 边界补齐 — 期望文件清单扩展名白名单含配置文件 (.yaml/.yml/.toml)。

根因: 旧白名单只认 py|md|txt|json|csv|html|log, "短任务(≤50字不调AI, 只走正则)+
配置文件"组合会漏抓该文件 → 少查一个文件 (检查变松)。补齐 .yaml/.yml/.toml。

守卫目标 (hermetic, 纯函数):
  1) _EXPECTED_FILE_EXTS 单一来源含 yaml/yml/toml (防散点 5 处字面量回归)
  2) _extract_expected_reads 能抓出 config.yaml / settings.toml (裸文件名相对 CWD)
  3) "在 <dir> 创建 <file.yaml>" 目录前缀关联能抓
"""
import os
from core.multi_agent_v2.agents.subagent import spawn


def test_expected_file_exts_includes_config_files():
    assert "yaml" in spawn._EXPECTED_FILE_EXTS, "白名单须含 .yaml"
    assert "yml" in spawn._EXPECTED_FILE_EXTS, "白名单须含 .yml"
    assert "toml" in spawn._EXPECTED_FILE_EXTS, "白名单须含 .toml"
    # 原有 7 种不回归
    for ext in ("py", "md", "txt", "json", "csv", "html", "log"):
        assert ext in spawn._EXPECTED_FILE_EXTS, f"原有扩展名 {ext} 不得丢失"


def test_extract_reads_yaml_toml_bare_filename():
    # 读取动词触发 (_read_kw: 读取/分析/查看/列出/读满...), 短任务不调 AI 时正则须能抓出
    assert spawn._extract_expected_reads("分析 settings.toml") == ["settings.toml"]
    assert spawn._extract_expected_reads("查看 app.yaml") == ["app.yaml"]
    assert spawn._extract_expected_reads("读取 config.yaml") == ["config.yaml"]


def test_extract_expected_files_dir_create_yaml():
    # 写侧 "在 <dir> 创建 <file.yaml>" — 目录前缀关联 (走 _extract_expected_files, 非 read 侧)
    out = spawn._extract_expected_files("在 cfg 创建 app.yaml")
    assert any(p.endswith("cfg/app.yaml") for p in out), f"目录前缀关联须保留: {out}"
