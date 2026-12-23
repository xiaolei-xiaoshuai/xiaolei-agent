"""Subagent 系统 — 代理类型 + 会话管理"""

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional
from uuid import uuid4
from core.multi_agent_v2.prompts import get_builder
_builder = get_builder()

# M6: 非终态 (pending/running) 会话的崩溃残留判定阈值 — 超过此秒数仍非终态
# 视为"进程崩溃/被 kill 后的孤儿", 加载时回收为 interrupted。
# 取值依据: 子代理内层硬超时 _SUBAGENT_TIMEOUT=300s + 收尾余量 60s + 编排排队,
# 1 小时远超任何合法在跑时长, 又不会把刚落盘 pending 的新会话误回收。
_STALE_RUNNING_TTL_S = 3600

# 终态集合 — 这些状态不再被崩溃回收改写
_TERMINAL_STATES = frozenset({"completed", "error", "idle_timeout", "interrupted"})


class AgentProfile(str, Enum):
    """代理类型 — 对应不同的工具权限和系统提示

    V2 定义：每种 profile 都有清晰的可做/不可做（disallowed）区分，
    配合 system_hint 提示词，profile 才有实际意义。
    所有 profile 的设计均遵循 OpenCode 设计哲学，避免 allowed=None 导致的死锁。
    """
    EXPLORE = "explore"
    BUILD = "build"
    GENERAL = "general"
    ANALYZE = "analyze"
    READ_WRITE = "read_write"  # 分析+写报告，可派只读子代理
    ORCHESTRATOR = "orchestrator"


# ════════════════════════════════════════════════════════════════
# 方案④: 父上下文继承档位 — 单一来源 (spawn.py 重新导出, 勿散字面量)
#   "none" — 不注入父上下文 (子代理零继承, 省 token, 任务自包含时用)
#   "all"  — 全量继承 (现状, 默认, 向后兼容): task[:500] + conversation[:1000] + tool_results[:2000] + artifacts
#   "N"    — 数字字符串 (如 "3"): 与 all 相同, 仅 tool_results 取最近 N 轮
FORK_TURNS_GEARS = ("none", "all")
FORK_TURNS_DEFAULT = "all"
_FORK_TASK_CAP = 500            # task 字段字数上限
_FORK_CONVERSATION_CAP = 1000   # conversation 字段字数上限
_FORK_TOOL_RESULTS_CAP = 2000   # tool_results 字段字数上限 (N 档先截最近 N 轮再套此上限)

# V1-F5: 可派子代理类型 — 从 AgentProfile 派生的单一来源。
# orchestrator 是顶层编排角色, 不作为可派子代理类型。
# registry 主代理侧 / tool_handler 子代理侧 / task.txt 文档共用此 enum,
# 杜绝"手工 4 值列表与引擎 6 profile 漂移"(read_write 支持但 LLM 传不了)
SUBAGENT_TYPE_ENUM = [p.value for p in AgentProfile if p is not AgentProfile.ORCHESTRATOR]


# 每种 profile 的工具白名单/黑名单配置 + 角色提示词
# V1→V2: 参照 OpenCode (opencode_副本) agent 定义风格重写为专业角色提示
#   - 第一行: 角色定位（一句话）
#   - 优势: 具体工具使用场景
#   - 行为准则: 清晰的可做/不可做
#   - 输出预期: 主代理期望的格式



# 5 个 profile 的差异化权限（修复 #016）
# 设计原则：
#   - allowed=None（不硬限制）→ 避免 plan_manager 死锁
#   - disallowed 按 profile 风险分层 → 真正差异化
#   - task/orchestrate 对全部 profile 开放——复杂任务（项目分析/多模块探索等）
#     都该能派子代理；防递归（子代理禁止再造子代理）由 spawn.py #014 独立保证，
#     不在这里按 profile 锁死。只保留"写文件/执行"等高危工具的分层限制。
# 配合 system_hint 提示词，profile 才有实际意义。
PROFILE_PERMISSIONS = {
    AgentProfile.EXPLORE: {
        # 只读型：禁写、禁执行脚本 (execute_python)、禁联网 (shell 门管)。
        # 2026-11-05: 放开 execute_shell 为**受控只读 shell** (readonly_shell=True) —
        # 子代理可用 strings/grep/npx @electron/asar 等只读命令看二进制/asar 包,
        # 但仍禁写/删/联网/后台 (tool_registry._is_readonly_shell_allowed 兜底)。
        "allowed": None,
        "disallowed": ["write_file", "edit_file", "execute_python"],
        "readonly_shell": True,
        "system_hint": _builder.get_agent_prompt("explore"),
    },
    AgentProfile.BUILD: {
        # 构建型：可写可调子代理（单一任务不递归即可，防递归由 spawn.py 保证）
        "allowed": None,
        "disallowed": [],
        "system_hint": _builder.get_agent_prompt("build"),
    },
    AgentProfile.GENERAL: {
        # 通用型：全能力（含子代理），防递归由 spawn.py 保证
        "allowed": None,
        "disallowed": [],
        "system_hint": _builder.get_agent_prompt("general"),
    },
    AgentProfile.ANALYZE: {
        # 分析型：禁写、禁执行脚本 (execute_python)、禁联网 (shell 门管)。
        # 2026-11-05: 同 EXPLORE — 放开 execute_shell 为受控只读 shell
        # (readonly_shell=True), 子代理可真能把 800MB asar 这类二进制探查干完
        # (npx @electron/asar list / strings), 写/删/联网仍被 tool_registry 拦死。
        "allowed": None,
        "disallowed": ["write_file", "edit_file", "execute_python"],
        "readonly_shell": True,
        "system_hint": _builder.get_agent_prompt("analyze"),
    },
    AgentProfile.READ_WRITE: {
        # 读写分析型：能读能写能派子代理，但不能执行任意Python
        # 适合需要产出报告的场景 — 自己读文件、派只读子代理分析、写最终报告
        "allowed": None,
        "disallowed": ["execute_python"],  # 禁高危执行，保留shell和文件操作
        "system_hint": _builder.get_agent_prompt("read_write"),
    },
    AgentProfile.ORCHESTRATOR: {
        # 编排型：能调 task / orchestrate（核心能力），但本身不能写文件
        "allowed": None,
        "disallowed": ["write_file", "edit_file"],  # 编排者不直接写，由子代理写
        "system_hint": _builder.get_agent_prompt("orchestrator"),
    },
}


@dataclass
class SubagentSession:
    """子代理会话"""
    session_id: str
    parent_session_id: str
    profile: AgentProfile
    task_description: str
    state: str = "pending"  # pending / running / completed / error
    # 方案②: 当前 phase (phase_machine.PHASE_* 常量) — 子代理"做到哪一步了"可观测。
    # 纯观测字段, 不参与 state 生命周期, 不影响现有守卫。
    phase: str = "exploring"
    result: Optional[str] = None
    error: Optional[str] = None
    start_time: float = 0.0
    end_time: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(cls, parent_id: str, profile: AgentProfile,
               task: str, **meta) -> "SubagentSession":
        return cls(
            session_id=uuid4().hex[:12],
            parent_session_id=parent_id,
            profile=profile,
            task_description=task,
            metadata=meta,
        )


@dataclass
class OrchestrationTask:
    """编排任务定义 — 对应 OpenCode 的 TaskDef"""
    id: str
    description: str
    prompt: str
    agent: Optional[AgentProfile] = None
    depends_on: List[str] = field(default_factory=list)


@dataclass
class OrchestrationResult:
    """编排结果"""
    task_id: str
    success: bool
    output: str = ""
    error: str = ""
    # L1 交接卡: 该子代理的 读/写 拆分 + 终态 + session_id (失败/带 partial 时填)。
    # 默认 None → orchestrate() 的 XML 渲染可据此输出 <subagent_handoff> 块, 零回归。
    handoff: Optional[Dict[str, Any]] = None


class SubagentSessionManager:
    """子代理会话管理器（in-memory + JSON 持久化）"""

    def __init__(self):
        self._sessions: Dict[str, SubagentSession] = {}
        self._parent_index: Dict[str, List[str]] = {}  # parent_id → [session_id]
        self._storage_dir = None

    def _get_storage_dir(self) -> str:
        if self._storage_dir is None:
            import os
            from core.paths import state_dir
            # 2026-09-20 审计: 原硬编码 ~/.xiaolei, 绕过 XIAOLEI_STATE_DIR (hermetic 约定)
            base = str(state_dir() / "subagent_sessions")
            os.makedirs(base, exist_ok=True)
            self._storage_dir = base
        return self._storage_dir

    def _save_session(self, session: SubagentSession):
        """持久化单个会话到 JSON 文件"""
        import json, os
        try:
            path = os.path.join(self._get_storage_dir(), f"{session.session_id}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({
                    "session_id": session.session_id,
                    "parent_session_id": session.parent_session_id,
                    "profile": session.profile.value,
                    "task_description": session.task_description[:500],
                    "state": session.state,
                    "phase": session.phase,
                    "result": (session.result or "")[:5000],
                    "error": session.error,
                    "start_time": session.start_time,
                    "end_time": session.end_time,
                    "metadata": session.metadata,
                }, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _load_sessions(self):
        """从 JSON 文件恢复所有会话"""
        import json, glob, os
        try:
            dir_path = self._get_storage_dir()
            for path in glob.glob(os.path.join(dir_path, "*.json")):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    session = SubagentSession(
                        session_id=data["session_id"],
                        parent_session_id=data.get("parent_session_id", ""),
                        profile=AgentProfile(data.get("profile", "general")),
                        task_description=data.get("task_description", ""),
                        state=data.get("state", "completed"),
                        phase=data.get("phase", "exploring"),
                        result=data.get("result"),
                        error=data.get("error"),
                        start_time=data.get("start_time", 0),
                        end_time=data.get("end_time", 0),
                        metadata=data.get("metadata", {}),
                    )
                    self._sessions[session.session_id] = session
                    if session.parent_session_id not in self._parent_index:
                        self._parent_index[session.parent_session_id] = []
                    self._parent_index[session.parent_session_id].append(session.session_id)
                    self._reclaim_if_stale(session, path)
                except Exception:
                    pass
        except Exception:
            pass

    def _reclaim_if_stale(self, session: SubagentSession, path: str) -> None:
        """M6: 崩溃残留回收 — 非终态且超龄的会话落 interrupted 并回写 JSON。

        缺了这步, 进程被 kill 后 ~/.xiaolei/subagent_sessions/*.json 会永久停在
        pending/running (观测上"永远在跑")。仅按 TTL 判定, 不碰同进程刚落盘的
        新会话 (age 未超阈值直接返回), 也不改写任何终态。
        """
        import os
        if session.state in _TERMINAL_STATES:
            return
        try:
            _anchor = session.start_time or os.path.getmtime(path)
        except Exception:
            return
        if not _anchor or (time.time() - _anchor) <= _STALE_RUNNING_TTL_S:
            return
        session.state = "interrupted"
        session.error = session.error or "会话非终态超龄 (进程崩溃/重启后回收)"
        session.metadata.setdefault("recovered_after_crash", True)
        # 2026-10-09 归因拆分: 显式标注回收原因, 让"环境层崩溃回收"能从
        # "子代理真失败"里直接分类 (靠 error 字符串猜太脆)。
        session.metadata.setdefault("reclaim_reason", "stale_ttl")
        if not session.end_time:
            session.end_time = time.time()
        self._save_session(session)

    def create(self, parent_id: str, profile: AgentProfile,
               task: str, **meta) -> SubagentSession:
        session = SubagentSession.create(parent_id, profile, task, **meta)
        self._sessions[session.session_id] = session
        if parent_id not in self._parent_index:
            self._parent_index[parent_id] = []
        self._parent_index[parent_id].append(session.session_id)
        self._save_session(session)
        return session

    def update(self, session_id: str, **kwargs):
        if session_id in self._sessions:
            for k, v in kwargs.items():
                setattr(self._sessions[session_id], k, v)
            self._save_session(self._sessions[session_id])

    def get(self, session_id: str) -> Optional[SubagentSession]:
        return self._sessions.get(session_id)

    def get_children(self, parent_id: str) -> List[SubagentSession]:
        child_ids = self._parent_index.get(parent_id, [])
        return [s for s in (self._sessions.get(cid) for cid in child_ids) if s]

    def remove(self, session_id: str):
        if session_id in self._sessions:
            parent_id = self._sessions[session_id].parent_session_id
            del self._sessions[session_id]
            if parent_id in self._parent_index:
                self._parent_index[parent_id] = [
                    cid for cid in self._parent_index[parent_id] if cid != session_id
                ]


# 全局会话管理器单例
_session_manager: Optional[SubagentSessionManager] = None


def get_session_manager() -> SubagentSessionManager:
    global _session_manager
    if _session_manager is None:
        _session_manager = SubagentSessionManager()
        _session_manager._load_sessions()
    return _session_manager
