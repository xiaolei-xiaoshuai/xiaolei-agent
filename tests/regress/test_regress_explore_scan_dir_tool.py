"""回归守卫: explore 子代理「工具面错位 + 轮次耗尽」修复 — scan_dir 批量探查工具 + read_file 第 3 次起短路。

根因 (2026-11-04, claude-code-best-practice 仓库 4 explore 子代理复盘, 见
Hermes 执行记录 2026-11-04-explore子代理工具面错位与轮次耗尽全链路排查.md):
  ① 主代理 prompt 教 explore 子代理「用 execute_shell 批量读」, 但 explore 工具面
     (types.py PROFILE_PERMISSIONS) 禁 execute_shell → 子代理只会逐个 read_file 碎步,
     525 文件仓库烧穿 124 步预算, 同文件重读 5-8 次。
  ② read_file 旧去重护栏只省 token (附全文 + 提示), 步数照烧。

修复 (core/multi_agent_v2/tools/tool_registry.py):
  P0-2 新增只读工具 scan_dir: 一次调用出「目录树(有界) + glob 命中文件的正文摘录」,
       替代 100+ 次 read_file 碎步; 复用 _glob_bounded 有界护栏 + _broad_search_refusal 宽起点拒绝;
       注册进 _SANDBOX_TOOL_DEFS (位置靠前, max_tools=20 头部切片裁不掉), explore/analyze 工具面可见。
  P1   read_file 同一段第 3 次起短路: 不再重附全文, 只回「[已确认] + 存档路径」一行,
       逼 LLM 用 offset 读别的段或直接收尾 (护栏从省 token 升级到省步数)。
       第 2 次语义不变 (仍附全文 + [已读] 提示, 兼容既有 Layer 6a 契约)。

守卫断言 (hermetic, tmp_path; 无外网 / 不碰生产目录):
  1. scan_dir 已注册且 handler 是 _handle_scan_dir;
  2. explore 工具面 (disallowed=write/edit/execute_shell/execute_python) 含 scan_dir 且不含 execute_shell/write_file;
  3. scan_dir 输出含目录树 + glob 命中文件摘录, node_modules 被跳过;
  4. scan_dir 宽起点 (家目录) 被拒绝 (复用 _broad_search_refusal);
  5. read_file 第 1 次含正文 / 第 2 次含 [已读]+正文 (旧语义不变) / 第 3 次起短路不含正文;
  6. scan_dir 不写任何文件 (纯只读)。
"""

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools.tool_registry import (
    _handle_read_file,
    _handle_scan_dir,
    get_tool_registry,
)

pytestmark = pytest.mark.asyncio


# ── 1: scan_dir 已注册 ────────────────────────────────────────────────────────
async def test_scan_dir_registered_in_builtins():
    reg = get_tool_registry()
    if not reg._initialized:
        await reg.discover_all()
    t = reg.get_tool("scan_dir")
    assert t is not None, "scan_dir 必须注册进内置工具表"
    from core.multi_agent_v2.tools import tool_registry as _tr
    assert t.handler is _tr._handle_scan_dir, "scan_dir 必须挂 _handle_scan_dir handler"


# ── 2: explore 工具面含 scan_dir, 不含 execute_shell/write_file ─────────────
async def test_explore_tool_surface_has_scan_dir(tmp_path):
    reg = get_tool_registry()
    if not reg._initialized:
        await reg.discover_all()
    disallowed = ["write_file", "edit_file", "execute_shell", "execute_python"]
    tools = await reg.get_tools_for_task("探查大仓库", max_tools=20, disallowed=disallowed)
    names = [t.name for t in tools]
    assert "scan_dir" in names, "explore 工具面必须含 scan_dir (batch 替代逐文件碎步)"
    assert "execute_shell" not in names, "execute_shell 被 disallowed, 不能出现在工具面"
    assert "write_file" not in names, "write_file 被 disallowed, 不能出现在工具面"


# ── 3: scan_dir 输出 = 目录树 + 摘录, 跳过 node_modules ─────────────────────
async def test_scan_dir_tree_and_excerpt(tmp_path):
    core = tmp_path / "core"
    (core / "node_modules").mkdir(parents=True)
    (core / "node_modules" / "junk.js").write_text("JUNK_SHOULD_NOT_APPEAR\n", encoding="utf-8")
    for i in range(3):
        (core / f"mod_{i}.py").write_text(f"# mod {i}\nprint({i})\n", encoding="utf-8")
    (core / "README.md").write_text("# readme\nbody line\n", encoding="utf-8")

    res = await _handle_scan_dir(
        {"path": str(core), "glob": ["**/*.py", "*.md"], "head_lines": 4})
    assert res["ok"], res
    out = res["data"]
    assert "目录树" in out, "必须含目录树"
    assert "mod_0.py" in out and "README.md" in out, "必须列出文件"
    assert "JUNK_SHOULD_NOT_APPEAR" not in out, "node_modules 必须被跳过 (不进树也不进摘录)"
    # 摘录正文在
    assert "# mod 1" in out or "print(1)" in out, "必须含命中文件的正文摘录"


# ── 4: 宽起点 (家目录) 拒绝 ──────────────────────────────────────────────────
async def test_scan_dir_rejects_home_root():
    res = await _handle_scan_dir({"path": str(Path.home())})
    assert res["ok"] in (False, None), f"家目录必须被拒绝, 实际: {res}"


# ── 5: read_file 第 3 次起短路 (P1) ─────────────────────────────────────────
async def test_read_third_repeat_short_circuits(tmp_path):
    f = tmp_path / "big.md"
    f.write_text("\n".join(f"line {i}" for i in range(80)), encoding="utf-8")
    sid = "scan-guard-sid"

    async def read(**kw):
        return (await _handle_read_file({"path": str(f), "_session_id": sid, **kw}))["data"]

    r1 = await read()
    assert "line 40" in r1, "第 1 次读必须含正文"

    r2 = await read()
    assert "[已读]" in r2 and "line 40" in r2, "第 2 次读语义不变: [已读] 标记 + 正文 (兼容 Layer 6a)"

    r3 = await read()
    assert "[已确认]" in r3, "第 3 次读必须短路 ([已确认] 提示)"
    assert "line 40" not in r3, "第 3 次起不得重附全文 (省步数)"

    r4 = await read()
    assert "[已确认]" in r4 and "第 4" in r4, "第 4 次继续短路且计数递增"

    # 不同段 = 新信息, 不短路
    r_other = await read(offset=1, limit=3)
    assert "[已确认]" not in r_other and "line 0" in r_other, "换段读取必须回新内容, 不短路"


# ── 6: scan_dir 纯只读, 不写任何文件 ────────────────────────────────────────
async def test_scan_dir_is_read_only(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    before = {p.name for p in tmp_path.iterdir()}
    res = await _handle_scan_dir({"path": str(tmp_path), "glob": ["*.txt"]})
    assert res["ok"]
    after = {p.name for p in tmp_path.iterdir()}
    assert before == after, "scan_dir 不得创建/删除任何文件 (纯只读)"
