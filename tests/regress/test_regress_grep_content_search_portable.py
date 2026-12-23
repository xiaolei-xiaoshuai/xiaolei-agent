"""回归守卫: content_pattern 内容搜索跨平台可用 (GNU + BSD grep)

根因 (2026-10-17, c8b42b3 glob/grep 升级引入): _handle_grep_search 底层从
Python re 循环改为 `grep -r`, 但命令里带了 GNU-only 的 `--no-heading`。macOS
默认 /usr/bin/grep 是 BSD grep, 不识别 `--no-heading` → 直接 returncode=2
"grep 执行失败: unrecognized option" → 所有 content_pattern 搜索在 macOS 上
全部 `ok=False` (test_tool_execution TestSearchFiles 3 挂)。

修复:
  1. 去掉 `--no-heading` — 递归模式本就默认输出 file:line:content 文件名前缀
     (下方按 line.split(':',1)[0] 解析 mtime), 且 GNU/BSD 都支持。
  2. 非 literal_text 时先用 Python re 预校验 pattern, 非法正则返回清晰的
     "正则表达式错误" (不依赖 grep stderr, 跨 GNU/BSD 一致)。

守卫断言 (真调 _handle_search_files content_pattern 路径, tmp_path 沙盒):
  A. 有匹配 → ok=True 且命中文件出现在 data (抓 macOS 上去重失败回归)
  B. 无匹配 → ok=True 且 data 含 "未找到" (grep rc=1, 非 rc=2 报错)
  C. 非法正则 → ok=False 且 error 含 "正则" (预校验拦下, 不再裸 grep 报错)
"""

import pytest


async def test_content_search_finds_match(tmp_path):
    """A: 内容搜索命中 — macOS BSD grep 上去掉 --no-heading 后应正常返回"""
    from core.multi_agent_v2.tools.tool_registry import _handle_search_files
    (tmp_path / "a.py").write_text("def foo(): pass\n")
    (tmp_path / "b.py").write_text("bar = 1\n")
    r = await _handle_search_files({
        "content_pattern": "def ", "path": str(tmp_path), "include": "*.py",
    })
    assert r["ok"] is True, f"内容搜索应成功 (macOS BSD grep), 实得 {r}"
    assert "a.py" in r["data"], f"命中文件 a.py 应出现, 实得 {r['data']!r}"
    assert "b.py" not in r["data"]


async def test_content_search_no_match_is_ok(tmp_path):
    """B: 无匹配 → ok=True (grep rc=1 被当正常), 不是 --no-heading 那种 rc=2 报错"""
    from core.multi_agent_v2.tools.tool_registry import _handle_search_files
    (tmp_path / "a.py").write_text("hello\n")
    r = await _handle_search_files({
        "content_pattern": "zzzz_not_found", "path": str(tmp_path),
    })
    assert r["ok"] is True, f"无匹配应 ok=True, 实得 {r}"
    assert "未找到" in r["data"]


async def test_content_search_invalid_regex_clear_error(tmp_path):
    """C: 非法正则 → 预校验返回清晰 "正则" 报错 (非裸 grep stderr)"""
    from core.multi_agent_v2.tools.tool_registry import _handle_search_files
    r = await _handle_search_files({
        "content_pattern": "[unclosed", "path": str(tmp_path),
    })
    assert r["ok"] is False, f"非法正则应 ok=False, 实得 {r}"
    assert "正则" in r["error"], f"报错应含 '正则', 实得 {r['error']!r}"
