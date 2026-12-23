"""编排节点的执行来源标记（ContextVar，asyncio 任务树继承）。

2026-11-02 现场（run 1793622187）：一次编排 3 个节点，日志里
「Saved result to ~/Desktop/v2_result.txt」出现 3 次 —— 每个节点收尾
都把自己那段回答覆盖写进同一个桌面文件，最后只剩收尾节点那句
「两个文件已生成」，还盖掉用户主会话上一次的结果（chat_handler 对用户说
「完整答复已保存到桌面 v2_result.txt」指的就是它）。

react_core 的落盘只挡了 `ctx._is_subagent`，而 workflow 节点是
orchestrator 借池起的普通 agent（_is_subagent=False）→ 全部命中。

本模块提供无依赖的 ContextVar 标记（不 import orchestrator/react_core，
避免循环导入）：

    from core.multi_agent_v2.orchestration.exec_context import exec_source

    with exec_source("workflow"):
        ...  # 该 asyncio 任务树内的 run_react 收尾时 is_workflow_node() 为真

规则：
- `orchestrator._execute_agent` 把整个节点执行包在 `exec_source("workflow")` 里；
- `react_core` 写 `~/Desktop/v2_result.txt` 前先查 `is_workflow_node()`，
  为真则跳过（节点输出仍会原样返回给 JS 桥/下游节点，只是不落桌面）；
- `cli.handlers.btw_handler._execute_btw`（btw 执行型独立 agent 会话）把
  run_react 整段包在 `exec_source("btw_exec")` 里，收尾查 `is_btw_session()`
  跳过桌面落盘（btw 是插话不是任务，结论回流侧栏即可）；
- 嵌套并行（parallel/batch）各自在独立 asyncio 任务里 set/reset，互不污染；
- 主会话/子代理（_is_subagent 路径）不设标记，行为零变化。
"""

from contextvars import ContextVar
from contextlib import contextmanager
import cli.colors
import os
import threading
import time

__all__ = [
    "exec_source", "is_workflow_node", "is_btw_session", "current_exec_source",
    # 修⑥ (2026-11-04, P1-3): 要求量预算/三帽 — agent 总量闸 + batch 上限 + 预算耗尽
    # 停发新调用 / 在飞放行 (对齐 Claude Code WorkflowAgentCapError 语义)
    "agent_cap", "agent_budget", "batch_cap",
    "check_agent_cap", "budget_consume", "wf_budget_exit",
    "reset_budget", "WorkflowAgentCapError", "in_flight",
    # 2026-11-05: 「本 run 启用了预算且已吃光」—— 别再用 budget_remaining()==0 判死
    "budget_exhausted",
    # 2026-11-16: DAG 状态机快照的 run_id（一次 workflow run 内唯一, 供 save/load 定位）
    "set_run_id", "current_run_id",
    # 2026-11-19: 编排期间立即打开 DAG 监控网页（状态机建机后即可查看）
    "print_dag_monitor_url",
    # 2026-11-28: 自动打开前保证监控服务可达（8001 生命周期兜底，治「执行中打不开」）
    "ensure_dag_monitor_service",
    # 2026-11-29: 同一 run 只开一个监控面（浏览器 tab / Electron 窗共用），去重
    "claim_monitor_open",
]

_EXEC_SOURCE: ContextVar = ContextVar("xlb_exec_source", default="")
# run_id 用模块级全局（与 _WfBudget 同风格）：B7 钩子与 js_workflow 建机点分处调用栈
# 两处, ContextVar 未必同 context；run_id 在一次 run 内全局唯一, 全局读写最稳。
_RUN_ID: str = ""


def set_run_id(run_id: str) -> None:
    global _RUN_ID
    _RUN_ID = str(run_id or "")


def current_run_id() -> str:
    return _RUN_ID


# 同一 run 的双通道去重（2026-11-29）：编排期 js_workflow 建机点会开浏览器 tab，
# 编排结束 chat_handler 又开浏览器 tab + Electron 监控窗 —— 同一 run 最多开两次。
# 三条通道都在同一个 CLI 进程内，用 runId 认领即可；先开先得，后到的跳过开窗。
_OPENED_MONITOR_RUNS: set[str] = set()


def claim_monitor_open(run_id: str) -> bool:
    """原子认领该 run 的监控面开窗权：首次 True，同一 run 再次调用 False。

    浏览器 tab（print_dag_monitor_url）与 Electron 窗（chat_handler
    _start_electron_monitor）共用此认领，保证一个 run 只弹一个监控面。
    """
    rid = str(run_id or "")
    if not rid or rid in _OPENED_MONITOR_RUNS:
        return False
    _OPENED_MONITOR_RUNS.add(rid)
    return True


@contextmanager
def exec_source(name: str):
    """在作用域内把执行来源标记成 name（'workflow' / 'tool' / ...）。"""
    if not name:
        yield
        return
    token = _EXEC_SOURCE.set(name)
    try:
        yield
    finally:
        _EXEC_SOURCE.reset(token)


def current_exec_source() -> str:
    return _EXEC_SOURCE.get()


def is_workflow_node() -> bool:
    """当前是否在编排（JS /orchestrate / $dag）节点里执行。"""
    return _EXEC_SOURCE.get() == "workflow"


# ══════════════════════════════════════════════════════════════════════
# 修⑥ (2026-11-04, P1-3): 要求量预算 / 三帽
#
# 现场 (P1-3, 2026-11-03 run 1793703160 国际象棋): JS 编排一次 4 节点,
# 弱模型 40~128s/次, 节点预算内实际只有 3~6 轮有效产出机会。固定墙对大
# 任务仍会砍, 对小任务浪费; 缺「agent 总量闸」→ LLM 脚本写死循环就无限
# 烧节点 (克拉克 1000 总量闸 + 报错教用户加硬迭代上限对齐)。
#
# 三帽 (env 门控, 全 <=0 回滚):
#   · XIAOLEI_WF_AGENT_CAP      单次 workflow 的 agent() 总量上限, 默认 100。
#     超了 → check_agent_cap 抛 WorkflowAgentCapError (对齐克拉克报错文案
#     「给循环加硬迭代上限」), 不静默砍。
#   · XIAOLEI_WF_AGENT_BUDGET  本次 run 的 agent 预算 (按节点计), 默认
#     = agent_cap (两旋钮同值, 预算耗尽 stop-new + 在飞放行跑完保留结果)。
#     0 = 关预算 (纯 cap 模式)。
#   · XIAOLEI_WF_BATCH_CAP     单次 batch_agents 节点数上限, 默认 32 (防
#     脚本写 `for i in range(1000) { agent() }` 一次 IPC 塞 1000 节点
#     把池 + 429 全打爆)。
#
# 数据源: 进程级单例 _WfBudget (threading.Lock 保护, 无 loop 绑定)。
# 生命周期: js_workflow.run() 入口 reset_budget(), 出口不清 (留快照供
# 复盘 / DAG 结果带 budget_remaining)。
# ══════════════════════════════════════════════════════════════════════

_DEFAULT_AGENT_CAP = 100
_DEFAULT_AGENT_BUDGET = 100   # 与 cap 同默认; 0 = 关预算
_DEFAULT_BATCH_CAP = 32


def agent_cap() -> int:
    """单次 workflow 的 agent() 总量上限。<=0 关闭总量闸 (回滚老行为)。"""
    try:
        return int(os.environ.get("XIAOLEI_WF_AGENT_CAP", str(_DEFAULT_AGENT_CAP)))
    except (TypeError, ValueError):
        return _DEFAULT_AGENT_CAP


def agent_budget() -> int:
    """本次 run 的 agent 预算 (按节点计)。<=0 关预算 (纯 cap 模式)。"""
    try:
        return int(os.environ.get("XIAOLEI_WF_AGENT_BUDGET", str(_DEFAULT_AGENT_BUDGET)))
    except (TypeError, ValueError):
        return _DEFAULT_AGENT_BUDGET


def batch_cap() -> int:
    """单次 batch_agents 节点数上限。<=0 关闭 batch 上限 (回滚老行为)。"""
    try:
        return int(os.environ.get("XIAOLEI_WF_BATCH_CAP", str(_DEFAULT_BATCH_CAP)))
    except (TypeError, ValueError):
        return _DEFAULT_BATCH_CAP


class WorkflowAgentCapError(Exception):
    """修⑥: agent 总量闸超帽 — 对齐 Claude Code WorkflowAgentCapError 语义。

    文案直接教用户「给循环加硬迭代上限」(克拉克官方文案对齐), 不静默砍节点。
    """

    def __init__(self, requested: int, cap: int):
        self.requested = requested
        self.cap = cap
        super().__init__(
            f"WorkflowAgentCapError: agent() call #{requested} exceeds "
            f"per-workflow cap {cap}. "
            f"Add a hard iteration bound to your loop, "
            f"or raise XIAOLEI_WF_AGENT_CAP."
        )


class _WfBudget:
    """进程级 agent 预算单例 (threading.Lock, 无 loop 绑定, 跨 asyncio.run 安全)。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total = 0
        self._in_flight = 0
        self._budget_remaining = 0   # 0 = 未启用 / 无限
        # 2026-11-05: `_budget_remaining == 0` 同时表示「没启用」和「吃光了」两件事，
        # 只靠它判死会把「没走 run() 入口（因此没 reset）的 IPC 调用」当成预算耗尽，
        # 一个 agent 都不发（现场: test_regress_agent_timeout_floor_and_error_surface
        # 全红, 日志「预算耗尽 → 停发新调用」）。加一个显式启用标记区分两者。
        self._budget_active = False

    def reset(self, budget: int = 0) -> None:
        """run() 入口调: 清零计数, 设预算 (0 = 不启用预算)。"""
        with self._lock:
            self._total = 0
            self._in_flight = 0
            self._budget_remaining = max(0, budget)
            self._budget_active = budget > 0

    def enter(self) -> None:
        """agent() 起跑: 总量计数 + 在飞 +1。总量闸 check 由调用方先做。"""
        with self._lock:
            self._total += 1
            self._in_flight += 1
            if self._budget_remaining > 0:
                self._budget_remaining -= 1

    def exit(self) -> None:
        """agent() 收尾 (成功/失败/异常都调): 在飞 -1。"""
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    @property
    def budget_remaining(self) -> int:
        """0 = 预算未启用 (无限); >0 = 剩余预算。"""
        with self._lock:
            return self._budget_remaining

    @property
    def budget_exhausted(self) -> bool:
        """本 run 启用了预算且已吃光 (未启用恒 False, 不要用 remaining==0 判)。"""
        with self._lock:
            return self._budget_active and self._budget_remaining <= 0


_WF_BUDGET = _WfBudget()


def check_agent_cap() -> int:
    """修⑥: agent() 起跑前总量闸 — 超过 cap 抛 WorkflowAgentCapError。

    返回当前总量计数 (1-based)。cap <=0 时返回 0 不抛 (回滚)。
    必须在 _WfBudget.enter() **之前** 调 (总量还没 +1 时 check)。
    注意: 本函数只 check 不 consume — 起跑吃预算由调用方调
    budget_consume() 完成 (js_workflow 的 agent IPC 入口先 check 再 consume)。
    """
    _cap = agent_cap()
    if _cap <= 0:
        return 0
    _n = _WF_BUDGET.total + 1
    if _n > _cap:
        raise WorkflowAgentCapError(_n, _cap)
    return _n


def budget_remaining() -> int:
    """当前剩余预算 (0 = 未启用/无限; 耗尽前 >0)。"""
    return _WF_BUDGET.budget_remaining


def budget_exhausted() -> bool:
    """本 run 启用了预算且已吃光（2026-11-05）。

    与 `budget_remaining() == 0` 的区别: 后者把「没启用预算」也算成 0，
    用它判死会把没走 `run()` 入口（因此没 `reset_budget`）的 IPC 调用
    当成「预算耗尽」，一个 agent 都不发。判死一律用本函数。
    """
    return _WF_BUDGET.budget_exhausted


def budget_consume() -> None:
    """agent() 起跑吃一份预算 (js_workflow 的 agent()/batch_agents 入口调)。

    预算已耗尽 (0) 时 no-op — 在飞放行跑完且结果保留语义由调用方实现
    (js_workflow 判 budget_remaining()==0 时停止发新调用, 已在飞的节点照常跑完)。
    """
    _WF_BUDGET.enter()


def wf_budget_exit() -> None:
    """agent() 收尾归还 (成功/失败/异常路径都要调, 在飞计数防泄漏)。"""
    _WF_BUDGET.exit()


def in_flight() -> int:
    """当前在飞 agent 数（已 consume 未 exit）。

    第三期⑦ 预算联动: 运行层在停发点/收尾点把它同步进状态机预算视图,
    看板据此区分「预算耗尽被挡(QUEUED)」与「已有节点在飞跑完」。
    """
    return _WF_BUDGET.in_flight


def is_btw_session() -> bool:
    """当前是否在 btw（会话中插话）独立执行会话里。

    2026-11-18 现场（会话 cbacdbde）：btw 执行型是**独立 agent 会话**
    （btw_handler._execute_btw 直调 run_react，is_subagent=False，非 workflow 节点），
    收尾时命中「主代理」分支 → 跟主会话抢写同一个 ~/Desktop/v2_result.txt
    （两条 "Saved result to" 互相覆盖，主会话收的尾被 btw 盖掉）。
    btw 是插话不是任务，结论回流侧栏即可，不碰桌面文件。

    接线：btw_handler._execute_btw 把 run_react 整段包在
    `with exec_source("btw_exec"):` 里（本模块零 cli 依赖，cli 侧负责 set）。
    """
    return _EXEC_SOURCE.get() == "btw_exec"


def _monitor_base() -> str:
    """监控页基地址（XIAOLEI_DAG_MONITOR_BASE，默认 http://127.0.0.1:8001）。"""
    return os.environ.get("XIAOLEI_DAG_MONITOR_BASE", "http://127.0.0.1:8001").rstrip("/")


def _monitor_host_is_loopback(base: str) -> bool:
    """只有环回地址的 base 才允许本进程代起服务（远程 base 只探测、不 spawn）。"""
    from urllib.parse import urlparse
    host = (urlparse(base).hostname or "").lower()
    return host in ("127.0.0.1", "localhost")


def _probe_monitor_base(base: str, timeout_s: float = 2.0) -> bool:
    """GET {base}/api/health → 2xx 为真（与桌面壳 service.mjs 的就绪探针同一口径）。"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=timeout_s) as resp:
            return 200 <= int(getattr(resp, "status", 200) or 200) < 300
    except Exception:
        return False


def _spawn_monitor_service(base: str) -> bool:
    """后台 spawn <repo>/main.py（复用桌面壳 service.mjs 的启动语义：不接管、不杀）。

    base 为环回且端口非默认时透传 AGENT_PORT（main.py 读它定监听端口）；
    解释器优先仓库 .venv，缺失退回当前解释器。spawn 失败/无 main.py → False。
    """
    import subprocess
    import sys
    from pathlib import Path
    repo_root = Path(__file__).resolve().parents[3]
    main_py = repo_root / "main.py"
    if not main_py.exists():
        return False
    venv_py = repo_root / ".venv" / "bin" / "python"
    py = str(venv_py) if venv_py.exists() else sys.executable
    try:
        from urllib.parse import urlparse
        port = str(urlparse(base).port or 8001)
        env = dict(os.environ)
        env["AGENT_PORT"] = port
        subprocess.Popen(
            [py, str(main_py)],
            cwd=str(repo_root), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


def _monitor_wait_s() -> float:
    """spawn 后等就绪的有界等待（XIAOLEI_DAG_MONITOR_WAIT，默认 30s；<=0 跳过等待）。

    2026-11-29 真机实测：main.py 冷启动约 14s（装了 chromadb 后更慢），
    旧默认 10s 会在服务真正起来前就放弃并误报「服务未就绪」。30s 只是上限，
    探针一健康就立刻返回，不会等满。
    """
    try:
        return float(os.environ.get("XIAOLEI_DAG_MONITOR_WAIT", "30"))
    except (TypeError, ValueError):
        return 30.0


def ensure_dag_monitor_service() -> bool:
    """保证监控服务可达，供自动开浏览器前兜底（治「编排执行中监控页打不开」）。

    现场（2026-11-28）：B7 建机点在编排**执行中**就 `open` 了
    http://127.0.0.1:8001/dag-monitor.html，而 8001（main.py）的生命周期只有
    Electron 桌面壳（ui/omb/electron-xlb/service.mjs）管着，CLI 路径无人保证它活着
    → 执行中打开必然 ERR_CONNECTION_REFUSED；Electron（连带 8001）是编排**结束后**
    才由 chat_handler._start_electron_monitor 拉起 → 用户观感「执行成功后才打得开」。

    口径：
    - 探测 {base}/api/health，健康 → True（零 spawn，快路径）；
    - 不健康且 base 是环回 → 后台 spawn 仓库 main.py（复用 service.mjs 的
      「已健康绝不杀、缺了才起」语义的缺了才起半边），再有界等待
      XIAOLEI_DAG_MONITOR_WAIT（默认 30s；<=0 不等）；
    - 非环回 base（用户自定义 XIAOLEI_DAG_MONITOR_BASE 指向他处）→ 只探测不 spawn，
      返回探测结果；
    - 起不来（无 main.py / spawn 失败 / 等超）→ False，调用方照旧打印 URL + 开浏览器
      （标签页留着，服务起来后刷新即可），但多打一句准话。

    本函数是同步阻塞（最坏 = 等待窗口）：B7 建机点调用会顺延首个 agent 起跑，
    默认 30s 上限（真机实测 main.py 冷启动约 14s，10s 会误报未就绪）；
    探针一健康立即返回，不想要等待设 0。
    """
    base = _monitor_base()
    if _probe_monitor_base(base):
        return True
    if not _monitor_host_is_loopback(base):
        return False
    if not _spawn_monitor_service(base):
        return False
    wait_s = _monitor_wait_s()
    if wait_s > 0:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if _probe_monitor_base(base, timeout_s=1.0):
                return True
    return _probe_monitor_base(base, timeout_s=1.0)


def print_dag_monitor_url() -> None:
    """打印 DAG 监控网页 URL 并尝试自动打开浏览器。

    只需 run_id 已设置（js_workflow.run() 入口已设），不依赖状态机实例，
    因此可在 build_and_arm 成功后立即调用，让用户在编排执行期间
    就能通过浏览器查看 DAG 状态机，而不必等到编排全部结束。

    2026-11-28: 打开前先 ensure_dag_monitor_service() —— 8001 没起时后台拉起
    main.py 并等就绪，杜绝「执行中自动开的标签页是 ERR_CONNECTION_REFUSED」。
    服务起不来时照旧开浏览器（标签页留着刷新）+ 打一句「服务未就绪」的准话。
    """
    run_id = current_run_id()
    if not run_id:
        return
    # 双通道去重：编排期建机点已开过该 run 的监控面 → 结尾不再重复开窗。
    if not claim_monitor_open(run_id):
        return
    try:
        base = _monitor_base()
        url = f"{base}/dag-monitor.html?runId={run_id}"
        cli.colors.print_info("")
        cli.colors.print_info(f"📊 DAG 监控网页: {url}")
        cli.colors.print_info(f"   在浏览器打开即可查看实时/历史 DAG 状态（运行 ID: {run_id}）")
        reachable = ensure_dag_monitor_service()
        if not reachable:
            cli.colors.print_warning(
                "   ⚠️ 监控服务尚未就绪（端口未监听）—— 页面可能打开失败，稍后刷新重试"
            )
        import subprocess
        try:
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            import webbrowser
            webbrowser.open(url)
    except Exception:
        pass


def reset_budget(budget: int = 0) -> None:
    """run() 入口调: 清零总量/在飞, 设预算 (0 = 关预算, 纯 cap 模式)。"""
    _WF_BUDGET.reset(budget)
