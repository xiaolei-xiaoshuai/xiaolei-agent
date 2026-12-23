"""2026-11-04 读完整性守卫: 不可逐行读输入 (asar/zip/bin 等二进制打包文件) 豁免。

现场: CocosCreator 3.8.8 分析, task 点名必读清单含 app.asar (802MB Electron 包)。
analyze/explore 子代理工具面**没有 execute_shell** (types.py 禁了), 无法解包 asar,
旧守卫把"没读 app.asar"判成 fail → 一份完整报告被驳回, state=error (47a8061ad376)。

修法: 不可逐行读输入 (二进制/压缩包/媒体扩展名 + 无扩展名的 asar 式基名) 不进
"未读"驳回, 子代理靠目录探查/线索文件已覆盖, 不该硬要读完。文本类 (py/md/json)
原样保留, 不误放。

覆盖 4 个核心断言:
  1. asar/zip/bin/dylib/png 等命中豁免 → 不进 missing
  2. 纯文本 (py/md/json/txt) 不豁免 → 未读仍算 missing
  3. app.asar.unpacked 目录 (子代理可 read_file 列它) 不豁免 → 未读仍算 missing
  4. 混合清单 (asar + unpacked) 只豁免 asar, unpacked 保留 → 不整体放行
"""

import os

from core.multi_agent_v2.agents.subagent import spawn

_ASAR = "/Volumes/应用及项目扩展/Creator/3.8.8/CocosCreator.app/Contents/Resources/app.asar"
_UNPACKED = "/Volumes/应用及项目扩展/Creator/3.8.8/CocosCreator.app/Contents/Resources/app.asar.unpacked"


def test_asar_excluded_from_missing_reads():
    """asar 是 800MB 二进制包, 子代理没 shell 解不了 → 豁免, 不进 missing。"""
    expected = [_ASAR]
    tool_results = [
        {"success": True, "tool_call": {"name": "read_file",
            "arguments": {"path": _UNPACKED + "/node_modules/sharp/package.json"}}, "result": {"ok": True}},
    ]
    missing = spawn._missing_reads_from(expected, tool_results)
    assert _ASAR not in missing, f"asar 应豁免, 实际 missing={missing}"


def test_text_files_still_count_as_missing():
    """纯文本 (py/md/json) 不豁免 → 未读仍算 missing, 不误放。"""
    expected = ["/x/main.py", "/x/README.md", "/x/config.json"]
    tool_results = []
    missing = spawn._missing_reads_from(expected, tool_results)
    assert "/x/main.py" in missing
    assert "/x/README.md" in missing
    assert "/x/config.json" in missing, f"文本类不豁免: {missing}"


def test_unpacked_dir_not_exempt():
    """app.asar.unpacked 是目录 (子代理可 read_file 列它) → 不豁免, 未读仍算 missing。"""
    expected = [_UNPACKED]
    tool_results = [
        {"success": True, "tool_call": {"name": "read_file",
            "arguments": {"path": _UNPACKED + "/node_modules/sharp/package.json"}}, "result": {"ok": True}},
    ]
    missing = spawn._missing_reads_from(expected, tool_results)
    assert _UNPACKED in missing, f"unpacked 目录未被逐文件读完, 应算 missing: {missing}"


def test_mixed_list_only_asar_exempt():
    """混合清单 (asar + unpacked): 只豁免 asar, unpacked 保留 → 不整体放行。"""
    expected = [_ASAR, _UNPACKED]
    tool_results = [
        {"success": True, "tool_call": {"name": "read_file",
            "arguments": {"path": _UNPACKED + "/node_modules/sharp/package.json"}}, "result": {"ok": True}},
    ]
    missing = spawn._missing_reads_from(expected, tool_results)
    assert _ASAR not in missing, "asar 应豁免"
    assert _UNPACKED in missing, "unpacked 仍应算未读"
    # 1/2 缺失, 清单短 (<5) → verdict 应为 fail (不整体放行)
    assert spawn._read_coverage_verdict(len(expected), len(missing)) == "fail"


def test_binary_exts_excluded():
    """常见二进制/压缩/媒体扩展名全命中豁免。"""
    for _base in ("a.zip", "b.gz", "c.tar", "d.bin", "e.dylib", "f.so",
                  "g.png", "h.jpg", "i.pdf", "j.woff2", "k.mp4", "l.bundle"):
        assert spawn._is_nonreadline_input("/x/" + _base), f"{_base} 应命中豁免"


def test_no_extension_basename_in_table_excluded():
    """无扩展名但基名在表 (app.asar / xbundle) 命中豁免。"""
    assert spawn._is_nonreadline_input("/x/app.asar")
    assert not spawn._is_nonreadline_input("/x/app.asar.unpacked"), "unpacked 是目录后缀, 不在表"


def test_normal_text_base_not_excluded():
    """常见文本扩展名不豁免。"""
    for _base in ("a.py", "b.md", "c.txt", "d.json", "e.yaml", "f.toml", "g.csv", "h.log"):
        assert not spawn._is_nonreadline_input("/x/" + _base), f"{_base} 不应豁免"
