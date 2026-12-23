"""回归守卫: core 层不得反向依赖 cli 层 (O1/O2 分层修复).

根因 (2026-09-20 深度分析):
  - core/ 7 处 import cli.* — 引擎层 (react_core) 直接依赖展示层,
    Web API 与 CLI 无法解耦:
      react_core.py x3 (cli.animated_spinner.shimmer_spinner)
      code_fallback.py / automation_workflow.py / context.py (cli.sandbox_viewer)
      cognitive_pipeline.py (cli.clarification_service)
  - clarification_service.py 双拷贝: cli/ 与 core/services/ 各 1001 行,
    仅 1 行 import 差异, 两份拷贝可漂移。

修复位置:
  - core/services/sandbox_viewer.py  沙盒事件记录真实现 (自 cli 下沉)
  - core/ui/spinner.py               shimmer_spinner 真实现 (自 cli 下沉)
  - core/services/clarification_service.py  单一实现
  - cli/{sandbox_viewer,animated_spinner,clarification_service}.py  改 re-export 薄壳
  - core/handlers/cognitive_pipeline.py 等 5 处调用点指向 core 实现

守卫目标: 任何后续改动不得让 core → cli 反向依赖回潮。
"""
import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _collect_core_modules():
    for p in (REPO_ROOT / "core").rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        yield p


class TestCoreNoCliImports:
    """AST 扫描: core/ 下任何模块不得 import cli.*"""

    def test_no_cli_import_in_core(self):
        violations = []
        for path in _collect_core_modules():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        if a.name == "cli" or a.name.startswith("cli."):
                            violations.append(f"{path.name}:{node.lineno} import {a.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.module and (node.module == "cli" or node.module.startswith("cli.")):
                        violations.append(
                            f"{path.name}:{node.lineno} from {node.module} "
                            f"import {[a.name for a in node.names]}")
        assert not violations, "core → cli 反向依赖回潮:\n" + "\n".join(violations)


class TestShimIdentity:
    """薄壳 re-export 必须与 core 实现同一对象 (防双实例漂移)"""

    def test_sandbox_viewer_same_singleton(self):
        from core.services.sandbox_viewer import get_viewer as core_get_viewer
        from cli.sandbox_viewer import get_viewer as cli_get_viewer
        assert cli_get_viewer is core_get_viewer
        assert cli_get_viewer() is core_get_viewer()  # 同一全局单例

    def test_shimmer_spinner_same_function(self):
        from core.ui.spinner import shimmer_spinner as core_sp
        from cli.animated_spinner import shimmer_spinner as cli_sp
        assert cli_sp is core_sp

    def test_clarification_same_service(self):
        from core.services.clarification_service import (
            get_clarification_service as core_get,
        )
        from cli.clarification_service import (
            get_clarification_service as cli_get,
        )
        assert cli_get is core_get
        # 服务实例同源: 两次调用拿到同一个单例对象
        assert cli_get() is core_get()


class TestSandboxLogPathStable:
    """下沉不得改变日志落盘位置 (原 仓库根/logs/sandbox_viewer.log)"""

    def test_log_file_at_repo_root(self):
        from core.services.sandbox_viewer import SANDBOX_LOG_FILE
        assert SANDBOX_LOG_FILE == REPO_ROOT / "logs" / "sandbox_viewer.log"
