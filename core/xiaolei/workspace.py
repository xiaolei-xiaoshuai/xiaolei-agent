"""Agent 独立工作区（WorkspaceManager）。

为什么需要（2026-11-20 用户拍板，第 2/3 条洞察）：
  ① 写入位置不该基于项目目录 —— 编排/子代理写文件会污染仓库（历次现场：仓库
     根下长出的 `Desktop/chess_game/`、`desktop/` 都是幻觉产物）；
  ② 每个编排 Agent 必须有**自己**的工作区 —— 否则 3 个节点各覆盖写一次
     `~/Desktop/v2_result.txt`，互相盖掉彼此的交付物。

目录布局（每个 Agent 一份，按 session_id + label 唯一定位）::

    ~/.xiaolei/workspaces/<session_id>_<label_hash>/
        ├── inputs/       输入素材
        ├── outputs/      交付物（write_file 的相对路径默认落这里）
        ├── temp/         中间产物
        ├── logs/         该 agent 自己的日志
        ├── metadata.json 元数据（session_id / label / created_at）
        └── state.json    状态（files_written / updated_at）

═══ 绑定模型（本轮的核心设计取舍）═══

本模块**默认不生效**：只有调用方用 `bind_agent_workspace()` 绑定了某个 agent，
`current_workspace()` 才返回非 None，write_file 才会把相对路径重映射进该 agent
的 outputs/。未绑定 → 完全走旧行为（零回归、零撞车）。

这么做是因为绑定点（`js_workflow._handle_ipc` 的 agent 分支 /
`orchestrator._execute_agent`）当前是他人 dirty 工作线在改的热点文件，直接动会
撞车。把「能力」和「接线」拆开：能力先落地并可测，接线等脏文件归主后一行
`with bind_agent_workspace(...):` 即可通电。

ContextVar 而非全局：asyncio 任务树继承，并行节点各自绑定互不串扰（与
`exec_context._EXEC_SOURCE` 同款口径）。

═══ 激活前置条件（通电前必须补，否则会引入回归）═══

`completion_contract._required_file_present` 的比对口径决定了哪类路径可以安全
改道（2026-11-20 现场核对）:
  · **裸文件名**（`v2_result.txt`，无 `/`）→ 契约按 basename 在「本次 run 真实写
    过的文件」里找，「写哪儿都算交付」→ **改道安全**；
  · **含目录的相对路径**（`src/engine.js`）→ `is_bare=False`，严格按 cwd 判存在
    → 改道后 cwd 下没有，**会被判「缺少必需文件」，节点假失败**。

所以通电前要先给契约补一条：把当前 agent 的工作区 outputs/ 加进判定目录
（`hint_dirs` 不够 —— 非 bare 路径根本走不到 hint 分支，得在 `is_bare` 判定
之前加一条「工作区 outputs 下存在即满足」）。**这条没补就通电 = 用「节点假失败」
换「仓库干净」，得不偿失**，宁可让能力件继续空转。

接线点（两处，各一行 `with bind_agent_workspace(...):`）:
  · 子代理: `agents/subagent/spawn.py` 的 `asyncio.ensure_future(run_react_guarded(...))`
    之前 —— Task 创建时快照 context，所以绑定只需包住 `ensure_future` 那一行；
  · 编排节点: `orchestration/orchestrator.py` 的
    `exec_task = asyncio.ensure_future(pool_agent.execute(task))` 之前（同理）。
两者当前都是他人 dirty 工作线（DAG 监控网页）在改的文件，故本轮只落地能力件。

路径安全红线：
  · `_safe_name()` 只认 basename —— `../..`、`/etc/passwd` 一律打回，绝不穿越出
    工作区（宁可报错，不把用户真想写到别处的路径偷偷搬走 —— 与
    `tool_registry._remap_workspace_desktop_path` 的「只认 Desktop 这一层」同款保守）。
  · root 懒解析 + 可注入（env `XIAOLEI_WORKSPACES_ROOT` / `set_workspaces_root()`），
    **测试绝不能写真生产目录** `~/.xiaolei/`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, List, Optional

__all__ = [
    "WorkspaceManager",
    "workspaces_root",
    "set_workspaces_root",
    "reset_workspaces_root",
    "bind_agent_workspace",
    "current_workspace",
    "current_workspace_key",
    "default_workspace_manager",
    "resolve_in_workspace",
    "resolve_existing_in_workspace",
    "workspace_key_for",
]

# ── root 懒解析（哨兵 None；勿在 import 期固化到真实家目录，同 plugin_registry
#    _USER_PLUGINS_DIR 先例 —— 收集期提前 import 会固化，守卫盯的就是这个）──
_ROOT_OVERRIDE: Optional[str] = None

_DEFAULT_ROOT = os.path.join("~", ".xiaolei", "workspaces")


def workspaces_root() -> str:
    """工作区根目录（懒解析）。优先级：set_workspaces_root() > env > ~/.xiaolei/workspaces。"""
    if _ROOT_OVERRIDE is not None:
        return _ROOT_OVERRIDE
    env = (os.environ.get("XIAOLEI_WORKSPACES_ROOT") or "").strip()
    if env:
        return os.path.expanduser(env)
    return os.path.expanduser(_DEFAULT_ROOT)


def set_workspaces_root(path: str) -> None:
    """显式覆盖 root（测试/沙盒用）。传 "" 或 None 恢复默认解析。"""
    global _ROOT_OVERRIDE
    _ROOT_OVERRIDE = os.path.expanduser(path) if path else None


def reset_workspaces_root() -> None:
    """清掉覆盖，回到默认解析（测试 teardown 用）。"""
    global _ROOT_OVERRIDE
    _ROOT_OVERRIDE = None


# ══════════════════════════════════════════════════════════════════════
# 绑定（ContextVar）
# ══════════════════════════════════════════════════════════════════════

# 存的是 workspace key（不是路径），路径由 manager 现算 —— root 可被测试换掉，
# 绑定早于 root 解析时也不会固化旧 root。
_BOUND_WS: ContextVar = ContextVar("xlb_agent_workspace", default="")


def workspace_key_for(session_id: str, label: str) -> str:
    """工作区 key：`session_<hash(label)>` —— 每个 agent label 一份，互不覆盖。

    label 进 hash 而不是原文：LLM 写的 label 可能是中文/带空格/超长，直接当目录名
    各平台行为不一致（同 `js_workflow._safe_run_name` 口径）。session_id 原文保留
    便于人肉定位是哪个会话的产物。
    """
    sid = re.sub(r"[^\w.-]", "_", (session_id or "nosid").strip() or "nosid")
    lh = hashlib.md5((label or "").encode("utf-8")).hexdigest()[:8]
    return f"{sid}_{lh}"


def current_workspace_key() -> str:
    """当前绑定的 workspace key（未绑定 → ""）。"""
    return _BOUND_WS.get()


@contextmanager
def bind_agent_workspace(session_id: str, label: str,
                         manager: Optional["WorkspaceManager"] = None) -> Iterator[str]:
    """把「当前 agent 的工作区」绑进 ContextVar，yield 工作区绝对路径。

    用法（接线点，一行通电）::

        with bind_agent_workspace(session_id, label) as ws:
            await py_agent(prompt, opts)   # 其内 write_file 的相对路径落 ws/outputs/

    幂等：嵌套绑定以最内层为准；退出恢复外层（token 精确配对，同
    `exec_context.exec_source` 口径）。未绑定时 current_workspace() 返回 None →
    write_file 走旧行为，这是本模块零回归的保证。
    """
    mgr = manager or default_workspace_manager()
    key = workspace_key_for(session_id, label)
    path = mgr.ensure(key, session_id=session_id, label=label)
    token = _BOUND_WS.set(key)
    try:
        yield path
    finally:
        _BOUND_WS.reset(token)


def current_workspace(manager: Optional["WorkspaceManager"] = None) -> Optional[str]:
    """当前 agent 的工作区绝对路径；未绑定 → None。"""
    key = _BOUND_WS.get()
    if not key:
        return None
    mgr = manager or default_workspace_manager()
    return mgr.path_for(key)


# ══════════════════════════════════════════════════════════════════════
# 路径安全
# ══════════════════════════════════════════════════════════════════════

_UNSAFE_NAME_RE = re.compile(r"[^\w.\-]")


def _safe_name(name: str) -> str:
    """文件名安全化：只认 basename，非 [\\w.-] 一律 _，空 → unnamed。

    红线：`..` / 绝对路径 / 含分隔符的串一律不认（basename 已经吃掉目录部分，
    `..` 被 `\\W` 打回）—— 绝不穿越出工作区。
    """
    base = os.path.basename((name or "").replace("\\", "/").strip())
    base = _UNSAFE_NAME_RE.sub("_", base).strip("._")
    return base or "unnamed"


# ══════════════════════════════════════════════════════════════════════
# WorkspaceManager
# ══════════════════════════════════════════════════════════════════════

_SUBDIRS = ("inputs", "outputs", "temp", "logs")


class WorkspaceManager:
    """Agent 工作区的创建/读写/清理。纯本地 IO，不 import 任何 V2 引擎件。"""

    def __init__(self, root: Optional[str] = None):
        self._root = root

    # ── 路径 ──

    @property
    def root(self) -> str:
        return self._root if self._root is not None else workspaces_root()

    def path_for(self, key: str) -> str:
        """key → 工作区绝对路径（不创建）。"""
        return os.path.join(self.root, _safe_name(key))

    def ensure(self, key: str, session_id: str = "", label: str = "") -> str:
        """确保工作区存在（含四个子目录 + metadata.json），返回绝对路径。

        幂等：已存在只补缺失的子目录，不覆盖已有 metadata。
        """
        path = self.path_for(key)
        for sub in _SUBDIRS:
            os.makedirs(os.path.join(path, sub), exist_ok=True)
        self._write_metadata(path, key, session_id, label)
        return path

    # ── 读写 ──

    def write_output(self, key: str, filename: str, content: str) -> str:
        """写入 outputs/<filename>，返回绝对路径，并记进 state.json。"""
        path = self.ensure(key)
        target = os.path.join(path, "outputs", _safe_name(filename))
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        self._record_written(path, target)
        return target

    def read_output(self, key: str, filename: str) -> Optional[str]:
        """读 outputs/<filename>；不存在 → None。"""
        target = os.path.join(self.path_for(key), "outputs", _safe_name(filename))
        if not os.path.isfile(target):
            return None
        with open(target, "r", encoding="utf-8") as f:
            return f.read()

    def write_temp(self, key: str, filename: str, content: str) -> str:
        """写入 temp/<filename>（中间产物，不进交付物账）。"""
        path = self.ensure(key)
        target = os.path.join(path, "temp", _safe_name(filename))
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return target

    def outputs_dir(self, key: str) -> str:
        return os.path.join(self.path_for(key), "outputs")

    def files_written(self, key: str) -> List[str]:
        """state.json 里记的已写交付物列表（供交接/契约核对）。"""
        st = self._read_json(os.path.join(self.path_for(key), "state.json"))
        return list(st.get("files_written") or [])

    # ── 生命周期 ──

    def cleanup(self, key: str) -> bool:
        """删除整个工作区；不存在 → False。"""
        import shutil

        path = self.path_for(key)
        if not os.path.isdir(path):
            return False
        shutil.rmtree(path, ignore_errors=True)
        return not os.path.isdir(path)

    def list_workspaces(self) -> List[Dict[str, Any]]:
        """列出 root 下所有工作区（key / path / metadata）。root 不存在 → []。"""
        root = self.root
        if not os.path.isdir(root):
            return []
        out: List[Dict[str, Any]] = []
        for entry in sorted(os.listdir(root)):
            full = os.path.join(root, entry)
            if not os.path.isdir(full):
                continue
            out.append({
                "key": entry,
                "path": full,
                "metadata": self._read_json(os.path.join(full, "metadata.json")),
            })
        return out

    # ── 内部 ──

    def _write_metadata(self, path: str, key: str,
                        session_id: str, label: str) -> None:
        mp = os.path.join(path, "metadata.json")
        if os.path.isfile(mp):
            return  # 已存在不覆盖（created_at 要保持首次创建时刻）
        self._dump_json(mp, {
            "key": key,
            "session_id": session_id,
            "label": label,
            "created_at": time.time(),
        })

    def _record_written(self, ws_path: str, file_path: str) -> None:
        sp = os.path.join(ws_path, "state.json")
        st = self._read_json(sp)
        files = list(st.get("files_written") or [])
        if file_path not in files:
            files.append(file_path)
        st["files_written"] = files
        st["updated_at"] = time.time()
        self._dump_json(sp, st)

    @staticmethod
    def _read_json(path: str) -> Dict[str, Any]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _dump_json(path: str, payload: Dict[str, Any]) -> None:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


# ── 进程级单例（root 懒解析，故可安全长驻）──
_default_manager: Optional[WorkspaceManager] = None


def default_workspace_manager() -> WorkspaceManager:
    global _default_manager
    if _default_manager is None:
        _default_manager = WorkspaceManager()
    return _default_manager


# ══════════════���═══════════════════════════════════════════════════════
# tool_registry 接线用的纯函数
# ══════════════════════════════════════════════════════════════════════

def resolve_in_workspace(path: str, manager: Optional[WorkspaceManager] = None) -> str:
    """把**相对**写入路径重映射进当前 agent 工作区的 outputs/。

    判定口径（保守，宁可不映射也不误搬）：
      · 未绑定工作区 → 原样返回（旧行为，零回归）；
      · 绝对路径（`/...`）→ 不动（用户显式指定了位置，尊重）；
      · `~/...` / `桌面上/` / `桌面/` → 不动（已有 Desktop 重映射链路负责，
        别两套逻辑抢同一个路径）；
      · 其余相对路径 → `<ws>/outputs/<path>`（path 内目录部分保留，
        如 `src/engine.js` → `<ws>/outputs/src/engine.js`）。

    注意只吃「写入」侧：read_file 也调它，是为了让 agent 能读回自己刚写的
    outputs 文件（上下游一致，同 `test_regress_tilde_path_rewritten_to_cwd_desktop`
    里 read_file 上下游一致那条守卫的口径）。
    """
    if not path:
        return path
    ws = current_workspace(manager=manager)
    if not ws:
        return path

    raw = str(path).strip()
    # 绝对路径 / 家目录写法 → 不动
    if raw.startswith("/") or raw.startswith("~"):
        return raw
    if raw.startswith(("桌面上/", "桌面/")):
        return raw
    if re.match(r"^[A-Za-z]:[\\/]", raw):  # Windows 盘符
        return raw

    # 归一化掉 ./ 前缀，但保留内部目录结构
    rel = raw.lstrip("/")
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return raw  # 含穿越意图 → 交回原路径让既有守卫报错
    # 每一段都做安全化（防 `../../etc` 藏在中间段，不只防最后一段）
    safe_parts = [_safe_name(p) for p in parts]
    return os.path.join(ws, "outputs", *safe_parts)


def resolve_existing_in_workspace(path: str,
                                  manager: Optional[WorkspaceManager] = None) -> str:
    """读取侧的保守解析：**工作区里存在**才映射到工作区，否则原样返回。

    为什么与写入侧（resolve_in_workspace）不同：
    写入无脑进工作区是用户的诉求（「写入位置该在 .xiaolei 下的专门区域」）；但读取
    无脑映射会**静默读错文件** —— 被绑定的 agent 调 `read_file("core/paths.py")` 想读
    **仓库**源码，映射后变成读工作区 outputs 下的同名影子文件（不存在则报「文件不
    存在」，存在则读到一个陈旧副本，两种都是错的）。

    所以读取只在「工作区里真有这份文件」时才改道 —— 那是 agent 自己刚写的交付物，
    读回来天经地义；其余一律走原路径，仓库读取零影响（上下游一致）。
    """
    if not path:
        return path
    ws = current_workspace(manager=manager)
    if not ws:
        return path
    candidate = resolve_in_workspace(path, manager=manager)
    if candidate == path:
        return path
    try:
        if os.path.exists(candidate):
            return candidate
    except OSError:
        pass
    return path
