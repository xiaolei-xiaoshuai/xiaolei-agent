"""回归守卫: write_todos 证据关联 CJK 感知 (2026-11-23)。

根因: 旧证据匹配按 `_kw.split()` 空格切词 — 中文 todo 内容无空格 → 整串
当一个巨型 token → 永远匹配不上写路径/命令（如「编写主程序 41901234张三.py」
vs 路径 /Users/Admin/Desktop/Python大作业/41901234张三.py）→ 每次标
completed 都假报「未检测到产出：…，建议先写交付物再标完成」，反向压制模型
更新 todo 列表的意愿（现场 session 45d35c80: 1/5、3/5 两次更新都吃误报，
底栏 3/5 从此冻结）。

修法 (tool_registry._handle_write_todos): token 重叠（ASCII 串≥3 + CJK 串≥2，
对称停用词）+ 执行类动词（跑|运行|执行|测试|验证|自检|验收）+ 任一成功
execute_shell/execute_python 记录即视为有证据；旧「整句包含」口径保留。
提示文案逐字节不变（test_regress_write_todos_result_shows_items.py 依赖）。

守卫 (6 例):
  1. 中文 todo + 同名词根写路径（report.md）→ 无软提示 (修复前红)
  2. 纯中文 todo + 中文路径（需求说明.md）→ 无软提示 (修复前红)
  3. 执行类中文 todo（运行测试并自检）+ 成功 execute_shell（无词根重叠）→ 无软提示 (修复前红)
  4. 中文 todo 完全无证据 → 提示照出（防过度匹配，修复前后均绿）
  5. 镜像现有 5b 负例：生成 sort_py_code.py + 写 unrelated.txt → 提示照出
  6. 英文口径回归：写 config.yaml + 写 config.yaml → 无提示（同现有 T1）
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402


def _ctx(tool_results=None, plan=None):
    return SimpleNamespace(
        plan=plan or [],
        _agent_claims_complete=False,
        _goal_progress_note="",
        tool_results=tool_results or [],
    )


def _write_ok(path):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }


def _shell_ok(command):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }


def _run(todos, tool_results, plan=None):
    return asyncio.run(tr._handle_write_todos({"todos": todos}, _ctx(tool_results, plan)))


# ── 测试 1: 中文 todo + 同名词根（修复前红：中文粘连文件名 → 空格切词整串不中）──


def test_cjk_todo_with_matching_ascii_root_no_hint():
    """「编写主程序41901234张三.py（录入/汇总/查询统计）」+ 成功写
    /Users/.../Python大作业/41901234张三.py → ASCII token `41901234` 命中 → 无提示。
    修复前：`程序41901234张三.py` 整串做 token 不在路径里 → 假报"未检测到产出"。"""
    result = _run(
        [{"content": "编写主程序41901234张三.py（录入/汇总/查询统计）", "status": "completed"}],
        [_write_ok("/Users/Admin/Desktop/Python大作业/41901234张三.py")],
    )
    assert "未检测到产出" not in result["data"], result["data"]


# ── 测试 2: 纯中文 todo + 中文路径 ──


def test_cjk_todo_with_cjk_path_no_hint():
    """「写需求说明文档」+ 成功写 /tmp/需求说明.md → CJK 串 token 命中 → 无提示。"""
    result = _run(
        [{"content": "写需求说明文档", "status": "completed"}],
        [_write_ok("/tmp/需求说明.md")],
    )
    assert "未检测到产出" not in result["data"], result["data"]


# ── 测试 3: 执行类动词 + 成功 shell（无词根重叠也能命中）──


def test_exec_verb_todo_with_shell_evidence_no_hint():
    """「运行测试并自检」+ 成功 execute_shell（python x.py，无词根重叠）→
    执行类动词规则命中 → 无提示。修复前：空格切词不中 + 无动词规则 → 假报。"""
    result = _run(
        [{"content": "运行测试并自检", "status": "completed"}],
        [_shell_ok("python3 /tmp/some_script.py")],
    )
    assert "未检测到产出" not in result["data"], result["data"]


# ── 测试 4: 完全无证据 → 提示照出（防过度匹配）──


def test_cjk_todo_without_any_evidence_keeps_hint():
    """中文 todo 但 tool_results 为空 → 硬拦（禁止声称完成），不再只是软提示。"""
    result = _run(
        [{"content": "生成排序报告 report.md", "status": "completed"}],
        [],
    )
    assert result["ok"] is False, result
    assert "禁止声称完成" in result["error"], result["error"]


# ── 测试 5: 镜像现有 5b 负例（双保险）──


def test_cjk_todo_unrelated_write_keeps_hint():
    """「生成 sort_py_code.py」+ 只写了 unrelated.txt → 无词根重叠、
    「生成」不在执行动词表（写类动词不许进表）→ 硬拦（禁止声称完成）。"""
    result = _run(
        [{"content": "生成 sort_py_code.py", "status": "completed"}],
        [_write_ok("/Users/Admin/Desktop/unrelated.txt")],
    )
    assert result["ok"] is False, result
    assert "禁止声称完成" in result["error"], result["error"]


# ── 测试 6: 英文口径回归（同现有 T1）──


def test_english_todo_behavior_unchanged():
    """「写 config.yaml 配置文件」+ 写 config.yaml → 无提示（旧口径本就绿，防回归）。"""
    result = _run(
        [{"content": "写 config.yaml 配置文件", "status": "completed"}],
        [_write_ok("/Users/Admin/Desktop/config.yaml")],
    )
    assert "未检测到产出" not in result["data"], result["data"]
