"""本地 llama-server fork 提供商 (Ternary-Bonsai-2-27B, OpenAI 兼容, http://127.0.0.1:8080/v1)

模型: /Users/Admin/.lmstudio/models/prism-ml/Ternary-Bonsai-2-27B/Ternary-Bonsai-2-27B-PQ2_0.gguf
PrismML 三元 (ternary) 量化 MoE — 旋转基底 H 不可交换, LM Studio 与原版 llama.cpp
均无法正确加载 (原版 Q2_0 甚至不报错但输出胡话), 只有 ~/Bonsai-demo 的 fork 二进制
能跑 (见其 AGENTS.md "Model format" 节)。本机惯用启动:
    BONSAI_CTX=262144 ./scripts/start_llama_server.sh  → OpenAI 兼容 127.0.0.1:8080/v1

**与 local (1234) 的关系 — 独立档案, 勿改宽 local** (技能规则):
  - 8080 是独立后端 (fork 进程), 不是 Ollama/LM Studio 生态
  - local 档案 2026-10-01 回归根因 = model_passthrough=True + available() 恒真
    抢走 "/" slug 路由 → 本档案 model_passthrough 保持 False

**实测语义 (2026-10-06 真接口探, 见 2026-10-06-bonsai-...-plan.md)**:
  - /v1/models 的 model id 是 GGUF 全路径; 服务端接受任意 model 名 (探 "x" 通过)
    → default_model 用短名 "ternary-bonsai-27b" (keyword "bonsai" 命中路由,
    且不含 "/" 不触发 passthrough slug 规则)
  - 思考型模型: 答案可能全在 reasoning_content (content 空), 也可能 content 非空
    → reasoning_fallback=True + force_non_stream=True (思考模型非流式更稳, 同 local)
  - 思考预算: 请求级 thinking_budget_tokens 参数有效 (512 → 正常截断);
    BONSAI_THINKING_BUDGET env 非数字空串 → 不注入
  - mmproj 已挂载 (/v1/models capabilities 含 multimodal) → supports_vision=True

**自动检测启用** (同 local 模式):
  探 8080 /v1/models 端点 (30s TTL 缓存), 活着且有任一模型才注册。
  端点没起 (CI/测试/多数环境) → 不注册, 零全局影响。
  测试宇宙 conftest 设 BONSAI_SERVER_DISABLED=1 → 永不注册;
  BONSAI_SERVER_ENABLED=1 → 强制注册 (测试/CI 模拟端点, 同 LLM_LOCAL_ENABLED)。

**自动拉起 (opt-in, 2026-10-06)**:
  BONSAI_AUTO_START=1 (os.environ 或仓库 .env) → fork 没起也乐观注册, 无需手动
  终端拉服务; 真正 spawn 推迟到 ensure_ready (仅真正路由到本档案时触发,
  调用方 to_thread 包裹):
    - _spawn_launcher: setsid detach-spawn ~/Bonsai-demo/scripts/start_llama_server.sh
      (BONSAI_AUTO_START_SCRIPT 可覆盖), 日志落 ~/.xiaolei/bonsai_server.log, agent
      退出不带跑它, 服务常驻;
    - _ensure_bonsai_server: 幂等 (本进程只试一次), 阻塞轮询 /v1/models 直到就绪
      (BONSAI_AUTO_START_TIMEOUT, 默认 420s — 实测 27B ctx=262144 全量加载约 4min, 留余量);
    - _selection_is_bonsai gate: 只有 model_selection.json 指向 bonsai 才真 spawn,
      deepseek 会话不白拉 27B; available() 乐观分支与注册门共用该 gate 保持隔离。
  默认关 (CI/多环境安全); 关了则完全回退到"探活才注册"的原语义。
"""

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.engine.provider_base import ProviderProfile
from core.engine.provider_registry import register_provider

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "ternary-bonsai-27b"  # 短名: fork 接受任意 model 名 (实测), keyword "bonsai" 命中路由

# TTL 缓存 (同 local 模式): 30s 内同 base_url 复用探测结果, 防反复 2s 超时
_TTL = 30.0
_probe_cache: dict = {"ts": 0.0, "ok": False, "url": ""}


def bonsai_server_alive(base_url: str = "", timeout: float = 2.0, *,
                        use_cache: bool = True) -> bool:
    """探 llama-server fork /models 端点, 可达且返回任一模型 → True。

    use_cache=True 时 30s 内同 base_url 复用上次结果 (防运行时反复探超时)。
    失败 (端点没起 / 超时 / 无模型 / 解析错误) → False, 本档案不可用。
    """
    global _probe_cache
    base = (base_url or os.environ.get("BONSAI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    now = time.monotonic()
    if use_cache and _probe_cache["url"] == base and (now - _probe_cache["ts"]) < _TTL:
        return _probe_cache["ok"]
    try:
        import urllib.request
        req = urllib.request.Request(
            base + "/models", headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        # OpenAI compat: {"data":[{"id":"..."}]}
        # llama.cpp fork: {"models":[{"name":"...","model":"..."}]}
        if isinstance(data, list):
            ok = any(isinstance(m, dict) and (m.get("id") or m.get("name")
                                               or m.get("model"))
                     for m in data)
        elif isinstance(data, dict):
            if "data" in data:
                ok = any(isinstance(m, dict) and str(m.get("id", "")).strip()
                         for m in data.get("data", []))
            elif "models" in data:
                ok = any(isinstance(m, dict) and (str(m.get("name", "")).strip()
                                                   or str(m.get("model", "")).strip())
                         for m in data.get("models", []))
            else:
                ok = False
        else:
            ok = False
        _probe_cache.update(ts=now, ok=ok, url=base)
        return ok
    except Exception as e:
        _probe_cache.update(ts=now, ok=False, url=base)
        logger.debug("bonsai fork 检测: %s 不可达 (%s)", base, e)
        return False


# ── 自动拉起 (opt-in): BONSAI_AUTO_START=1 时, fork 没起则由 agent 自己 detach-spawn
# 启动脚本并阻塞等就绪, 免去手动在终端拉服务。默认关 (CI/多环境安全), 且只有"用户
# 确实选中 bonsai"才真 spawn (避免 deepseek 会话白拉 27B)。幂等: 本进程只尝试一次。
_AUTO_START_STATE = {"tried": False}
_ENSURE_LOCK = threading.Lock()  # 串行化并发等待者: 后到者等先到者完成后再复查探活
_DEFAULT_LAUNCH_SCRIPT = os.path.expanduser("~/Bonsai-demo/scripts/start_llama_server.sh")
_DEFAULT_MODEL_DIR = os.path.expanduser("~/.lmstudio/models/prism-ml/Ternary-Bonsai-2-27B")


def _repo_env_get(key: str, default: str = "") -> str:
    """读 os.environ; 未设则回退解析仓库根 .env (load_dotenv 尚未运行时也生效)。"""
    val = os.environ.get(key, "").strip()
    if val:
        return val
    p = Path(__file__).resolve().parents[4] / ".env"
    if not p.exists():
        return default
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == key:
                return v.strip()
    except OSError:
        return default
    return default


def _auto_start_enabled() -> bool:
    """BONSAI_AUTO_START 开关 (os.environ 优先, 仓库 .env 回退)。默认关。"""
    return _repo_env_get("BONSAI_AUTO_START").lower() in ("1", "true", "yes", "on")


def _resolve_auto_start_script() -> str:
    """启动脚本路径 (BONSAI_AUTO_START_SCRIPT 可覆盖, 默认 ~/Bonsai-demo/...)。"""
    return _repo_env_get("BONSAI_AUTO_START_SCRIPT") or _DEFAULT_LAUNCH_SCRIPT


def _port_host_from_base_url() -> tuple:
    """解析 BONSAI_BASE_URL 的 host/port — fork 必须监听 provider 探的同一端口,
    否则 spawn 成功也连不上 (脚本默认 PORT=8080 常被 shell 残留 env 改写)。"""
    raw = _repo_env_get("BONSAI_BASE_URL", "http://127.0.0.1:8080/v1")
    try:
        from urllib.parse import urlparse
        u = urlparse(raw)
        return (u.hostname or "127.0.0.1"), str(u.port or 8080)
    except Exception:
        return "127.0.0.1", "8080"


def _launch_env() -> dict:
    """拉起脚本的 env: 已知 LM Studio 模型路径作默认, shell 已设同名变量优先。
    PORT/HOST 例外: 强制对齐 BONSAI_BASE_URL (provider 探的端口), 避免 shell 残留
    PORT=xxxx 把 fork 拉错端口。"""
    env = os.environ.copy()
    gguf = os.path.join(_DEFAULT_MODEL_DIR, "Ternary-Bonsai-2-27B-PQ2_0.gguf")
    mmproj = os.path.join(_DEFAULT_MODEL_DIR, "Ternary-Bonsai-2-27B-mmproj-Q8_0.gguf")
    if os.path.isfile(gguf):
        env.setdefault("BONSAI_GGUF", gguf)
    if os.path.isfile(mmproj):
        env.setdefault("BONSAI_MMPROJ", mmproj)
    env.setdefault("BONSAI_CTX", "262144")
    host, port = _port_host_from_base_url()
    env["PORT"] = port            # 脚本: PORT="${PORT:-8080}"
    env["BONSAI_HOST"] = host     # 脚本: HOST="${BONSAI_HOST:-127.0.0.1}"
    return env


def _selection_is_bonsai() -> bool:
    """用户当前选中的 provider/model 是否指向 bonsai (非 bonsai 会话不白拉 27B)。"""
    try:
        from core.engine.model_store import load_selection
        m, p = load_selection()
        return ("bonsai" in (m or "").lower()) or ("bonsai" in (p or "").lower())
    except Exception:
        return False


def _spawn_launcher():
    """detach-spawn 启动脚本 (setsid, agent 退出不带跑它), 日志落 ~/.xiaolei/。"""
    script = _resolve_auto_start_script()
    if not os.path.isfile(script):
        logger.warning("bonsai auto-start: 启动脚本不存在 %s", script)
        return None
    log_dir = os.path.expanduser("~/.xiaolei")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        pass
    log_path = os.path.join(log_dir, "bonsai_server.log")
    logf = open(log_path, "ab")
    proc = subprocess.Popen(
        ["/bin/sh", script],
        env=_launch_env(),
        stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
        start_new_session=True,  # setsid: 脱离本进程, agent 退出后服务仍常驻
    )
    logger.info("bonsai auto-start: 已拉起 %s (pid=%s, 日志 %s)", script, proc.pid, log_path)
    return proc


def _ensure_bonsai_server(base: str) -> bool:
    """fork 没起 + 开 auto-start + 选中 bonsai → 拉起并阻塞等就绪。

    幂等: 本进程只试一次 (tried 门保持原语义, 含 gate 失败也置位)。
    并发: 持 _ENSURE_LOCK 串行 — 若第一个调用者正在 420s 轮询等待, 第二个调用者
    阻塞在锁上等它完成后再复查探活, 而不是在加载窗口内误判"未就绪"直接返回。"""
    base = base.rstrip("/")
    if bonsai_server_alive(base, use_cache=False):
        return True
    if not _auto_start_enabled():
        return False
    with _ENSURE_LOCK:
        if bonsai_server_alive(base, use_cache=False):
            return True
        if _AUTO_START_STATE["tried"]:
            return bonsai_server_alive(base, use_cache=False)
        _AUTO_START_STATE["tried"] = True
        if not _selection_is_bonsai():
            return False
        if _spawn_launcher() is None:
            return False
        try:
            timeout = float(_repo_env_get("BONSAI_AUTO_START_TIMEOUT") or 420)
        except ValueError:
            timeout = 420.0
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if bonsai_server_alive(base, use_cache=False):
                logger.info("bonsai auto-start: fork 就绪 (%s)", base)
                return True
            time.sleep(5)
        logger.warning("bonsai auto-start: 等待 %.0fs 后 fork 仍未就绪", timeout)
        return False


def _merge_trailing_assistants(messages: list) -> list:
    """llama.cpp fork 的 OpenAI 校验比标准服务端严: 消息列表**末尾不得有 ≥2 条
    连续 assistant** (400 'Cannot have 2 or more assistant messages at the end
    of the list', 2026-10-06 cli.py 实链实测复现)。共享 ReAct 循环的历史累积可能
    产出 assistant 尾部 (空 content 的 assistant + 真实回复 assistant), 这里把末尾
    连续 assistant 合并成一条: content 换行拼接, tool_calls 追加保留。

    只处理**末尾**这一处 — 列表中部 assistant+tool+assistant 属于工具往返的正常
    交织, 不合并 (保留 tool 响应顺序)。仅本档案生效: 标准 OpenAI 系服务端不拒
    这种 payload, 不动共享代码 (避免波及其它 provider)。
    """
    msgs = list(messages)
    while (len(msgs) >= 2
           and msgs[-1].get("role") == "assistant"
           and msgs[-2].get("role") == "assistant"):
        prev, last = msgs[-2], msgs[-1]
        content = "\n\n".join(
            c for c in [prev.get("content"), last.get("content")] if c)
        merged = dict(prev)
        if content:
            merged["content"] = content
        tcs = list(prev.get("tool_calls") or []) + list(last.get("tool_calls") or [])
        if tcs:
            merged["tool_calls"] = tcs
        # 保留 last 的 name (若 prev 没有)
        if not merged.get("name") and last.get("name"):
            merged["name"] = last["name"]
        msgs[-2] = merged
        msgs.pop()
    return msgs


def _hoist_system_first(messages: list) -> list:
    """fork Jinja 模板**第二条**硬约束: system 消息必须出现在列表**最前**,
    否则服务端 500 'System message must be at the beginning' (2026-10-06 cli.py
    实链复现: ReAct 历史/工具注入把 system 顶到非首位 → 连续 11 次 500 判 LLM 不可用)。

    做法: 抽出所有 system 合并成一条放最前 (多条则 content 换行拼接), 其余消息
    按原相对顺序保留。无 system 则原样返回。仅本档案生效 — 标准 OpenAI 系服务端
    容忍 system 在中部, 不动共享代码。
    """
    msgs = list(messages)
    systems = [m for m in msgs if m.get("role") == "system"]
    rest = [m for m in msgs if m.get("role") != "system"]
    if not systems:
        return msgs
    if len(systems) == 1:
        return [dict(systems[0])] + rest
    content = "\n\n".join(
        s.get("content") for s in systems if s.get("content"))
    merged = dict(systems[0])
    if content:
        merged["content"] = content
    return [merged] + rest


class BonsaiLlamaServerProfile(ProviderProfile):
    """本地 llama-server fork — 覆写 available (探活门) 与 create_client (占位 key)。"""

    def available(self) -> bool:
        # TTL 缓存探测 (同 local 模式), 避免每次 LLM 调用都探 /models 2s 超时
        if bonsai_server_alive(self.base_url_effective()):
            return True
        # 乐观分支: 开 auto-start 且确实选中 bonsai → 即使 fork 当前没起也 True,
        # 由 ensure_ready 拉起并等就绪; 非 bonsai 会话保持"没起就不可用", 不白拉 27B。
        return _auto_start_enabled() and _selection_is_bonsai()

    def prepare_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # fork 双重硬校验 (2026-10-06 cli.py 实链复现):
        #  1) 末尾不得有 ≥2 条连续 assistant → 400
        #  2) system 必须在列表最前       → 500 (Jinja raise_exception)
        # 仅本档案归一化, 不动共享 ReAct 循环 / 其它 provider。
        return _merge_trailing_assistants(_hoist_system_first(messages))

    def ensure_ready(self) -> bool:
        """真正路由到本档案时才拉起 fork 并等就绪 — 初始化路径零阻塞 (2026-10-07 卡死根因)。

        调用方须 asyncio.to_thread 包裹 (内部阻塞至 420s)。等待前必须给用户可见
        提示, 否则 CLI 静默无输出像卡死 (用户原始抱怨)。"""
        base = self.base_url_effective()
        if bonsai_server_alive(base):  # 30s TTL 缓存快路径: 已就绪不打印不等待
            return True
        if not _auto_start_enabled():
            return False
        print("⏳ 本地模型加载中 (首次约 2-4 分钟), 就绪后自动继续...", flush=True)
        return _ensure_bonsai_server(base)

    def create_client(self, **client_kwargs):
        # openai SDK 构造 AsyncOpenAI 必须有 api_key; 本地 fork 不校验, 占位值
        # 让客户端构造通过 (同 local 的 "ollama" 占位模式)
        if not client_kwargs.get("api_key"):
            client_kwargs["api_key"] = "bonsai"
        # 拉起等待已移至 ensure_ready (真正路由到本档案时才阻塞, 初始化路径零阻塞)
        import openai
        return openai.AsyncOpenAI(**client_kwargs)

    def build_extra_body(self, *, session_id: str | None = None, **context):
        """思考预算控制: XIAOLEI_THINKING_BUDGET(env, 基类已处理) 或
        BONSAI_THINKING_BUDGET → 请求级 thinking_budget_tokens。

        优先 XIAOLEI_THINKING_BUDGET；空串/非数字 → 不注入（走服务端默认）。
        实测 fork 支持该参数 (budget=512 → reasoning 正常截断, finish_reason=length)。
        """
        extra = super().build_extra_body(session_id=session_id, **context)
        if not extra:
            budget = os.environ.get("BONSAI_THINKING_BUDGET", "").strip()
            if budget.isdigit():
                extra["thinking_budget_tokens"] = int(budget)
        return extra


profile = BonsaiLlamaServerProfile(
    name="bonsai",
    display_name="Ternary-Bonsai(本地fork)",
    description="本地 llama-server fork (Ternary-Bonsai-2-27B, 三元 MoE, 8080, 无需 API key)",
    aliases=("local-bonsai", "ternary-bonsai", "bonsai-llm"),
    env_vars=(),
    base_url_env="BONSAI_BASE_URL",
    base_url=DEFAULT_BASE_URL,
    model_env="BONSAI_MODEL",
    default_model=DEFAULT_MODEL,
    # keyword 命中语义: 模型名含 "bonsai" (ternary-bonsai-27b / GGUF 路径片段都行)
    model_keyword="bonsai",
    # 重要: 不开 model_passthrough — 本档案专属短名路由, 不承接 "/" slug,
    # 防止抢走 OpenRouter slug (2026-10-01 local 回归根因的同型污染)
    model_passthrough=False,
    force_non_stream=True,  # 思考型模型非流式更稳 (同 local)
    client_attr="bonsai_client",
    model_attr="bonsai_model",
    use_flag_attr="_use_bonsai_backend",
    fallback_default=False,  # 仅关键字可达, 不做默认兜底
    reasoning_fallback=True,  # 实测: 答案可能全在 reasoning_content
    supports_health_check=True,
    supports_vision=True,  # mmproj 已挂载, /v1/models capabilities 含 multimodal
    default_max_tokens=4096,
)

# 仅当 fork 端点可达且有模型时注册 — 端点没起 (CI/测试/多数环境) 时本档案
# 完全不进 provider 注册表, 零全局路由污染 (同 local 已验证的模式)。
# opt-in 例外: BONSAI_AUTO_START=1 时即使 fork 没起也乐观注册 (否则 route() 永远
# 选不到它, auto-start 无从谈起); 真正的 spawn/等待推迟到 ensure_ready, 列表/路由
# 不被 27B 加载阻塞; available() 的乐观分支 + 选中 gate 保证非 bonsai 会话不受影响。
_BONSAI_DISABLED = os.environ.get("BONSAI_SERVER_DISABLED", "") == "1"
_BONSAI_FORCE = os.environ.get("BONSAI_SERVER_ENABLED", "") == "1"
if not _BONSAI_DISABLED and (_BONSAI_FORCE or _auto_start_enabled() or bonsai_server_alive()):
    register_provider(profile)
