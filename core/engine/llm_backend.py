"""GLM API 集成 + 多LLM路由 — 统一 LLM 后端

特性:
- GLMBackend: zhipuai.ZhipuAI 封装，支持流式/非流式
- Auto-retry: 最多 3 次，指数退避
- Token 统计
- 速率限制（滑动窗口）
- LLMRouter: GLMBackend 门面（chat / 流式 / structured 统一入口，档案驱动路由）
- 全局单例 get_llm_router()
"""

from pathlib import Path
import asyncio
import hashlib
import os
import json
import time
import logging
import random
import threading
from dataclasses import dataclass, field
from contextlib import asynccontextmanager
from typing import List, Dict, Optional, AsyncIterator, Any

from core.errors import is_rate_limit, is_unrecoverable_error, classify_llm_error

from .dotenv_loader import load_credential_env

try:
    from .config_manager import get_config
    HAS_CONFIG_MANAGER = True
except ImportError:
    HAS_CONFIG_MANAGER = False

# 档案驱动: 提供商的全部知识 (env/base_url/默认模型/路由关键字/legacy 属性名)
# 集中在 provider_profiles.ProviderProfile。加提供商 = 加一个 register_provider()。
from . import provider_profiles as pp
from .provider_profiles import OMIT_TEMPERATURE  # 支持 temperature 省略哨兵
# 心跳 + FIFO 队列 (2026-10-20): 判定"限流排队仍在走"还是"已死", 见模块 docstring
from . import provider_health as _ph

load_credential_env(project_env=Path(__file__).resolve().parents[2] / ".env")
logger = logging.getLogger(__name__)


def get_llm_config():
    if HAS_CONFIG_MANAGER:
        try:
            return get_config().llm
        except Exception:
            pass
    # P0-2: 直读 config/app_config.json 的 llm 段 (config_manager 不存在时治本,
    # 让 rate_limit_rpm=20 真正生效而非走 300 兜底 — 48s 45 枪 429 惊群根因)。
    _cfg = _load_app_config_llm()
    if _cfg:
        return _cfg
    class FallbackLLMConfig:
        default_model = "agnes-3.0-flash"
        max_retries = 3
        backoff_base = 2.0
        rate_limit_rpm = 300
        timeout = 120  # LLM 调用超时（秒）— 与 config/app_config.json 保持一致
        supported_models = [
            "agnes-3.0-flash", "agnes-2.5-flash", "agnes-2.0-flash",
            "deepseek/deepseek-v4-flash", "anthropic/claude-sonnet-5",
            "openai/gpt-5.5", "google/gemini-2.5-flash",
            "glm-4-flash", "deepseek-v4-flash",
        ]
    return FallbackLLMConfig()


def _load_app_config_llm():
    """P0-2: 读 config/app_config.json 的 llm 段, 构造兼容 FallbackLLMConfig 的对象。

    config_manager 不存在 (HAS_CONFIG_MANAGER=False) 时的治本路径 — 让
    rate_limit_rpm 真按免费档 20 而非 300 兜底。缺文件/缺段 → 返回 None 走纯兜底。

    2026-12-20: 读口统一走 core.project_config（全局 + 项目 .xiaolei/config.json
    覆盖），不再在本函数里 hardcode 配置路径。
    """
    try:
        from core.project_config import load_app_config_llm as _load_llm
        _llm = _load_llm()
        if not _llm:
            return None
        class _AppConfigLLM:
            default_model = _llm.get("default_model", "agnes-3.0-flash")
            max_retries = int(_llm.get("max_retries", 3))
            backoff_base = float(_llm.get("backoff_base", 2.0))
            rate_limit_rpm = int(_llm.get("rate_limit_rpm", 300))
            timeout = int(_llm.get("timeout", 120))
            supported_models = _llm.get(
                "supported_models",
                ["agnes-3.0-flash", "agnes-2.5-flash", "agnes-2.0-flash"])
        return _AppConfigLLM()
    except Exception:
        return None

llm_config = get_llm_config()
SUPPORTED_MODELS = llm_config.supported_models
def _resolve_default_model() -> str:
    """模型解析单一来源 (hermes 对齐: 用户态选择 > env > 内置 fallback)。

    1. ~/.xiaolei/model_selection.json — 用户通过 model_picker 的明确选择 (权威)
    2. MODEL 环境变量 (OS env 或仓库 .env 注入)
    3. 内置 fallback (FallbackLLMConfig.default_model)
    """
    from .model_store import load_selection
    _sel, _prov = load_selection()
    if _sel:
        return _sel
    return os.getenv("MODEL") or llm_config.default_model


DEFAULT_MODEL = _resolve_default_model()
MAX_RETRIES = llm_config.max_retries
BACKOFF_BASE = llm_config.backoff_base
RATE_LIMIT_RPM = llm_config.rate_limit_rpm


# ── 2026-10-22: per-provider 限速基准 + AIMD 参数 ──
# 实测背景 (e2e7, 2 并发, 900s 窗口): 逻辑请求 ~10 次/分钟, 只成功 6~9 次,
# 单窗口 429 319 次 / 退避 170 次。全局 rate_limit_rpm=20 对 Agnes 高了 ~3 倍,
# 而 1 并发时同一模型 2~5s/次、429 个位数 —— 说明真实上限既不是 20 也不是固定 7,
# 随并发/提示体积漂移。固定值必然两头误伤, 故用 AIMD 在线逼近。
_RPM_FLOOR = 5.0            # 收缩下限 — 低于 5 时多调用方连令牌都拿不到,
                            # 反而把"慢"升级成"假回复"(mini2 实测: 111 次假的"请求过于频繁")
_RPM_DECREASE = 0.6         # 一次 429 → 有效速率 × 0.6 (乘性减)
_RPM_INCREASE = 1.5         # 恢复 → 每次 × 1.5 (乘性增, 与减对称)
_RPM_RECOVER_EVERY = 5      # 连续成功 5 次才回升一档 (2 → 20 约 30 次成功)


def _load_provider_rpm() -> Dict[str, int]:
    """per-provider 限速基准 (可选覆盖): env `XIAOLEI_PROVIDER_RPM` > 配置文件。

    优先级: `XIAOLEI_PROVIDER_RPM="agnes=8,deepseek=60"` >
    `config/app_config.json` 的 `llm.providers.<name>.rate_limit_rpm`。
    缺省空 dict → 所有 provider 走全局 RATE_LIMIT_RPM (旧行为)。
    只认正整数; 非法值/读文件失败一律忽略 (永不阻断启动)。
    """
    out: Dict[str, int] = {}
    try:
        _raw = os.getenv("XIAOLEI_PROVIDER_RPM", "")
        for _pair in _raw.split(","):
            if "=" not in _pair:
                continue
            _k, _v = _pair.split("=", 1)
            _k, _v = _k.strip(), _v.strip()
            if _k and _v.isdigit() and int(_v) > 0:
                out[_k] = int(_v)
    except Exception:
        pass
    try:
        from core.project_config import load_app_config_llm as _load_llm
        for _name, _pcfg in (_load_llm().get("providers") or {}).items():
            if not isinstance(_pcfg, dict):
                continue
            _v = _pcfg.get("rate_limit_rpm")
            if isinstance(_v, int) and _v > 0 and _name not in out:
                out[str(_name)] = _v
    except Exception:
        pass
    return out


PROVIDER_RPM = _load_provider_rpm()


def default_call_timeout() -> float:
    """LLM 调用有效超时 (秒) — 后端层与 ReAct 层共享的单一来源 (T1)。

    基值 = llm.timeout (默认 120s); 思考模型 (profile.reasoning_fallback)
    × thinking_timeout_factor (默认 1.5) — 思考型生成耗时长, 一刀切短超时
    会把慢但正常的生成误杀 (2026-09-20 事故: 120/180 两层不一致 +
    非流式无心跳, 单轮最长 95.8s 逼近超时墙)。
    调用方禁止自行硬编码超时值。
    """
    base = float(getattr(llm_config, 'timeout', 120))
    try:
        _model = str(getattr(llm_config, 'default_model', ""))
        # 优先按关键词匹配已注册档案 (不依赖 API key 可用性 — 无 key 环境下
        # pp.route() 只看 available_profiles(), 会把思考系数静默丢弃)
        _profile = None
        _ml = _model.lower()
        for _p in pp.list_profiles():
            _kw = str(getattr(_p, 'model_keyword', '') or '').lower()
            if _kw and _kw in _ml:
                _profile = _p
                break
        if _profile is None:
            # keyword 没命中 → 按注册顺序取第一个 fallback_default=True 的档案
            # (走 list_profiles() 而非 pp.route(), 不依赖 API key 可达性 —
            #  对齐 pp.route 规则 2, 但跳过 available_profiles() 过滤)
            for _p in pp.list_profiles():
                if getattr(_p, 'fallback_default', False):
                    _profile = _p
                    break
            if _profile is None:
                _profile = pp.route(_model)
        if _profile is not None and getattr(_profile, 'reasoning_fallback', False):
            base *= float(getattr(llm_config, 'thinking_timeout_factor', 1.5))
    except Exception:
        pass
    return base


# P2-5: 已知模型参数上限表 (max_tokens 上限, 按模型名关键词匹配)。
# 只写实测过的上限; 未知模型一律透传 — 不猜。实测出上限就往里加一行。
_MODEL_MAX_TOKEN_CAPS: dict = {}

# P2-5: probe_capabilities 结果缓存 (model 名 → caps dict)。探测昂贵 (需遍历档案),
# 同一模型在会话内只探测一次。
_PROBE_CAP_CACHE: dict = {}


def adjust_params_for_model(model_name, temperature=0.7, max_tokens=32768):
    """P2-5: 按模型能力自动降级 LLM 调用参数 (temperature / max_tokens)。

    react_core 主循环/子代理共 3 处调用点 (L4342/L4436/L5759) 的单一来源。
    保守语义: 未知模型 / 上限表未命中 → 原样透传; 命中上限 → max_tokens 降
    到上限 (provider 对超大 max_tokens 会拒收或静默截断)。

    2026-11-14 事故根因: commit f7a71410 (feat tool_shelf) 在 react_core 加了
    调用点但本函数从未落地 llm_backend → 主循环每次 LLM 调用在 import 处
    抛 ImportError, 被 except 吞成 "LLM 调用失败" → 任务 1 轮 0 工具即
    interrupted (小雷考题 01 探针秒退, LLM 层零调用)。守卫
    tests/regress/test_regress_react_core_llm_backend_imports_resolve.py
    锁住「react_core 里每个 llm_backend import 名必须真实存在」。
    """
    name = (model_name or "").lower()

    # 查找匹配的 provider 档案 (route 已在 monkeypatch 测试中可替换)
    profile = None
    try:
        profile = pp.route(name)
    except Exception:
        pass

    # 确定 max_tokens 上限: 先 _MODEL_MAX_TOKEN_CAPS, 再 profile.default_max_tokens
    cap = None
    for kw, c in _MODEL_MAX_TOKEN_CAPS.items():
        if kw in name:
            cap = c
            break
    if profile is not None:
        profile_cap = getattr(profile, "default_max_tokens", None)
        if profile_cap is not None:
            if cap is None or profile_cap < cap:
                cap = profile_cap

    if cap is not None and max_tokens > cap:
        max_tokens = cap

    # temperature_omitted: profile 管理 temperature, 不发送
    if profile is not None and getattr(profile, "fixed_temperature", None) is OMIT_TEMPERATURE:
        temperature = None

    return temperature, int(max_tokens)


def probe_capabilities(model_name) -> dict:
    """P2-5: 模型能力表 — react_core 注入 <model_capabilities> 的单一来源
    (调用点 L3963 在 try 块内: 返回 {} / 抛错都安全, 调用方自然跳过注入)。

    结果按 model 名缓存 (_PROBE_CAP_CACHE)，同一模型在会话内只探测一次。

    保守语义: 只报"确定有"的能力 — max_tokens 上限取 _MODEL_MAX_TOKEN_CAPS
    (与 adjust_params_for_model 同源), reasoning/passthrough/vision/temperature_omitted
    取 provider 档案 (与 default_call_timeout 的 thinking 系数同源, 不另维护一张表)。
    vision / passthrough / temperature_omitted 无实测数据 → 一律不报 (宁缺勿猜)。

    2026-11-14 事故: f7a71410 调用点落地但本函数从未落地 llm_backend →
    ImportError 被调用点 try 吞掉, 能力注入静默失效 (非致命, 但系统提示
    少了 <model_capabilities> 段)。
    """
    name = (model_name or "").lower()
    if name in _PROBE_CAP_CACHE:
        return _PROBE_CAP_CACHE[name]

    # 保守语义 (宁缺勿猜): 未知模型 / 无 provider 档案命中 → 只报"确定有"的
    # 4 个字段 (provider=default, reasoning/available=False, max_tokens=None),
    # **不**带 vision/passthrough/temperature_omitted 键 —— 这些是能力猜测, 无档案
    # 时纯靠猜, 漏掉它们避免调用方误判模型有某能力 (对齐
    # test_regress_react_core_llm_backend_imports_resolve "never fabricates")。
    # 已知模型才走完整能力表 (带全部键)。
    try:
        p = pp.route(name)
    except Exception:
        p = None
    if not p:
        caps = {
            "provider": "default",
            "reasoning": False,
            "available": False,
            "max_tokens": None,
        }
        _PROBE_CAP_CACHE[name] = caps
        return caps

    caps: dict = {
        "provider": p.name,
        "available": bool(p.available()),
        "max_tokens": None,
        "reasoning": False,
        "passthrough": False,
        "vision": False,
        "temperature_omitted": False,
    }
    # max_tokens 上限 (与 adjust_params_for_model 同源)
    for kw, c in _MODEL_MAX_TOKEN_CAPS.items():
        if kw in name:
            caps["max_tokens"] = c
            break
    if getattr(p, "reasoning_fallback", False):
        caps["reasoning"] = True
    if getattr(p, "model_passthrough", False):
        caps["passthrough"] = True
    if getattr(p, "supports_vision", False):
        caps["vision"] = True
    if getattr(p, "fixed_temperature", None) is OMIT_TEMPERATURE:
        caps["temperature_omitted"] = True
    if getattr(p, "default_max_tokens", None) is not None:
        caps["max_tokens"] = p.default_max_tokens
    _PROBE_CAP_CACHE[name] = caps
    return caps


def should_use_thinking(model_name: str) -> bool:
    """P2-5: 该模型是否应使用 thinking 推理标签。

    基于 probe_capabilities 的 reasoning 字段。未知模型 / 无档案匹配 → False。
    """
    return bool(probe_capabilities(model_name).get("reasoning", False))


def _llm_latency_log_path() -> Path:
    """T7: LLM 延迟日志 (JSONL). 路径可 env 覆盖 (测试 hermetic)。"""
    return Path(os.environ.get("XIAOLEI_LLM_LATENCY_LOG") or
                str(Path(__file__).resolve().parents[1] / "data" / "llm_latency.jsonl"))


def _provider_name_of(model: Optional[str]) -> str:
    """模型名 → provider 档案名 (心跳/队列的分桶键)。

    解析失败一律落 "default": 心跳只用来判断"这个桶最近有没有成功",
    分桶不准的代价是少一个信号, 不能因此抛错打断真实请求。
    """
    try:
        _m = model
        if not _m:
            try:
                from .model_store import load_selection
                _sel_m, _sel_p = load_selection()
                if _sel_p:
                    return _sel_p
                _m = _sel_m
            except Exception:
                _m = None
        _p = pp.route(_m or "")
        return getattr(_p, "name", None) or "default"
    except Exception:
        return "default"


def log_llm_call(outcome: str, model: str, latency_s: float,
                 prompt_chars: int = 0, extra: str = "") -> None:
    """T7: 记录一次 LLM 调用 (outcome: ok/timeout/exception/mock)。best-effort, 永不抛出。"""
    # 心跳 (2026-10-20): 主代理/子代理/记忆/总结/流式 —— 所有出口都经过这里,
    # 所以"这个 provider 最近一次真成功是什么时候"天然全局共享。
    # 判定口径: 3 分钟窗口内只要有任何一次成功, 就说明限流只是排队 (继续等);
    # 窗口内零成功 → 排队不动 (交故障转移)。见 provider_health 模块头。
    try:
        _hb_key = _provider_name_of(model)
        if outcome == "ok":
            # 修⑤ (2026-11-04): 成功时传延迟, 供慢熔断 p95 窗口判定
            _ph.HEARTBEAT.note_success(_hb_key, latency_s=latency_s)
        else:
            _ph.HEARTBEAT.note_failure(_hb_key)
    except Exception:
        pass
    try:
        import json as _json
        _line = _json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "outcome": outcome, "model": model,
            "latency_s": round(latency_s, 1), "prompt_chars": prompt_chars,
            **({"extra": extra} if extra else {}),
        }, ensure_ascii=False)
        _p = _llm_latency_log_path()
        _p.parent.mkdir(parents=True, exist_ok=True)
        with open(_p, "a", encoding="utf-8") as _f:
            _f.write(_line + "\n")
    except Exception:
        pass


def summarize_latency(limit: int = 200) -> dict:
    """T7: 最近 limit 条的 p50/p95 (秒) + 超时率 — 验收判据 (7 天 p95 ≤ 45s, 超时率 < 5%)。"""
    import json as _json
    _p = _llm_latency_log_path()
    if not _p.exists():
        return {"count": 0, "p50_s": None, "p95_s": None, "timeout_rate": None}
    lines = _p.read_text(encoding="utf-8").splitlines()[-limit:]
    lat, to, n = [], 0, 0
    for _l in lines:
        try:
            _d = _json.loads(_l)
            lat.append(float(_d["latency_s"]))
            n += 1
            if _d.get("outcome") in ("timeout", "stall"):
                to += 1
        except (ValueError, KeyError, TypeError):
            continue
    lat.sort()
    return {
        "count": n,
        "p50_s": lat[len(lat) // 2] if lat else None,
        "p95_s": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None,
        "timeout_rate": (to / n) if n else None,
    }


def _unavailable_log_line(
    was_429: bool,
    consecutive_failures: int,
    rate_429_streak: int,
    backend: str,
    available: list,
    unavail: list,
    debt: list,
    stalled: list,
) -> str:
    """「LLM 本轮没出结果」日志文案的单一来源（可测，别在热路径里内联拼）。

    2026-11-02 现场：429 退避与故障转移用尽时打
    「LLM API 不可用，连续失败=0 backend=Agnes (可用后端: Agnes; ...)」——
    三处自相矛盾（Agnes 明明在可用列表里；429 不走系统失败计数，所以
    连续失败=0；"不可用"误导排查方向去查凭据/欠费）。

    分流（对齐 2026-10-20 心跳文案"限流排队不动"的准话原则）：
    - was_429：如实说「被限流」，报 429 连击数，不报系统失败数；
    - 非 429：保持旧文案「LLM API 不可用，连续失败=N」（旧守卫依赖它）。
    """
    _avail_s = ", ".join(available) or "无"
    _debt_s = f"; 欠费/配额不可用: {', '.join(debt)}" if debt else ""
    _stalled_s = f"; 限流排队不动: {', '.join(stalled)}" if stalled else ""
    if was_429:
        return (
            f"LLM 本轮被限流放弃: {backend} 的 429 退避与故障转移已用尽"
            f"（429 连击={rate_429_streak}）"
            f" → 返回占位兜底 (可用后端: {_avail_s}; 缺凭据未启用: "
            f"{', '.join(unavail) or '无'}{_debt_s}{_stalled_s})"
        )
    return (
        f"LLM API 不可用，连续失败={consecutive_failures} backend={backend} "
        f"(可用后端: {_avail_s}; 缺凭据未启用: {', '.join(unavail) or '无'}"
        f"{_debt_s}{_stalled_s})"
    )


def rate_limit_backoff_seconds(consecutive_failures: int, cap: float = 30.0) -> float:
    """T2: 429 退避 = BACKOFF_BASE^n + jitter(0~1s), 封顶 cap (可测纯函数)。

    事故 2026-09-20 15:35: 无退避的重试风暴瞬间打满 20 RPM → 连环 429 →
    连续失败计数虚高 → 过早掉进 mock 兜底。
    """
    _base_n = BACKOFF_BASE ** max(0, consecutive_failures)
    return min(cap, _base_n + random.uniform(0.0, 1.0))


# ── 429 抖动去相关 (对标 hermes-agent retry_utils.jittered_backoff, 2026-10-03) ──
# 多子代理并发打同一限流 provider 时, 每调用独立 random 会让抖动不相关 →
# 惊群 (thundering herd)。锁保护的进程级单调计数器做随机种子: 即使时钟粗,
# 各调用也拿到不同的去相关延迟 (Hermes 同款, 其注释: "coarse clocks still
# decorrelate")。
_429_jitter_counter = 0
_429_jitter_lock = threading.Lock()


def _429_jittered_seconds(attempt: int, base_delay: float, max_delay: float,
                          jitter_ratio: float = 0.5) -> float:
    """min(base * 2^(attempt-1), cap) + uniform[0, ratio*delay] 抖动 (对标 Hermes)。"""
    global _429_jitter_counter
    with _429_jitter_lock:
        _429_jitter_counter += 1
        tick = _429_jitter_counter
    exponent = max(0, attempt - 1)
    if exponent >= 63 or base_delay <= 0:
        delay = max_delay
    else:
        delay = min(base_delay * (2 ** exponent), max_delay)
    seed = (time.time_ns() ^ (tick * 0x9E3779B9)) & 0xFFFFFFFF
    return delay + random.Random(seed).uniform(0.0, jitter_ratio * delay)


def _retry_after_seconds(e: Exception, cap: float) -> float:
    """从 OpenAI SDK 异常中提取 Retry-After 响应头 (秒)。无/解析失败 → -1。

    429 限流的限流窗口通常是分钟级 (免费档)，服务端 Retry-After 是唯一
    权威退避信号 — 优先于本地指数公式 (2026-10-03 事故: 秒级退避打满 RPM)。

    数字形式 + HTTP-date 形式 (RFC 7231) 都支持 (对标 hermes parse_retry_after_seconds)。
    """
    resp = getattr(e, "response", None) or getattr(e, "http_response", None)
    headers = getattr(resp, "headers", None)
    if headers is None:
        headers = getattr(e, "headers", None)
    if not headers:
        return -1.0
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if not raw:
            return -1.0
        text = str(raw).strip()
        if not text:
            return -1.0
        # 数字形式 (秒)
        try:
            return max(1.0, min(float(text), cap))
        except ValueError:
            pass
        # HTTP-date 形式 (RFC 7231): 到该时刻的剩余秒数
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone
        when = parsedate_to_datetime(text)
        if when is None:
            return -1.0
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        secs = (when - datetime.now(timezone.utc)).total_seconds()
        return max(1.0, min(max(0.0, secs), cap))
    except Exception:
        return -1.0


def _429_backoff_seconds(e: Exception, failures: int) -> float:
    """429 退避 (2026-10-03): 优先 Retry-After (cap 60s); 无则本地指数退避。

    - cap 120s → **60s** (2026-10-05: 按需求默认等待窗口收敛到 1 分钟)。
      env 可调。
      env XIAOLEI_429_BACKOFF_CAP 可调。
    - 无 Retry-After 时本地退避用**去相关抖动** (锁保护全局计数器做种子,
      防多子代理并发惊群), 指数 base 2s / cap = 该 cap。
    """
    _cap = float(os.environ.get("XIAOLEI_429_BACKOFF_CAP", "60"))
    _ra = _retry_after_seconds(e, _cap)
    if _ra >= 0:
        return _ra
    return _429_jittered_seconds(failures + 1, base_delay=2.0,
                                 max_delay=_cap)


async def _429_sleep(seconds: float) -> None:
    """429 退避等待 — 独立可测 (monkeypatch 掉即免真 sleep)。"""
    await asyncio.sleep(seconds)


def _llm_429_failover_threshold() -> int:
    """429 连击 ≥ 此值才触发跨提供商故障转移 (默认 1, env 可调; 99 ≈ 关闭)。

    2026-10-03: 默认 2 → 1。短请求链里 Agnes 一次 429 退避后请求链就结束,
    连击攒不到 2 → 不触发故障转移 → 直接掉 mock, DeepSeek 明明可用却没用上。
    首次 429 即切备用 (备用已死集合 + Retry-After 已保证不会无脑风暴,
    不会重复打已死 provider)。
    """
    try:
        return int(os.environ.get("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "1"))
    except (TypeError, ValueError):
        return 1


def _llm_429_retry_max() -> int:
    """429 退避后**真的重试**几次 (默认 2, env `XIAOLEI_429_RETRY_MAX` 可调, 0=关)。

    2026-10-20 修: 旧实现 429 分支只 `await _429_sleep(_bk)` 然后直接掉到函数
    尾部的 mock —— 日志写着"退避 4.6s 后重试", 实际**睡完就放弃**。用户看到的
    "执行到一半就失败"就是这个: Agnes 一次 429 → 退避 → 立刻 `[LLM_MOCK]`
    → 上层 `_await_llm_recovery` 再整轮重来 (还要再撞一次 429)。
    现在退避结束后在同一请求链里重试, 次数有上限, 免得把上层超时吃光。
    """
    try:
        return max(0, int(os.environ.get("XIAOLEI_429_RETRY_MAX", "2")))
    except (TypeError, ValueError):
        return 2


def _llm_429_retry_max_backoff() -> float:
    """链内重试允许的最长单次退避 (默认 20s, env `XIAOLEI_429_RETRY_MAX_BACKOFF`)。

    429 连击越退越久 (4.6 → 9.2 → 18 → 43 → 73s…)。退避已经 40 秒以上还"链内重试",
    等于让用户干等一整分钟, 而且大概率还是 429 —— 这时交给上层 `_await_llm_recovery`
    重试/故障转移更划算, 也更快把话说明白。所以超预算就不重试 (也不白睡)。
    """
    try:
        return float(os.environ.get("XIAOLEI_429_RETRY_MAX_BACKOFF", "20"))
    except (TypeError, ValueError):
        return 20.0


def _llm_429_forbid_mock() -> bool:
    """XIAOLEI_LLM_FORBID_MOCK=1 → 全链耗尽时抛真实错误而非掉 mock 假回复。

    对标 hermes 故障转移全链耗尽=真实报错 (无 mock 兜底); 默认保留 mock
    (交互体验优先), 设此开关走 Hermes 行为。
    """
    return os.environ.get("XIAOLEI_LLM_FORBID_MOCK", "").strip() in ("1", "true", "True")


# 备用 provider 本窗口"已死"集合 (对标 hermes _unavailable_fallback_keys, 2026-10-03)
# 语义: provider 级 — 某备用档案在 429 故障转移中失败 (自身 429/异常), 记入本集合,
# 窗口内 (默认 60s, 2026-10-05 按需求收敛到 1 分钟) 不再反复重试它; 主档案成功调用或
# 窗口过期后重置。Hermes 用 5s cooldown 针对"整链重来", 本仓库是 provider 级
# 跳过, 原默认 5min, 现按交互体验改为 1min (env XIAOLEI_429_DEAD_WINDOW 可调)。
_DEAD_FALLBACK_TTL = 60.0
_dead_fallback_names: Dict[str, float] = {}  # provider name → 记入时刻 (time.time())


def _dead_fallback_record(name: str) -> None:
    """备用 provider 故障转移失败 → 记入本窗口已死集合。"""
    global _DEAD_FALLBACK_TTL
    _dead_fallback_names[name] = time.time()
    # 防无限增长: 超 16 个整表淘汰
    if len(_dead_fallback_names) > 16:
        _oldest = sorted(_dead_fallback_names.items(), key=lambda kv: kv[1])[:len(_dead_fallback_names) - 16]
        for _k, _ in _oldest:
            _dead_fallback_names.pop(_k, None)


def _dead_fallback_stale(name: str) -> bool:
    """name 在本窗口已死 (未过期) → True; 窗口过期自动清除。"""
    global _DEAD_FALLBACK_TTL
    _ts = _dead_fallback_names.get(name)
    if _ts is None:
        return False
    if time.time() - _ts >= _DEAD_FALLBACK_TTL:
        _dead_fallback_names.pop(name, None)
        return False
    return True


def _dead_fallback_reset() -> None:
    """主 provider 成功调用 → 清空已死集合 (新窗口)。"""
    _dead_fallback_names.clear()


def _dead_fallback_reset_all() -> None:
    """显式全清 (测试用 / 窗口外重建; 正常路径走 TTL 自动过期)。"""
    _dead_fallback_names.clear()


# ── 欠费/配额类硬错 (402 insufficient balance) 的**长窗口**黑名单 ────────────
# 与 `_dead_fallback_names` 的区别: 那个是"本窗口内失败过" (TTL 60s, 且主档案一
# 成功就清零 —— 因为 429 限流会自己恢复); **欠费不会因为别人成功就恢复**。
# 实测 (2026-10-20): 主档案 Agnes 每成功一次, `_dead_fallback_reset()` 就顺手把
# DeepSeek 的"已死"标记擦掉 → 下一次 429 又去撞 402 → 一场任务里 402 重复 3~6 次,
# 日志刷满 "Insufficient Balance", 用户以为程序坏了。
# 这里单独记, 默认 1 小时 (env `XIAOLEI_BILLING_DEAD_WINDOW` 可调),
# **不被主档案成功清零**; 只按 TTL 过期或显式 reset。
_BILLING_DEAD_TTL = 3600.0
_billing_dead_names: Dict[str, float] = {}
# 进程内是否已从磁盘加载过 (懒加载: 首次判定/记录时才读, 不在 import 期碰盘)
_billing_dead_loaded = False


def _billing_dead_persist_enabled() -> bool:
    """欠费黑名单是否落盘跨进程共享 (默认开, `XIAOLEI_BILLING_DEAD_PERSIST=0` 关)。"""
    return os.environ.get("XIAOLEI_BILLING_DEAD_PERSIST", "1").strip() not in ("0", "false", "False", "")


def _billing_dead_state_path():
    """欠费黑名单落盘位置 (`STATE_DIR/provider_billing_dead.json`)。

    走 `state_dir()` → `XIAOLEI_STATE_DIR` 可覆盖 (测试 hermetic)。
    """
    try:
        from core.paths import state_dir
        return state_dir() / "provider_billing_dead.json"
    except Exception:
        return None


def _billing_dead_load() -> None:
    """懒加载磁盘状态 (每进程一次; 带 TTL 过滤 —— 过期记录不许复活)。

    任何读盘/解析异常都当空表处理: **欠费判定失败绝不能打断 LLM 调用链**。
    """
    global _billing_dead_loaded
    if _billing_dead_loaded:
        return
    _billing_dead_loaded = True
    if not _billing_dead_persist_enabled():
        return
    p = _billing_dead_state_path()
    if p is None:
        return
    try:
        if not p.exists():
            return
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        now = time.time()
        ttl = _billing_dead_ttl()
        for _name, _ts in raw.items():
            try:
                _tsf = float(_ts)
            except (TypeError, ValueError):
                continue
            if now - _tsf >= ttl:
                continue  # 过期 → 丢掉, 不复活
            _billing_dead_names.setdefault(str(_name), _tsf)
    except Exception:
        pass


def _billing_dead_save() -> None:
    """落盘 (原子写, best-effort — 失败只警告不抛)。

    只在状态**变化**时调用 (record / 过期清理 / reset), 不是热路径。
    """
    if not _billing_dead_persist_enabled():
        return
    p = _billing_dead_state_path()
    if p is None:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_billing_dead_names, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        logger.debug("欠费黑名单落盘失败", exc_info=True)


def _billing_dead_record(name: str) -> None:
    """provider 报欠费/配额硬错 → 记入长窗口黑名单 (并落盘供后续进程读取)。"""
    if not name:
        return
    _billing_dead_load()
    _billing_dead_names[name] = time.time()
    if len(_billing_dead_names) > 16:
        _oldest = sorted(_billing_dead_names.items(), key=lambda kv: kv[1])[:len(_billing_dead_names) - 16]
        for _k, _ in _oldest:
            _billing_dead_names.pop(_k, None)
    _billing_dead_save()


def _billing_dead_stale(name: str) -> bool:
    """name 欠费窗口内 → True (过期自动清除)。跨进程: 首次调用懒加载磁盘状态。"""
    _billing_dead_load()
    _ts = _billing_dead_names.get(name)
    if _ts is None:
        return False
    if time.time() - _ts >= _billing_dead_ttl():
        _billing_dead_names.pop(name, None)
        _billing_dead_save()
        return False
    return True


def _billing_dead_reset_all() -> None:
    """显式全清 (内存 + 磁盘; 测试用 / 充值后手动解禁)。"""
    global _billing_dead_loaded
    _billing_dead_names.clear()
    _billing_dead_loaded = True  # 不要马上又把刚删的文件读回来
    p = _billing_dead_state_path()
    if p is not None:
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass


def _billing_dead_ttl() -> float:
    """欠费黑名单窗口时长 (秒, 默认 3600, env XIAOLEI_BILLING_DEAD_WINDOW 可调)。

    欠费不会因为"别的 provider 成功"而恢复, 所以这个窗口远长于 429 的
    `_DEAD_FALLBACK_TTL`(60s), 且**不**被 `_dead_fallback_reset()` 清掉。
    """
    global _BILLING_DEAD_TTL
    try:
        _BILLING_DEAD_TTL = float(os.environ.get("XIAOLEI_BILLING_DEAD_WINDOW", "3600"))
    except (TypeError, ValueError):
        _BILLING_DEAD_TTL = 3600.0
    return _BILLING_DEAD_TTL


def _provider_availability_lists(profiles):
    """把 provider 档案分成 (可用, 欠费/配额不可用, 缺凭据未启用) 三组 display 名。

    "可用后端" 文案与 429/unrecoverable 故障转移共用这一个判断: 402 欠费在窗口内
    不会恢复, 算进"可用"会让用户以为还有备用, 实际每次故障转移都撞一次 402
    (2026-10-20 实测一场任务 402 刷 6 次)。
    """
    avail, debt, unavail = [], [], []
    for p in profiles:
        if not p.available():
            unavail.append(p.display())
        elif _billing_dead_stale(p.name):
            debt.append(p.display())
        else:
            avail.append(p.display())
    return avail, debt, unavail


def _llm_429_failover_dead_window() -> float:
    """备用 provider 已死窗口时长 (秒, 默认 60, env XIAOLEI_429_DEAD_WINDOW 可调)。"""
    global _DEAD_FALLBACK_TTL
    try:
        _DEAD_FALLBACK_TTL = float(os.environ.get("XIAOLEI_429_DEAD_WINDOW", "60"))
    except (TypeError, ValueError):
        _DEAD_FALLBACK_TTL = 60.0
    return _DEAD_FALLBACK_TTL


# ============================================================
# Token 使用统计
# ============================================================

@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    model: str = ""
    timestamp: float = 0.0


@dataclass
class LLMResponse:
    """结构化 LLM 响应，含文本内容和原生 tool_calls

    修复 #295: 新增 is_mock 标记——API 全挂时 _chat_impl 返回
    "[LLM_MOCK] ..." 假字符串（历史行为，6 处调用方靠 substring 检测）。
    现在携带结构化标记，新代码可以直接判断 resp.is_mock，
    不再需要字符串扫描。
    """
    content: str = ""
    tool_calls: List[Dict] = field(default_factory=list)
    truncated: bool = False   # finish_reason=length，输出被截断
    reasoning_content: str = ""  # DeepSeek thinking 模式
    is_mock: bool = False     # 修复 #295: True = LLM 全挂的占位响应
    usage: Optional[TokenUsage] = None  # P3-遗留1: input_tokens 精确回填

    def has_tools(self) -> bool:
        return bool(self.tool_calls)


class _StreamReply(str):
    """str 子类，携带 truncated / is_mock 标记（chat_stream_compat 专用）"""
    truncated: bool = False
    # 2026-10-19 修复 (预存缺陷): chat_stream_compat 返回 str 时把 LLMResponse.is_mock
    # 丢了 → 上层无法区分"真实回复"与"全后端挂掉的占位文本", 占位文本会被当普通回答
    # 送进 JSON 修复 / 当成 final_answer。这里补上标记, 结构信息不再在 str 化时丢失。
    is_mock: bool = False


class TokenStats:
    def __init__(self, max_history: int = 500):
        self._history: List[TokenUsage] = []
        self._max_history = max_history
        self._lock = threading.Lock()

    def record(self, usage: TokenUsage):
        with self._lock:
            self._history.append(usage)
            if len(self._history) > self._max_history:
                self._history = self._history[-self._max_history:]

    def get_summary(self) -> Dict[str, Any]:
        with self._lock:
            if not self._history:
                return {"total_prompt_tokens": 0, "total_completion_tokens": 0,
                        "total_tokens": 0, "call_count": 0}
            total = sum(u.total_tokens for u in self._history)
            return {
                "total_prompt_tokens": sum(u.prompt_tokens for u in self._history),
                "total_completion_tokens": sum(u.completion_tokens for u in self._history),
                "total_tokens": total,
                "call_count": len(self._history),
                "avg_tokens": round(total / len(self._history), 2),
            }


# ============================================================
# 速率限制器
# ============================================================

class RateLimiter:
    """线程级速率限制器 (2026-10-05 P0 重构: asyncio.Lock → threading.Lock)。

    根因: 原实现用 `asyncio.Lock` 懒创建 (self._lock), 绑定到首个调用方的事件循环。
    小雷版 6 个 LLM 调用点中 4 个 (L3 摘要 / STM 总结 / conversation_summary /
    memory_distill) 走 `ThreadPoolExecutor + asyncio.run` 在 worker 线程建**新** loop,
    共用同一 GLMBackend 单例 → 跨 loop 复用同一个 asyncio.Lock 必炸
    ("跨 loop 复用必炸" 是原注释自认的, 懒创建只推迟未消除)。

    改法: `threading.Lock` + 共享 `_timestamps` 表, 天然跨 loop / 跨线程安全。
    调用方仍是 `await acquire(...)` (接口不变), 锁只做互斥保护, 不再绑任何 loop。

    2026-10-22 (429 实测: 357 次/26 分钟): 上限**按 provider 自适应**。
    旧实现全局一个 `_rpm`(20), 而 Agnes 实际只给 ~7 次成功/分钟 → 我们按 20 发,
    差值全变成 429 + 4~12s 退避(单窗口 170 次退避)。固定值两头都不对: 猜大了撞墙,
    猜小了把健康时段也限死。改 AIMD:
      - 收到 429 (note_429) → 该 provider 有效速率 ×0.6 (下限 `_RPM_FLOOR`);
      - 连续成功 10 次 (note_ok) → +max(1, 10% 基准速率), 回到基准就清状态。
    基准速率可由 `providers.<name>.rate_limit_rpm` 配 或 `XIAOLEI_PROVIDER_RPM="agnes=8"` 覆盖。
    """

    def __init__(self, rpm: int = RATE_LIMIT_RPM,
                 provider_rpm: Optional[Dict[str, int]] = None):
        self._rpm = rpm
        # 4b: 时间戳按 provider 分桶 (key=provider or "") — 远端配额按 provider 算,
        # A provider 打满自己的桶不再挤死健康的 B (旧单桶跨 provider 互挤)
        self._timestamps: Dict[str, List[float]] = {}
        self._lock = threading.Lock()  # 线程级, 跨 loop 安全
        # 2026-10-22: per-provider 基准 + AIMD 自适应有效速率
        self._provider_rpm: Dict[str, float] = {
            str(k): float(v) for k, v in (provider_rpm or {}).items()
        }
        self._eff_rpm: Dict[str, float] = {}   # provider → 当前有效速率 (缺省=基准)
        self._ok_streak: Dict[str, int] = {}   # provider → 连续成功计数

    def _get_lock(self) -> threading.Lock:
        return self._lock

    def base_rpm(self, provider: Optional[str] = None) -> float:
        """该 provider 的基准速率 (配置覆盖 > 全局)。"""
        return float(self._provider_rpm.get(provider or "", self._rpm))

    def effective_rpm(self, provider: Optional[str] = None) -> float:
        """当前有效速率 = min(基准, AIMD 收缩后的值)。线程安全。"""
        with self._lock:
            return self._effective_rpm_locked(provider)

    def _effective_rpm_locked(self, provider: Optional[str] = None) -> float:
        _base = self._provider_rpm.get(provider or "", float(self._rpm))
        return min(_base, self._eff_rpm.get(provider or "", _base))

    def note_429(self, provider: Optional[str] = None) -> None:
        """收到 429 → 该 provider 有效速率乘性收缩 (AIMD 乘性减)。"""
        with self._lock:
            _key = provider or ""
            _base = self._provider_rpm.get(_key, float(self._rpm))
            _cur = min(_base, self._eff_rpm.get(_key, _base))
            _floor = min(_RPM_FLOOR, _base)
            self._eff_rpm[_key] = max(_floor, _cur * _RPM_DECREASE)
            self._ok_streak[_key] = 0

    def note_ok(self, provider: Optional[str] = None) -> None:
        """一次成功调用 → 攒够 `_RPM_RECOVER_EVERY` 次就加性回升 (AIMD 加性增)。"""
        with self._lock:
            _key = provider or ""
            if _key not in self._eff_rpm:
                return  # 没收缩过 → 无需恢复
            _n = self._ok_streak.get(_key, 0) + 1
            if _n < _RPM_RECOVER_EVERY:
                self._ok_streak[_key] = _n
                return
            self._ok_streak[_key] = 0
            _base = self._provider_rpm.get(_key, float(self._rpm))
            _next = self._eff_rpm.get(_key, _base) * _RPM_INCREASE
            if _next >= _base:
                # 回到基准 → 清状态, 之后走纯基准路径 (零额外开销)
                self._eff_rpm.pop(_key, None)
                self._ok_streak.pop(_key, None)
            else:
                self._eff_rpm[_key] = _next

    async def acquire(self, timeout: float = 5.0,
                      provider: Optional[str] = None) -> bool:
        """P0-2: 429 冷却窗口让路 — 任一调用方收到 429 抬高冷却戳,
        后续 acquire 先睡到该窗口再排队 (防 6 拨调用方挤同一个 20 RPM 门口)。
        4b: 冷却戳与 RPM 桶均按 provider 分键 — 远端配额按 provider 算,
        一 provider 429 不堵其它 provider (provider=None 通配戳仍堵全员)。
        2026-10-22: 桶容量用**有效速率**(基准 + AIMD), 收过 429 的 provider 自动
        降速排队, 而不是继续把请求丢给对面撞出更多 429。
        """
        _bucket = provider or ""
        lock = self._get_lock()
        deadline = time.time() + timeout
        while time.time() < deadline:
            # P0-2: 429 冷却窗口 (线程级, 跨 loop 安全)
            # 读戳/让路睡眠必须在 with lock 外: 持 threading.Lock 跨 await →
            # 同 loop 第二个 acquire 同步阻塞 OS 线程 → 事件循环永久冻死。
            # 冷却戳由 _GLOBAL_429_COOLDOWN_LOCK 独立保护; 守卫 test_regress_llm_429_cooldown_lock_freeze
            _cd_until = global_429_cooldown_until(provider)
            if _cd_until > time.time():
                _wait_cd = min(_cd_until - time.time() + 0.05, 1.0)
                if _wait_cd > 0:
                    await asyncio.sleep(_wait_cd)
                continue
            with lock:
                now = time.time()
                _ts = self._timestamps.setdefault(_bucket, [])
                _ts[:] = [t for t in _ts if now - t < 60]
                if len(_ts) < self._effective_rpm_locked(_bucket):
                    _ts.append(now)
                    return True
                wait = 60 - (now - _ts[0]) + 0.01
            await asyncio.sleep(min(wait, 1.0))
        return False

    @property
    def available(self) -> int:
        """当前可用速率槽位 (默认桶; 线程级锁保护)"""
        with self._lock:
            now = time.time()
            _ts = self._timestamps.setdefault("", [])
            _ts[:] = [t for t in _ts if now - t < 60]
            return self._rpm - len(_ts)

    async def async_available(self) -> int:
        """异步获取可用速率槽位 (默认桶; 修复 #296: 加锁保护)"""
        with self._lock:
            now = time.time()
            _ts = self._timestamps.setdefault("", [])
            _ts[:] = [t for t in _ts if now - t < 60]
            return self._rpm - len(_ts)


# ── P0-2: 429 冷却窗口 (线程级, 跨 loop 安全) ──
# 任一调用方收到 429 → 抬高此戳 N 秒 (Retry-After 优先, 无则 _429_backoff_seconds);
# acquire 前查此戳, 未到期让路。防多拨并发惊群。
# 4b: 具名 provider 抬自有戳 (只堵自己); provider=None 抬通配戳 (堵全员)。
_GLOBAL_429_COOLDOWN_UNTIL = 0.0
_PROVIDER_429_COOLDOWN_UNTIL: Dict[str, float] = {}  # 有界 = 注册档案名数
_GLOBAL_429_COOLDOWN_LOCK = threading.Lock()


def set_global_429_cooldown(seconds: float,
                            provider: Optional[str] = None) -> None:
    """抬高 429 冷却窗口。provider=None → 通配戳 (堵全员, 旧语义);
    具名 → 该 provider 自有戳 (只堵自己)。取 max, 不回退更早的窗口。"""
    global _GLOBAL_429_COOLDOWN_UNTIL
    _until = time.time() + max(0.0, seconds)
    with _GLOBAL_429_COOLDOWN_LOCK:
        if provider is None:
            _GLOBAL_429_COOLDOWN_UNTIL = max(_GLOBAL_429_COOLDOWN_UNTIL, _until)
        else:
            _PROVIDER_429_COOLDOWN_UNTIL[provider] = max(
                _PROVIDER_429_COOLDOWN_UNTIL.get(provider, 0.0), _until)


def global_429_cooldown_until(provider: Optional[str] = None) -> float:
    """冷却窗口到期时刻 (epoch 秒), 0=无冷却。provider=None → 只看通配戳;
    具名 → max(通配, 该 provider 自有戳)。"""
    with _GLOBAL_429_COOLDOWN_LOCK:
        if provider is None:
            return _GLOBAL_429_COOLDOWN_UNTIL
        return max(_GLOBAL_429_COOLDOWN_UNTIL,
                   _PROVIDER_429_COOLDOWN_UNTIL.get(provider, 0.0))


# ── C (2026-10-20): per-provider 在飞闸 (进程内排队, 不把并发堆到 provider 侧) ──
# 根因: rate_limit_rpm 只限"每分钟多少发", 不限"同时几个在飞"。deerflow 事故里
# 4 个子代理同一瞬间各发一条 7.2k prompt → provider 侧排队, TTFT 从 10s 膨胀到
# 68-69s, 撞穿首调看门狗。首调预算自适应(A)只是"容忍慢", 这里才是"不制造慢":
# 超过上限的请求在**本进程内**等待, 拿到槽位再发。
#
# 设计约束 (踩过的坑):
#   1. 不用 asyncio.Semaphore 做模块级单例 — 它绑事件循环, 第二次 asyncio.run()
#      会 RuntimeError("bound to a different event loop")。这里用 threading.Lock
#      + 计数 + asyncio.sleep 轮询, 跨 loop 安全 (与 RateLimiter 同一套路)。
#   2. **排队超时后放行 (fail-open)**, 不无限等: 闸门是"削峰"不是"限流"。
#      死等会把"provider 慢"升级成"整条链卡死", 反而比不加闸更糟。
#   3. 0/负数 = 关闭闸门 (回滚开关), env XIAOLEI_PROVIDER_INFLIGHT 可调。
_PROVIDER_INFLIGHT_DEFAULT = 2
_PROVIDER_INFLIGHT_POLL_S = 0.02


def provider_inflight_limit() -> int:
    """per-provider 在飞上限; 0 = 关闭闸门。"""
    try:
        return max(0, int(os.environ.get(
            "XIAOLEI_PROVIDER_INFLIGHT", _PROVIDER_INFLIGHT_DEFAULT)))
    except Exception:
        return _PROVIDER_INFLIGHT_DEFAULT


def _provider_queue_timeout() -> float:
    """排队耐心上限: 取 min(单次调用超时, 90s) — 兜住"闸门死等"拖穿外层 300s。"""
    try:
        return max(1.0, min(float(default_call_timeout()), 90.0))
    except Exception:
        return 90.0


class _ProviderInflightGate:
    """计数闸: 进闸 try_enter 原子判断, 出闸 leave; 线程锁保护, 不绑 loop。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._active: Dict[str, int] = {}
        self._peak: Dict[str, int] = {}
        self._overflow = 0          # 排队超时后 fail-open 放行的次数

    def try_enter(self, provider: str, limit: int) -> bool:
        with self._lock:
            n = self._active.get(provider, 0)
            if n >= limit:
                return False
            self._active[provider] = n + 1
            if n + 1 > self._peak.get(provider, 0):
                self._peak[provider] = n + 1
            return True

    def leave(self, provider: str) -> None:
        with self._lock:
            n = self._active.get(provider, 0)
            if n <= 1:
                self._active.pop(provider, None)
            else:
                self._active[provider] = n - 1

    def note_overflow(self) -> None:
        with self._lock:
            self._overflow += 1

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": dict(self._active),
                "peak": dict(self._peak),
                "overflow": self._overflow,
                "limit": provider_inflight_limit(),
            }

    def reset(self) -> None:
        with self._lock:
            self._active.clear()
            self._peak.clear()
            self._overflow = 0


_PROVIDER_INFLIGHT = _ProviderInflightGate()


@asynccontextmanager
async def provider_inflight(provider: Optional[str],
                            timeout: Optional[float] = None):
    """per-provider 在飞槽位上下文 (排队超限后 fail-open 放行)。

    用法: `async with provider_inflight(profile.name): await create(...)`
    """
    _key = provider or "default"
    _limit = provider_inflight_limit()
    if _limit <= 0:                     # 闸门关闭
        yield
        return
    _t0 = time.monotonic()
    _waited = False
    while not _PROVIDER_INFLIGHT.try_enter(_key, _limit):
        if not _waited:
            logger.info("⏳ %s 在飞已达上限 %d, 进程内排队等待 (不堆到 provider)", _key, _limit)
            _waited = True
        if timeout is not None and (time.monotonic() - _t0) >= timeout:
            # fail-open: 削峰可以失效, 但绝不把"排队"变成"失败/卡死"
            _PROVIDER_INFLIGHT.note_overflow()
            logger.warning("在飞闸排队 %.0fs 超时, %s fail-open 放行", timeout, _key)
            break
        await asyncio.sleep(_PROVIDER_INFLIGHT_POLL_S)
    try:
        yield
    finally:
        _PROVIDER_INFLIGHT.leave(_key)



# ============================================================
# GLM 后端（保留原有完整实现）
# ============================================================


class _LoopAwareClient:
    """P0-1: per-loop client 代理 — 跨事件循环安全。

    AsyncOpenAI 内部 httpx.AsyncClient + 连接池持 asyncio.Event, 绑首个建它的
    loop; worker 线程 (ThreadPoolExecutor + asyncio.run) 跨 loop 复用同一实例
    → "Event ... is bound to a different event loop"。

    机制: GLMBackend 持 `{id(loop) → {client_attr: client}}` 缓存; 主 loop 建
    主 client (primary), worker loop 建自己的 client (loop_client)。本代理把
    调用转发到「当前运行 loop 对应的 client」, 无 running loop 时用 primary。
    对 LLMResponse/SDK 对象的属性访问 (getattr) 透传到当前 client, 不影响
    `getattr(client, 'xxx')` 形态的现有代码 (openai SDK 不实现 __getattr__)。
    """

    def __init__(self, primary, backend, profile):
        self._primary = primary
        self._backend = backend
        self._profile = profile

    def _active(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            c = self._backend._loop_client_for(self._profile)
            if c is not None:
                return c
        return self._primary

    def __getattr__(self, name):
        # 仅代理未显式定义的属性 (如 .chat / .close 等), 透明转到当前 loop 的 client
        return getattr(self._active(), name)


class GLMBackend:
    """智谱 GLM API + DeepSeek 封装"""

    def __init__(self, api_key=None, model=None):
        self.api_key = api_key or os.getenv("ZHIPU_API_KEY", "")
        self.model = model or DEFAULT_MODEL
        # ── 默认属性（兼容外部代码 getattr(self, 'openrouter_client') 等）──
        # 注意: 这些属性由 _init_client 按档案 client_attr 字段动态 setattr,
        # 这里只声明 None 默认值, 避免测试 __new__ 路径时 AttributeError。
        self.client = None
        self.deepseek_client = None
        self.openrouter_client = None
        self.openrouter_real_client = None
        # 模型属性默认值 (由 _init_client 按档案 model_attr 覆盖)
        self.deepseek_model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
        self.openrouter_model = os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-v4-flash")
        self._token_stats = TokenStats()
        self._rate_limiter = RateLimiter(RATE_LIMIT_RPM, PROVIDER_RPM)
        self._model_lock = threading.Lock()  # threading.Lock：switch_model 是同步方法
        self._async_model_lock = threading.Lock()  # P0-1: threading.Lock (跨 loop 安全)
        # P0-1: per-loop client 缓存 (id(loop) → {client_attr: client})。
        # 主 loop 建主 client, worker 线程 loop 建自己的, 避免跨 loop 共享 AsyncOpenAI。
        self._loop_client_cache: Dict[int, Dict[str, Any]] = {}
        self.timeout = llm_config.timeout
        self._consecutive_failures = 0  # 连续失败计数
        self._max_consecutive_failures = 10  # 超过此值认为 API 不可用
        # 429 连击计数 (2026-10-03): 语义独立于 _consecutive_failures —
        # 限流是"预期限流"不计系统失败 (对齐流式路径 L886 注释), 只驱动
        # 跨提供商故障转移; 任何成功调用清零。
        self._rate_429_streak = 0
        # ── LLM 响应缓存（ponytail: 相同输入跳过重复 API 调用）──
        self._resp_cache: Dict[str, tuple] = {}  # hash -> (response, timestamp)
        self._cache_max_size = 64
        self._cache_ttl = 300  # 5 分钟 TTL
        self._init_client()

    @property
    def backend_name(self) -> str:
        """当前活跃后端名 — 档案驱动为主, legacy 客户端属性兜底。

        架构对齐 hermes: 生产环境走 profile.available() (API key 存在);
        测试/mocks 走 legacy 属性检查 (手工注入 client 的场景)。
        按当前默认模型路由 (而非注册序首个 available), 多档案同时
        可用时与实际流量去向一致。
        """
        # 1. 档案驱动 (生产路径): 按默认模型路由到可用档案
        _model = getattr(self, "model", None) or DEFAULT_MODEL
        profile = pp.route(_model)
        if profile is not None and profile.available():
            return profile.display()
        for p in pp.list_profiles():
            if p.available():
                return p.display()
        # 2. Legacy 兜底 (测试/mocks): 无 API key 但手工设了 client 属性
        if self.openrouter_client:
            return "Agnes"
        if self.openrouter_real_client:
            return "OpenRouter"
        if self.deepseek_client:
            return "DeepSeek"
        if self.client:
            return "GLM"
        return "none"

    def get_active_provider(self, model: str = None) -> str:
        """模型名 → 提供商名 (档案驱动, 对齐旧语义: 关键字优先→默认兜底→none)。"""
        target = model or self.model
        profile = pp.route(target)
        return profile.name if profile else "none"

    def _init_client(self):
        """档案驱动的客户端初始化 — 照搬 hermes 思路。

        旧实现: 3 段硬编码 (Agnes/OpenRouter/DeepSeek), 加提供商要改 3 处。
        现在: 遍历所有可用档案, 统一 setattr 客户端/模型/flag 属性。
        legacy 属性名 (openrouter_client/deepseek_client/_use_*) 由各档案
        的 client_attr/model_attr/use_flag_attr 驱动, 测试契约保留。
        """
        try:
            import openai
        except ImportError:
            logger.warning("openai 未安装，所有 OpenAI 兼容客户端不可用")
            self._set_all_flags_off()
            return

        # 先关闭全部 legacy flag (默认不可用), 可用档案逐个打开
        for p in pp.list_profiles():
            if p.use_flag_attr:
                setattr(self, p.use_flag_attr, False)

        self._build_clients(pp.list_profiles())

        # GLM (ZhipuAI) — [已关闭] 用户仅保留 Agnes/OpenRouter/DeepSeek
        # if self.api_key:
        #     try:
        #         from zhipuai import ZhipuAI
        #         self.client = ZhipuAI(self.api_key)
        #     except ImportError:
        #         logger.warning("zhipuai 未安装")

    def _build_clients(self, profiles: list) -> None:
        """档案 → 客户端构造 (可用档案才建)。_init_client 与 429 故障转移共用。

        P0-1: 客户端 per-loop 缓存 — AsyncOpenAI 内部 httpx.AsyncClient + 连接池
        持 asyncio.Event, 绑首个建它的 loop; worker 线程 (ThreadPoolExecutor +
        asyncio.run) 跨 loop 复用同一实例 → "Event ... is bound to a different
        event loop"。改法: 档案属性挂 _LoopAwareClient, 调用时转发到「当前
        运行 loop 的 client」, 无 running loop / 找不到时回退 primary。
        """
        try:
            import openai
        except ImportError:
            return
        for p in profiles:
            if not p.available():
                continue
            key = p.api_key()
            url = p.base_url_effective()
            try:
                # 档案 hook: create_client 可覆写客户端构造 (如本地 Ollama 填占位 key)
                client = p.create_client(api_key=key, base_url=url)
                if client is None:
                    client = openai.AsyncOpenAI(api_key=key, base_url=url)
                if p.client_attr:
                    _existing = getattr(self, p.client_attr, None)
                    if _existing is None:
                        # 首次构造: 当前 client 即 primary (无 running loop 的初始化 / 测试路径)
                        _primary = client
                    else:
                        # 已有 proxy 或注入的 stub: 取其内部 primary; stub 不代理
                        if isinstance(_existing, _LoopAwareClient):
                            _primary = _existing._primary
                        else:
                            _primary = _existing
                    setattr(self, p.client_attr, _LoopAwareClient(_primary, self, p))
                if p.model_attr:
                    setattr(self, p.model_attr, p.default_model_effective())
                if p.use_flag_attr:
                    setattr(self, p.use_flag_attr, True)
                logger.info("%s 提供商初始化成功 (model=%s)", p.display(),
                            p.default_model_effective())
            except Exception as e:
                logger.warning("%s 客户端初始化失败: %s", p.display(), e)

    def _loop_client_for(self, profile) -> Any:
        """P0-1: 取当前运行 loop 的 client (per-loop 缓存), 无则建。

        由 _LoopAwareClient._client_factory 调用。profile 为该档案, 返回
        该档案在「当前 loop」专属的 AsyncOpenAI 实例 (不跨 loop 共享)。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if not profile.available():
            return None
        cache = self._loop_client_cache.setdefault(id(loop), {})
        if profile.client_attr and profile.client_attr in cache:
            return cache[profile.client_attr]
        key = profile.api_key()
        url = profile.base_url_effective()
        try:
            client = profile.create_client(api_key=key, base_url=url)
            if client is None:
                import openai
                client = openai.AsyncOpenAI(api_key=key, base_url=url)
            if profile.client_attr:
                cache[profile.client_attr] = client
            return client
        except Exception as e:
            logger.warning("%s 循环内客户端构建失败: %s", profile.display(), e)
            return None

    def _lazy_client_for(self, profile) -> Any:
        """429 故障转移: 按需给备用档案建客户端 (复用 legacy client_attr 槽)。

        P0-1: 属性已是 _LoopAwareClient → 直接返回 (当前 loop 透明路由);
        无 running loop (测试注入 / 同步路径) → 透传内部 primary 给故障转移
        逻辑 (其 _dead_fallback 判定依赖真实 client 对象, 不能被 proxy 遮挡)。
        """
        attr = profile.client_attr
        if attr:
            existing = getattr(self, attr, None)
            if isinstance(existing, _LoopAwareClient):
                return existing
            if existing is not None:
                return existing
        if not attr or not profile.available():
            return None
        if getattr(self, profile.use_flag_attr, None):
            # _init_client 建过但同名槽被别的档案占用 (如 agnes/local 共用
            # openrouter_client) — 强制重建, 保证拿到该档案自己的端点。
            setattr(self, attr, None)
        self._build_clients([profile])
        return getattr(self, attr, None)

    def _set_all_flags_off(self):
        for p in pp.list_profiles():
            if p.use_flag_attr:
                setattr(self, p.use_flag_attr, False)

    def switch_model(self, model: str) -> bool:
        # P0 修复: 白名单校验改为"档案可达"而非静态 SUPPORTED_MODELS。
        # 原逻辑 model not in SUPPORTED_MODELS → return False, 导致 local 模型
        # (qwen/qwen3.5-9b 等, 不在 4 项白名单里) 切换静默失败。
        # 现在: 只要 pp.route(model) 能命中档案 (含 local passthrough) 即放行,
        # 路由层兜底真正可用性 (档案 available() / 端点可达由调用方负责)。
        _routed = pp.route(model)
        if not _routed:
            return False
        # 2026-10-03: 目标档案是 local/Ollama 但未注册或不可用 (端点没起/无 qwen)
        # → 不假装切换成功。旧 bug: pp.route 兜底链把 qwen 路由到 Agnes (local
        # 没进注册表时兜底链 openrouter→agnes), 弹窗报"已切换", 实际请求仍打
        # Agnes 被 429。直接查 local 档案: 注册了但 available()=False, 或压根没注册
        # (model 含 local 关键字 qwen 却 route 命中别的档案) → 拒绝 + 提示根因。
        _local = pp.get_profile("local")
        _wants_local = (
            _routed.name in ("local", "ollama", "local-llm")
            or (_local is None and "qwen" in model.lower()
                and not _routed.name.startswith("local_"))
        )
        if _wants_local and (_local is None or not _local.available()):
            logger.warning(
                "switch_model(%s) 拒绝: 目标本地 Ollama/LM Studio 不可用 "
                "(端点未起或未加载 qwen 模型, 见 providers/local 探测门槛), "
                "请启动 ollama serve 并 pull qwen 模型后重试", model)
            return False
        # 注意：switch_model 是同步方法，_model_lock 保持 threading.Lock
        # 如果需要在 async 上下文中切换模型，应通过 async_switch_model()
        # 2026-10-18 移交卡 #1: 跨 provider 切换时清零 _consecutive_failures,
        # 防止旧 provider 的熔断计数影响新 provider (全局熔断不重置 bug)。
        _old_provider = pp.route(self.model)
        with self._model_lock:
            self.model = model
        if _old_provider is not None and _old_provider.name != _routed.name:
            self._consecutive_failures = 0
        return True

    def _get_async_model_lock(self) -> threading.Lock:
        return self._async_model_lock

    async def async_switch_model(self, model: str) -> bool:
        """异步版本：修复 #297，在 async 上下文中使用 asyncio.Lock。

        P0 修复: 白名单校验改为"档案可达"，与 switch_model 一致。
        2026-10-03: local 不可用拒绝语义同 switch_model (不假装切换成功)。
        P0-1: 锁改 threading.Lock (跨 loop 安全), 同步段极短, 不阻塞事件循环。
        """
        if not self.switch_model(model):
            return False
        with self._async_model_lock:
            self.model = model
        return True

    def get_model(self) -> str:
        return self.model

    def get_token_stats(self) -> Dict[str, Any]:
        return self._token_stats.get_summary()

    def _record_usage(self, response):
        try:
            usage = response.usage
            self._token_stats.record(TokenUsage(
                prompt_tokens=usage.prompt_tokens or 0,
                completion_tokens=usage.completion_tokens or 0,
                total_tokens=usage.total_tokens or 0,
                model=self.model, timestamp=time.time(),
            ))
        except Exception:
            pass

    def _record_usage_from_response(self, data: Dict, model: str):
        try:
            usage = data.get("usage", {})
            self._token_stats.record(TokenUsage(
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                total_tokens=usage.get("total_tokens", 0),
                model=model, timestamp=time.time(),
            ))
        except Exception:
            pass

    def _note_429_stall(self, provider_name: Optional[str], label: str,
                        hb: Dict[str, Any]) -> None:
        """429 且心跳判定"排队不动" → 明确告诉用户是在限流, 不是莫名失败。

        同一 provider 60 秒内只提示一次 (连击时防刷屏)。
        文案要求 (用户 2026-10-20): 说清楚"哪个模型在限流 / 已经没有成功多久 /
        现在在换模型 / 你可以稍后重试或换模型", 不要只说"不可用"。
        """
        _key = provider_name or "default"
        _now = time.time()
        _noted = getattr(self, "_stall_noted", None)
        if _noted is None:
            _noted = {}
            try:
                self._stall_noted = _noted
            except Exception:
                pass
        if _now - float(_noted.get(_key, 0.0)) < 60.0:
            return
        _noted[_key] = _now
        _failing = float(hb.get("failing_s") or 0.0)
        _cap = float(hb.get("cap") or 0.0)
        if hb.get("reason") == "absolute_cap":
            _why = (f"已连续 {_failing / 60:.1f} 分钟没有一次成功"
                    f"（超过 {_cap / 60:.0f} 分钟上限，零星成功也续不动了）")
        else:
            _why = f"已连续 {_failing / 60:.1f} 分钟没有一次成功"
        print(f"    \033[33m⏳ \033[0m\033[2m{label} 在限流：{_why}"
              f" → 判定排队不动，不再干等；正在换可用模型。"
              f"若都不可用，请稍后重试或换模型。\033[0m")
        logger.warning("%s 心跳判定排队不动 (reason=%s, failing=%.0fs, cap=%.0fs)"
                       " → 跳过退避, 直接故障转移",
                       label, hb.get("reason"), _failing, _cap)

    async def _chat_impl(self, messages, temperature=0.7, max_tokens=4096,
                         model=None, tools=None, _retry: int = 0,
                         _skip_rate_limit: bool = False) -> LLMResponse:
        """内部实现：返回结构化 LLMResponse，包含原生 tool_calls"""
        # ── 清理 tool 消息顺序 — 防止 DeepSeek API 400 ──
        # 累积式: 历史上任意 assistant 带过 tool_calls 即保留 tool 消息。
        # 原逻辑(最近 assistant 有 tool_calls 才保留)在"纯文本 assistant 前置"时
        # 误删真实 tool 结果 → agent 看不到结果 → 空转(2026-09-06 同类根因)。
        try:
            cleaned = []
            _ever_had_tool_calls = False
            for m in messages:
                if m["role"] == "assistant" and m.get("tool_calls"):
                    _ever_had_tool_calls = True
                if m["role"] == "tool" and not _ever_had_tool_calls:
                    continue
                cleaned.append(m)
            messages = cleaned
        except Exception:
            pass

        target = model or self.model
        # P0 热切换: caller 未显式指定 model 时, 实时读用户选择 (model_selection.json)
        # 覆盖启动快照 self.model, 让 /model 切换在当前会话即时生效 (无需重启)。
        # 读 selection 很轻 (JSON 单文件), 每次调用读一次可接受; 显式传 model 的
        # caller (ReAct 子代理等) 保持原样不被覆盖。
        if model is None:
            try:
                from core.engine.model_store import load_selection
                _sel_m, _sel_p = load_selection()
                if _sel_m:
                    target = _sel_m
                    # 同步档案 self.model, 让 route() 走新选择 (见 P1 provider 维度)
                    with self._model_lock:
                        self.model = _sel_m
            except Exception:
                pass
        # 4b: 档案解析提前到限流闸前 (route 是纯查表, 无副作用) — acquire 按
        # provider 分键需要档案名; 此处 target 已含 P0 热切换结果
        _profile = pp.route(target)
        # 429 退避后的重试 (自递归) 不再重新领令牌: 刚才已经领过, 再领一次会
        # 把同一段限流窗口等两遍 (cooldown 让路 + 本地睡了 _bk)。
        # 2026-10-22: 排队超时 **fail-open 放行**，绝不伪造一句"请求过于频繁"当回复。
        # 现场 (mini2): AIMD 收缩到地板后 acquire 连续超时，那句占位文本被上层当成
        # 模型正文（JSON 修复/关键词提取各失败 111 次），比 429 本身更难查。
        # 语义与 provider_inflight 一致: 削峰不是限流, 死等会把"慢"升级成"卡死";
        # 真超配额对面会给 429, 走既有退避/故障转移链路。
        if not _skip_rate_limit and not await self._rate_limiter.acquire(
                timeout=3.0, provider=_profile.name if _profile else None):
            logger.warning(
                "%s 限速排队超时 → fail-open 放行 (有效速率 %.1f RPM)",
                _profile.display() if _profile else "?", self._rate_limiter.effective_rpm(
                    _profile.name if _profile else None))

        # ── 缓存命中：相同输入直接返回，跳过重复 API 调用 ──
        try:
            _cache_key = hashlib.sha256(
                json.dumps({"m": messages, "t": temperature, "tok": max_tokens, "mod": target, "tools": bool(tools)}, sort_keys=True, default=str).encode()
            ).hexdigest()[:16]
            _now = time.time()
            if _cache_key in self._resp_cache:
                _cached_resp, _cached_ts = self._resp_cache[_cache_key]
                if _now - _cached_ts < self._cache_ttl:
                    logger.debug(f"LLM cache HIT: key={_cache_key}")
                    return _cached_resp
            elif len(self._resp_cache) >= self._cache_max_size:
                # LRU evict oldest
                oldest = min(self._resp_cache, key=lambda k: self._resp_cache[k][1])
                del self._resp_cache[oldest]
        except Exception:
            pass

        # 懒加载: 缓存未命中、真正要发请求时才等本地服务就绪 (bonsai 的 420s 阻塞
        # 已从 create_client 迁至 ensure_ready, 初始化路径零等待 — 2026-10-07 卡死根因)
        if _profile is not None and not await asyncio.to_thread(_profile.ensure_ready):
            logger.warning("%s 未就绪 (拉起失败或超时), 继续调用走失败兜底", _profile.display())

        def _cache_store(resp: LLMResponse) -> LLMResponse:
            try:
                self._resp_cache[_cache_key] = (resp, time.time())
            except Exception:
                pass
            return resp

        # ── 档案驱动 dispatch: 选档案 → 取 client/model → 统一调用 ──
        # 旧实现: deepseek/openrouter/agnes 三段几乎相同的 if 块 (加提供商=加一段)。
        # 现在: pp.route(target) 选档案, 全程读档案字段 (client_attr/model_attr/
        #       model_passthrough/reasoning_fallback), 单循环通用调用。
        logger.info("LLM.chat: provider=%s model=%s",
                    _profile.name if _profile else "none", target)
        # 必须放在 if _profile / if _client 之外: 档案为 None 或 client 缺凭据未启用时
        # 也会走到方法尾部 1062 行 `if not _was_429` (走"LLM 不可用"兜底), 若嵌套块
        # 未执行则 _was_429 从未绑定 → UnboundLocalError (潜伏 bug, 2026-10-13 修复)
        _was_429 = False  # 429 走独立连击计数, 不累计系统失败 (2026-10-03)
        if _profile:
            _client = (getattr(self, _profile.client_attr, None)
                       if _profile.client_attr else None)
            if _client:
                # 模型选择: 聚合平台透传 target (model_passthrough),
                # 固定端点用档案默认模型属性。
                if _profile.model_passthrough:
                    _model = target or _profile.default_model_effective()
                elif _profile.model_attr:
                    _model = getattr(self, _profile.model_attr,
                                     _profile.default_model_effective())
                else:
                    _model = _profile.default_model_effective()
                # P1: 消息预处理 (提供商特定格式)
                messages = _profile.prepare_messages(messages)
                # P1: fixed_temperature 覆盖 caller 传入值
                # 支持三种状态: None(用caller值) / float(固定值) / OMIT_TEMPERATURE(不发送)
                _effective_temp = temperature  # 默认用 caller 传入值
                if _profile and _profile.fixed_temperature is not None:
                    if _profile.fixed_temperature is OMIT_TEMPERATURE:
                        _effective_temp = OMIT_TEMPERATURE  # 标记为省略
                    else:
                        _effective_temp = _profile.fixed_temperature
                _t0 = time.time()
                _was_429 = False  # 429 走独立连击计数, 不累计系统失败 (2026-10-03)
                try:
                    # P1: 请求体扩展 (如 OpenRouter reasoning config)
                    _extra_body = _profile.build_extra_body(session_id=None)
                    _kwargs_extras_top, _kwargs_extras_body = (
                        _profile.build_api_kwargs_extras(model=_model))
                    _payload = dict(model=_model, messages=messages,
                                    max_tokens=max_tokens,
                                    **_kwargs_extras_top)
                    # P0 修复 B5: OMIT_TEMPERATURE 哨兵三态 — 命中则真省略字段
                    if _effective_temp is not OMIT_TEMPERATURE:
                        _payload["temperature"] = _effective_temp
                    # P0 修复 C2: hook 输出并入 SDK extra_body= (顶层未知 kwarg 会 TypeError)
                    _merged_body = {**_extra_body, **_kwargs_extras_body}
                    if _merged_body:
                        _payload["extra_body"] = _merged_body
                    payload = _payload
                    if tools:
                        payload["tools"] = tools
                        payload["tool_choice"] = "auto"
                    logger.info("LLM → %s (model=%s, tools=%s)",
                                _profile.display(), _model, bool(tools))
                    if os.environ.get("XIAOLEI_LOG_LLM_CALLER") == "1":
                        # 诊断开关: 无 tools 的调用往往是"每步都在烧的隐性开销",
                        # 日志里只有 provider/model 根本追不到调用点。
                        import traceback as _tb
                        _frames = [f"{f.filename.split('/core/')[-1]}:{f.lineno}"
                                   for f in _tb.extract_stack()[-6:-1]]
                        logger.info("LLM 调用点: %s", " <- ".join(_frames))
                    # C (2026-10-20): 在飞闸 — 超出 per-provider 上限时本进程排队
                    async with provider_inflight(
                            _profile.name, timeout=_provider_queue_timeout()):
                        response = await asyncio.wait_for(
                            _client.chat.completions.create(**payload),
                            timeout=default_call_timeout(),  # T1: 单一来源, 不再硬编码 180
                        )
                    if hasattr(response, 'choices') and response.choices:
                        message = response.choices[0].message
                        content = getattr(message, 'content', None) or ""
                        # 思考模型兜底: content 空时用 reasoning_content
                        # (档案 reasoning_fallback, 仅 Agnes 类思考模型)
                        if not content and _profile.reasoning_fallback:
                            content = getattr(message, 'reasoning_content', None) or ""
                        tc = getattr(message, 'tool_calls', None)
                        # 2026-10-21: 带上 token 用量 —— 只凭 429 次数无法判断
                        # 限的是"每分钟请求数"还是"每分钟 token 数"(TPM); 大窗口下
                        # 后者更常见, 而旧日志里一个 token 数都没有。
                        _u = getattr(response, "usage", None)
                        _pt = int(getattr(_u, "prompt_tokens", 0) or 0)
                        _ct = int(getattr(_u, "completion_tokens", 0) or 0)
                        _elapsed = time.time() - _t0
                        logger.info("LLM %s返回: content_len=%d tool_calls=%s "
                                    "prompt_tokens=%d completion_tokens=%d",
                                    _profile.display(), len(content), bool(tc), _pt, _ct)
                        # 2026-10-22 慢调用告警: 只看"返回了什么"看不出"等了多久",
                        # 慢调用是 e2e 超时的主要成本, 必须单独可见。
                        if _elapsed > 60:
                            logger.warning(
                                "LLM 慢调用 %.1fs: %s prompt_tokens=%d completion_tokens=%d",
                                _elapsed, _profile.display(), _pt, _ct)
                        self._consecutive_failures = 0
                        self._rate_429_streak = 0
                        # 2026-10-22: AIMD 加性增 — 成功累积到阈值就把有效速率抬回来
                        try:
                            self._rate_limiter.note_ok(_profile.name)
                        except Exception:
                            pass
                        _dead_fallback_reset()  # 主档案成功 → 新窗口 (对标 hermes)
                        log_llm_call("ok", _model, time.time() - _t0,
                                     prompt_chars=sum(len(str(m.get("content", ""))) for m in messages))
                        if tc:
                            tc_list = [{"id": getattr(t, 'id', ''),
                                        "type": getattr(t, 'type', 'function'),
                                        "function": {"name": t.function.name,
                                                     "arguments": t.function.arguments}}
                                       for t in tc]
                            resp = LLMResponse(content=content, tool_calls=tc_list)
                            # 填充 usage（P3-遗留1）
                            try:
                                if hasattr(response, 'usage') and response.usage is not None:
                                    u = response.usage
                                    resp.usage = TokenUsage(
                                        prompt_tokens=getattr(u, 'prompt_tokens', 0) or 0,
                                        completion_tokens=getattr(u, 'completion_tokens', 0) or 0,
                                        total_tokens=getattr(u, 'total_tokens', 0) or 0,
                                        model=_model,
                                        timestamp=time.time(),
                                    )
                                self._record_usage(response)
                            except Exception:
                                pass
                            return _cache_store(resp)
                        resp = LLMResponse(content=content or "")
                        # 填充 usage（P3-遗留1）
                        try:
                            if hasattr(response, 'usage') and response.usage is not None:
                                u = response.usage
                                resp.usage = TokenUsage(
                                    prompt_tokens=getattr(u, 'prompt_tokens', 0) or 0,
                                    completion_tokens=getattr(u, 'completion_tokens', 0) or 0,
                                    total_tokens=getattr(u, 'total_tokens', 0) or 0,
                                    model=_model,
                                    timestamp=time.time(),
                                )
                            self._record_usage(response)
                        except Exception:
                            pass
                        return _cache_store(resp)
                except asyncio.TimeoutError:
                    logger.error("%s API 调用超时(%.0fs)", _profile.display(), default_call_timeout())
                    log_llm_call("timeout", _model, time.time() - _t0)
                except Exception as e:
                    _es = str(e)
                    # 2026-10-18 移交卡 #1: 欠费/配额类硬错 → 单次 fail-fast + 立即切备用
                    # 不累计 _consecutive_failures, 不退避重试 (17 遍重复 402 的根因)
                    if is_unrecoverable_error(e, _es):
                        logger.warning("%s 不可恢复错误: %s → 立即切备用 provider",
                                       _profile.display(), _es[:120])
                        # 402 欠费是"长时间不会恢复"的状态: 记进长窗口黑名单,
                        # 主档案下次成功也不擦除 (否则 429 又去撞 402, 一场任务刷 6 遍)
                        _billing_dead_record(_profile.name)
                        log_llm_call("unrecoverable", _model, time.time() - _t0, extra=_es[:120])
                        _fo = await self._try_failover_unrecoverable(
                            exclude=_profile, messages=messages,
                            temperature=_effective_temp, max_tokens=max_tokens,
                            tools=tools,
                            kwargs_extras_top=_kwargs_extras_top,
                            extra_body=_merged_body,
                        )
                        if _fo is not None:
                            return _cache_store(_fo)
                        # 无可用备用 → 落 mock 但不累计计数
                        if _llm_429_forbid_mock():
                            # 2026-11-13: 旧代码用未定义的 `_bn` → 一开 FORBID_MOCK
                            # 就抛 NameError, 把"明确的禁用兜底错误"变成莫名其妙的崩溃。
                            raise RuntimeError(
                                f"LLM 后端 [{_profile.display()}] 不可恢复错误且 FORBID_MOCK 开启: {_es[:120]}")
                        return LLMResponse(content="[LLM_MOCK] 系统正在处理您的请求...", is_mock=True)
                    if is_rate_limit(e, _es):
                        # 429 是"预期限流": 不计系统失败 (对齐流式路径语义),
                        # 独立连击计数驱动跨提供商故障转移 (2026-10-03)
                        self._rate_429_streak += 1
                        # T2: 429 独立退避 — 优先 Retry-After (分钟级窗口),
                        # 防重试风暴打满 RPM (事故 2026-09-20 同款根因)
                        _bk = _429_backoff_seconds(e, self._rate_429_streak)
                        logger.warning("%s 429 限流 (连击=%d) → 冷却 %.0fs 让其他调用方让路, 先试切备用模型; 无备用则交上层重试 (链内最多等 %.0fs)",
                                       _profile.display(), self._rate_429_streak, _bk,
                                       _llm_429_retry_max_backoff())
                        _was_429 = True
                        # P0-2: 抬高 429 冷却窗口 — 同 provider 其它调用方
                        # (L3/STM/summary/distill/主循环) 下一发 acquire 前让路, 防惊群
                        # 2026-10-22: 同一波限流只收缩一次 —— 一次逻辑请求会被
                        # SDK 重试 + 我们的 429 退避各撞一遍, 每遍都 ×0.6 会秒掉到地板
                        # (mini2 现场: 一路降到 2 RPM → 谁也拿不到令牌)。判据用冷却戳:
                        # 冷却已生效 = 还是同一波, 不再收缩。
                        _cd_was_active = global_429_cooldown_until(_profile.name) > time.time()
                        set_global_429_cooldown(_bk, provider=_profile.name)
                        # AIMD 乘性减 — 该 provider 有效速率 ×0.6, 后续 acquire 自动降速
                        if not _cd_was_active:
                            try:
                                self._rate_limiter.note_429(_profile.name)
                            except Exception:
                                pass
                        # 心跳 (2026-10-20): 窗口 (默认 3 分钟) 内零成功 = 限流且排队
                        # 不动 → 退避只会让人干等, 直接当本次不可用, 立刻故障转移。
                        # 反过来: 窗口内还有成功 (其它子代理/L3/总结在跑) = 队列在走,
                        # 照常退避重试 —— "并发多被限流"是常态, 不能一撞就判死。
                        _hb = _ph.HEARTBEAT.state(_profile.name)
                        # 跨提供商故障转移: 连击达阈值 **或** 心跳判定排队不动
                        if (self._rate_429_streak >= _llm_429_failover_threshold()
                                or _hb["stalled"]):
                            _fo = await self._try_failover_429(
                                exclude=_profile, messages=messages,
                                temperature=_effective_temp, max_tokens=max_tokens,
                                tools=tools,
                                kwargs_extras_top=_kwargs_extras_top,
                                extra_body=_merged_body,
                            )
                            if _fo is not None:
                                return _cache_store(_fo)
                        # C2: 429 throttle 事件 — 纯旁路, 全吞异常, 不影响主流程
                        try:
                            from core.multi_agent_v2.agents.subagent.events import emit as _ev_emit, EventKind as _ev_kind
                            _ev_emit(_ev_kind.THROTTLE, "main", "", "", provider=_profile.display(), backoff_s=_bk, streak=self._rate_429_streak)
                        except Exception:
                            pass
                        if _hb["stalled"]:
                            # 排队不动: 退避无意义, 只给用户一句准话 + 落 stall 事件
                            self._note_429_stall(_profile.name, _profile.display(), _hb)
                            log_llm_call("stall", _model, time.time() - _t0,
                                         extra=f"{_hb['reason']};failing={_hb['failing_s'] or 0:.0f}s")
                        else:
                            # 2026-10-20 修: 退避完**真的重试** (旧实现睡完就掉 mock,
                            # 日志却在说"退避后会重试" — 用户看到的"一半就失败")。
                            # 退避已经很长 (>20s) 就不再链内等: 交给上层重试, 别干等。
                            if (_retry < _llm_429_retry_max()
                                    and _bk <= _llm_429_retry_max_backoff()):
                                await _429_sleep(_bk)
                                logger.warning("%s 429 退避结束 → 重试本次请求 (%d/%d)",
                                               _profile.display(), _retry + 1,
                                               _llm_429_retry_max())
                                return await self._chat_impl(
                                    messages, temperature=temperature,
                                    max_tokens=max_tokens, model=model, tools=tools,
                                    _retry=_retry + 1, _skip_rate_limit=True)
                    else:
                        logger.error("%s API 调用异常: %s", _profile.display(), e)
                    log_llm_call("exception", _model, time.time() - _t0, extra=str(e)[:120])
        # GLM (ZhipuAI) / 旧 DeepSeek 直连 — [已关闭]
        # 现在由档案驱动: 加提供商 = provider_profiles.py 加一个 register_provider(),
        # 客户端/模型/base_url 全部走档案字段, 本文件不再写平行 if 块。

        # 429 掉 mock (未故障转移成功 / 无备用) → streak【保留】累积,
        # 让下一个 ReAct 调用继续触发故障转移 (限流持续信号)。
        # 清零只发生在成功路径 (正常返回 / 故障转移成功)。
        if not _was_429:
            # 429 是预期限流 (连击计数已驱动退避/故障转移), 不累计系统失败 —
            # 对齐流式路径语义 (2026-10-03); 超时/其他异常才计系统失败。
            self._consecutive_failures += 1
        # P1-3B: 带后端名的失败可见性 + 连续失败 ≥2 时给用户一行提示（哪个后端、预计退避），
        # 避免用户以为挂死。退避封顶：单次 LLM 请求超时 = default_call_timeout()（_chat_impl 的 wait_for）。
        _bn = self.backend_name
        # 2026-09-20: 旧文案 "已关闭 DeepSeek/Cloudflare/GLM，仅 Agnes" 是插件化重构前
        # 的遗留硬编码, 语义已过时 — 改为按档案实际可用性动态列出。
        _avail, _debt, _unavail = _provider_availability_lists(pp.list_profiles())
        # 心跳 (2026-10-20): 把"限流且排队不动"单列出来 — 和"没配/欠费"是三种病,
        # 用户该看到的是"Agnes 在限流", 不是笼统的"LLM 不可用"。
        try:
            _stalled = _ph.HEARTBEAT.stalled_providers()
        except Exception:
            _stalled = []
        _stopped_display = []
        for _n in _stalled:
            try:
                _stopped_display.append(pp.display_name_for(_n) or _n)
            except Exception:
                _stopped_display.append(_n)
        logger.warning(_unavailable_log_line(
            was_429=_was_429,
            consecutive_failures=self._consecutive_failures,
            rate_429_streak=self._rate_429_streak,
            backend=_bn,
            available=_avail,
            unavail=_unavail,
            debt=_debt,
            stalled=_stopped_display,
        ))
        if self._consecutive_failures >= 2:
            # 退避上限封顶：单次超时 default_call_timeout()，连续 N 次 ≈ N*单次
            # （429 已有独立 sleep 退避；超时由调用方轮次重试驱动；
            # 这里把"预计等待"显式说出来，防用户以为挂死）
            _est = self._consecutive_failures * default_call_timeout()
            print(
                f"    \033[33m⚠ \033[0m\033[2mLLM 后端 [{_bn}] 连续 {self._consecutive_failures} 次失败，"
                f"单次请求超时 {default_call_timeout():.0f}s，预计 {max(_est, 60)}s 内重试；若持续失败将走工具结果兜底。\033[0m"
            )
        if _stopped_display:
            # 用户要的准话: 谁在限流 / 不是莫名失败 / 下一步干什么
            print(
                f"    \033[33m⏳ \033[0m\033[2m{', '.join(_stopped_display)} 在限流且排队不动"
                f"（{_ph.heartbeat_window():.0f} 秒内一次成功都没有），"
                f"建议稍后重试或换模型。\033[0m"
            )
        # 修复 #295: 假字符串保留（6 处消费方靠它检测），但补结构化标记 is_mock
        # 让新代码不必 substring 扫描
        log_llm_call("mock", getattr(self, "model", "?"), 0.0,
                     extra=f"consecutive_failures={self._consecutive_failures}")
        # 2026-10-03: mock 兜底响应【不写 LRU 缓存】— 否则 5min TTL 内相同输入
        # 直接命中假回复, 限流窗口一过也不会再真打 API。正常响应仍走 _cache_store。
        # XIAOLEI_LLM_FORBID_MOCK=1 → 不兜 mock, 抛真实错误 (对标 hermes 全链耗尽=真实报错)
        if _llm_429_forbid_mock():
            raise RuntimeError(
                f"LLM 后端 [{_bn}] 全链耗尽且 FORBID_MOCK 开启: "
                f"consecutive_failures={self._consecutive_failures}, "
                f"429_streak={self._rate_429_streak} "
                f"(可用后端: {', '.join(_avail) or '无'})"
            )
        return LLMResponse(content="[LLM_MOCK] 系统正在处理您的请求...", is_mock=True)

    async def _try_failover_429(self, *, exclude, messages, temperature,
                                max_tokens, tools, kwargs_extras_top=None,
                                extra_body=None) -> Optional[LLMResponse]:
        """429 连击达阈值 → 切到下一个可用提供商重试 (2026-10-03)。

        exclude: 当前限流的档案 (pp.route 命中者)。
        候选 = 注册序里其他 available() 档案, 排除 model_passthrough 聚合平台
        (OpenRouter 等计费档, 误切会烧钱/同样被限)。全失败 → None (调用方掉 mock)。
        成功返回该档 LLMResponse (is_mock=False), 并把 streak 清零。
        """
        if kwargs_extras_top is None:
            kwargs_extras_top = {}
        if extra_body is None:
            extra_body = {}
        # 4b: 通配冷却未到期 → 全员死, 直接交 mock (预检消 N 候选 × 5s 白等)
        if global_429_cooldown_until() > time.time():
            return None
        for cand in pp.list_profiles():
            if cand.name == getattr(exclude, "name", None):
                continue
            if cand.model_passthrough:
                continue  # 聚合平台不透传, 也不做 429 应急切档目标
            if not cand.available():
                continue
            if _billing_dead_stale(cand.name):
                # 402 欠费在长窗口内不会好 — 别每次都撞一遍 (实测一场任务 402 刷 6 次)
                logger.debug("LLM 429 故障转移跳过 %s (欠费/配额窗口内不可用)",
                             cand.display())
                continue
            # 4b: 候选自有/通配冷却未到期 → 只跳过该候选, 试下一个
            # (旧通配单键: 某档 429 → acquire 睡满冷却 → break 放弃全员 →
            #  健康候转移死在门口, 全员掉 mock — 本守卫锁死的根因)
            if global_429_cooldown_until(cand.name) > time.time():
                continue
            # P0-2: 故障转移枪也走统一限流器 (原直接 create 绕路 → 惊群),
            # 4b 按候选 provider 分键; 拿不到闸 = 该候选死 ≠ 全员死 → continue
            if not await self._rate_limiter.acquire(
                    timeout=5.0, provider=cand.name):
                continue
            # 本窗口已死的备用 provider 跳过 (对标 hermes _unavailable_fallback_keys)
            if _dead_fallback_stale(cand.name):
                logger.debug("LLM 429 故障转移跳过 %s (本窗口已死, 窗口 %.0fs)",
                             cand.display(), _DEAD_FALLBACK_TTL)
                continue
            _client = self._lazy_client_for(cand)
            if _client is None:
                continue
            _m = cand.default_model_effective()
            # 备用档案自带 fixed_temperature / 请求扩展点
            _eff_temp = temperature
            if cand.fixed_temperature is not None:
                _eff_temp = cand.fixed_temperature
            try:
                _payload = dict(model=_m,
                                messages=cand.prepare_messages(messages),
                                max_tokens=max_tokens,
                                **kwargs_extras_top)
                if _eff_temp is not OMIT_TEMPERATURE:
                    _payload["temperature"] = _eff_temp
                _merged = {**cand.build_extra_body(session_id=None),
                           **cand.build_api_kwargs_extras(model=_m)[1],
                           **extra_body}
                if _merged:
                    _payload["extra_body"] = _merged
                if tools:
                    _payload["tools"] = tools
                    _payload["tool_choice"] = "auto"
                logger.info("LLM 429 故障转移 → %s (model=%s)", cand.display(), _m)
                async with provider_inflight(
                        cand.name, timeout=_provider_queue_timeout()):
                    response = await _client.chat.completions.create(**_payload)
                if hasattr(response, "choices") and response.choices:
                    message = response.choices[0].message
                    content = getattr(message, "content", None) or ""
                    if not content and cand.reasoning_fallback:
                        content = getattr(message, "reasoning_content", None) or ""
                    tc = getattr(message, "tool_calls", None)
                    tc_list = ([{"id": getattr(t, "id", ""),
                                 "type": getattr(t, "type", "function"),
                                 "function": {"name": t.function.name,
                                              "arguments": t.function.arguments}}
                                for t in tc] if tc else None)
                    self._rate_429_streak = 0
                    self._consecutive_failures = 0
                    try:
                        self._rate_limiter.note_ok(cand.name)
                    except Exception:
                        pass
                    _dead_fallback_reset()  # 备用成功 = 该 provider 可用, 清已死集合
                    logger.warning("LLM 429 已切换为 %s 模型", cand.display())
                    return LLMResponse(content=content or "", tool_calls=tc_list or [])
            except Exception as fe:
                logger.warning("LLM 429 故障转移 %s 失败: %s (本窗口不再重试)", cand.display(), fe)
                _dead_fallback_record(cand.name)  # 本窗口已死: 下次故障转移跳过它
                if is_unrecoverable_error(fe, str(fe)):
                    # 备用本身欠费 (如 DeepSeek 402) → 长窗口拉黑, 别每轮 429 都撞
                    _billing_dead_record(cand.name)
                continue
        return None

    async def _try_failover_unrecoverable(self, *, exclude, messages, temperature,
                                          max_tokens, tools, kwargs_extras_top=None,
                                          extra_body=None) -> Optional[LLMResponse]:
        """不可恢复错误 (402/insufficient/billing) → 立即切备用 provider 重试。

        与 _try_failover_429 的区别:
        - 不过冷却 (unrecoverable 不依赖时间窗口, 应立即切)
        - 不清 streak (streak 只用于 429 限流语义)
        - 成功后清 _consecutive_failures (同 provider 自换保留, 跨 provider 清零)
        """
        if kwargs_extras_top is None:
            kwargs_extras_top = {}
        if extra_body is None:
            extra_body = {}
        for cand in pp.list_profiles():
            if cand.name == getattr(exclude, "name", None):
                continue
            if cand.model_passthrough:
                continue
            if not cand.available():
                continue
            if _billing_dead_stale(cand.name):
                logger.debug("LLM 故障转移跳过 %s (欠费/配额窗口内不可用)", cand.display())
                continue
            _client = self._lazy_client_for(cand)
            if _client is None:
                continue
            _m = cand.default_model_effective()
            _eff_temp = temperature
            if cand.fixed_temperature is not None:
                _eff_temp = cand.fixed_temperature
            try:
                _payload = dict(model=_m,
                                messages=cand.prepare_messages(messages),
                                max_tokens=max_tokens,
                                **kwargs_extras_top)
                if _eff_temp is not OMIT_TEMPERATURE:
                    _payload["temperature"] = _eff_temp
                _merged = {**cand.build_extra_body(session_id=None),
                           **cand.build_api_kwargs_extras(model=_m)[1],
                           **extra_body}
                if _merged:
                    _payload["extra_body"] = _merged
                if tools:
                    _payload["tools"] = tools
                    _payload["tool_choice"] = "auto"
                logger.info("LLM 不可恢复错误故障转移 → %s (model=%s)", cand.display(), _m)
                async with provider_inflight(
                        cand.name, timeout=_provider_queue_timeout()):
                    response = await _client.chat.completions.create(**_payload)
                if hasattr(response, "choices") and response.choices:
                    message = response.choices[0].message
                    content = getattr(message, "content", None) or ""
                    if not content and cand.reasoning_fallback:
                        content = getattr(message, "reasoning_content", None) or ""
                    tc = getattr(message, "tool_calls", None)
                    tc_list = ([{"id": getattr(t, "id", ""),
                                 "type": getattr(t, "type", "function"),
                                 "function": {"name": t.function.name,
                                              "arguments": t.function.arguments}}
                                for t in tc] if tc else None)
                    # 跨 provider 切换 → 清零连续失败计数
                    if cand.name != getattr(exclude, "name", None):
                        self._consecutive_failures = 0
                    logger.info("LLM 不可恢复错误故障转移成功: %s content_len=%d",
                                cand.display(), len(content))
                    return LLMResponse(content=content or "", tool_calls=tc_list or [])
            except Exception as fe:
                logger.warning("LLM 不可恢复错误故障转移 %s 失败: %s", cand.display(), fe)
                if is_unrecoverable_error(fe, str(fe)):
                    _billing_dead_record(cand.name)
                continue
        return None

    async def chat(self, messages, temperature=0.7, max_tokens=4096,
                   model=None, tools=None) -> str:
        """向后兼容包装器：返回字符串，支持 tool_calls 的 JSON 序列化"""
        # FIFO 队列 (2026-10-20): 同 provider 先来后到 (旧的是"抢位"),
        # 免得主代理的请求排在 4 个子代理后面。队列到点 fail-open, 不会卡死。
        async with _ph.provider_queue_slot(
                _provider_name_of(model or getattr(self, "model", None))):
            resp = await self._chat_impl(messages, temperature=temperature,
                                         max_tokens=max_tokens, model=model, tools=tools)
        if resp.tool_calls or resp.reasoning_content:
            d = {"role": "assistant", "content": resp.content}
            if resp.tool_calls:
                d["tool_calls"] = resp.tool_calls
            if resp.reasoning_content:
                d["reasoning_content"] = resp.reasoning_content
            return json.dumps({"choices": [{"message": d}]}, ensure_ascii=False)
        return resp.content

    async def chat_structured(self, messages, temperature=0.7, max_tokens=4096,
                              model=None, tools=None) -> LLMResponse:
        """原生工具调用：返回 LLMResponse 含结构化 tool_calls"""
        # FIFO 队列: 与 chat() 同一把闸 (见 provider_health 模块头)
        async with _ph.provider_queue_slot(
                _provider_name_of(model or getattr(self, "model", None))):
            return await self._chat_impl(messages, temperature=temperature,
                                         max_tokens=max_tokens, model=model, tools=tools)

    async def _accumulate_stream(self, response, on_text=None,
                                 reasoning_fallback: bool = False):
        """共享流式累积器 — 把 openai async stream 累积成 (content, tool_calls, finish, stream_usage)。

        旧 deepseek/openrouter 两块逐行重复的 chunk 循环抽成一处,
        档案驱动路径与 legacy 回退路径共用。reasoning_fallback=True 时
        content 空块用 reasoning_content 兜底 (Agnes 思考模型特性)。
        stream_usage: 最后一次携带 usage 的 chunk（last-write-wins），可能为 None。
        """
        full_content = ""
        tool_call_buffers: Dict[int, Dict] = {}
        finish_reason = None
        stream_usage = None
        # T4: 流式看门狗 — N 秒无新 chunk 判定卡死, 立即 abort (不再等满总超时)。
        # 非流式路径 (force_non_stream) 无此保护, 这是把 Agnes 改回流式(灰度)的前提。
        _stall_timeout = float(os.environ.get("XIAOLEI_STREAM_STALL_TIMEOUT", "30"))
        _aiter = response.__aiter__()
        while True:
            try:
                chunk = await asyncio.wait_for(_aiter.__anext__(), timeout=_stall_timeout)
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                raise TimeoutError(f"流式卡死: {_stall_timeout:.0f}s 无新 chunk, 提前 abort")
            # 捕获 stream_options={"include_usage": True} 返回的 usage chunk（last-write-wins）
            if getattr(chunk, "usage", None):
                stream_usage = chunk.usage
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            finish_reason = chunk.choices[0].finish_reason
            text = delta.content
            if not text and reasoning_fallback:
                text = getattr(delta, "reasoning_content", None)
            if text:
                full_content += text
                if on_text:
                    on_text(text)
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tool_call_buffers:
                        tool_call_buffers[idx] = {"id": "", "function": {"name": "", "arguments": ""}}
                    buf = tool_call_buffers[idx]
                    if tc_delta.id:
                        buf["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            buf["function"]["name"] += tc_delta.function.name
                        if tc_delta.function.arguments:
                            buf["function"]["arguments"] += tc_delta.function.arguments
        tool_calls = []
        for idx in sorted(tool_call_buffers.keys()):
            buf = tool_call_buffers[idx]
            tool_calls.append({
                "id": buf["id"] or f"call_{buf['function']['name']}_{int(time.time())}",
                "type": "function",
                "function": {"name": buf["function"]["name"],
                             "arguments": buf["function"]["arguments"]},
            })
        return full_content, tool_calls, finish_reason, stream_usage

    def _resolve_stream_client(self, target: str):
        """档案驱动选流式 client/model — 返回 (client, model, profile, reasoning_fallback)。

        架构: 档案驱动为主 + legacy 兜底，与 backend_name 同层设计。
        1. 档案路径: pp.route() 命中已配置档案 → getattr(client_attr)
        2. Legacy 兜底: 测试/mocks 手工注入 client 属性 (无 API key 场景)
        3. 全空 → (None, None, None, False)
        """
        # 1. 档案驱动
        profile = pp.route(target)
        if profile and profile.client_attr:
            client = getattr(self, profile.client_attr, None)
            if client:
                if profile.model_passthrough:
                    model = target or profile.default_model_effective()
                elif profile.model_attr:
                    model = getattr(self, profile.model_attr, profile.default_model_effective())
                else:
                    model = profile.default_model_effective()
                return client, model, profile, profile.reasoning_fallback
        # 2. Legacy 兜底 (测试/mocks 手工注入 client)
        if self.openrouter_client:
            return self.openrouter_client, getattr(self, "openrouter_model", ""), None, True
        if self.openrouter_real_client:
            return self.openrouter_real_client, target or "deepseek/deepseek-v4-flash", None, False
        if self.deepseek_client:
            return self.deepseek_client, getattr(self, "deepseek_model", "deepseek-chat"), None, False
        return None, None, None, False

    async def chat_stream(self, messages, temperature=0.7, max_tokens=4096,
                          model=None) -> AsyncIterator[str]:
        target = model or self.model
        _t0 = time.time()  # 2026-10-23: 流式出口也落账 (log_llm_call 双写 HEARTBEAT + JSONL)
        _prof0 = pp.route(target)
        # 2026-10-22: 同 _chat_impl —— 排队超时 fail-open 放行, 不 yield 占位文本
        if not await self._rate_limiter.acquire(
                timeout=3.0, provider=_prof0.name if _prof0 else None):
            logger.warning(
                "%s 流式限速排队超时 → fail-open 放行 (有效速率 %.1f RPM)",
                _prof0.display() if _prof0 else "?",
                self._rate_limiter.effective_rpm(_prof0.name if _prof0 else None))

        # 档案驱动: 选到可用流式 client 才真正流式; 否则走 legacy 占位。
        client, s_model, _profile, reasoning_fb = self._resolve_stream_client(target)
        if _profile is not None and not await asyncio.to_thread(_profile.ensure_ready):
            logger.warning("%s 未就绪 (拉起失败或超时), 继续调用走失败兜底", _profile.display())
        if client:
            try:
                # C (2026-10-20): 在飞闸 — 真流式要一直占槽到流结束 (provider 侧的压力
                # 在逐块产出期间, 不是 create() 返回那一刻)
                async with provider_inflight(
                        _profile.name if _profile else None,
                        timeout=_provider_queue_timeout()):
                    response = await client.chat.completions.create(
                        model=s_model, messages=messages,
                        temperature=temperature, max_tokens=max_tokens,
                        stream=True)
                    # 逐块 yield 保持真流式 (区别于 chat_structured_stream 的全量聚合)
                    async for chunk in response:
                        if not chunk.choices:
                            continue
                        delta = chunk.choices[0].delta
                        text = delta.content
                        if not text and reasoning_fb:
                            text = getattr(delta, "reasoning_content", None)
                        if text:
                            yield text
                log_llm_call("ok", s_model, time.time() - _t0, extra="stream")
                return
            except Exception:
                # 2026-10-23: 流式失败落账 (与 legacy 兜底占位区分 — 真调过且失败)
                log_llm_call("exception", s_model, time.time() - _t0, extra="stream")

        # legacy 兜底 (旧行为: Agnes 流式不可用占位)
        if not client:
            log_llm_call("unavailable", target, 0.0, extra="stream:legacy")
        yield "Agnes 流式响应不可用"

    async def chat_structured_stream(self, messages, temperature=0.7, max_tokens=4096,
                                      model=None, tools=None, on_text=None,
                                      _retry: int = 0,
                                      _skip_rate_limit: bool = False) -> LLMResponse:
        """流式工具调用 — 对标 Opencode 的 streamText + 事件处理器
        
        on_text: 可选回调，每收到文本块时调用 on_text(chunk)
        返回 LLMResponse（同 chat_structured），含 content + tool_calls
        
        流式处理逻辑：
          1. DeepSeek (OpenAI 兼容): 原生 async generator，支持 tool_calls 流式传输
          2. GLM (ZhipuAI): 同步 blocking + asyncio.to_thread
        """
        target = model or self.model
        _t0 = time.time()  # 2026-10-23: 流式出口落账起点 (含 429 退避等待的墙钟)
        _prof0 = pp.route(target)
        # 429 退避后的重试不再重复领令牌 (见 _chat_impl 同处注释)
        if not _skip_rate_limit and not await self._rate_limiter.acquire(
                timeout=3.0, provider=_prof0.name if _prof0 else None):
            logger.warning(
                "%s 结构化调用限速排队超时 → fail-open 放行 (有效速率 %.1f RPM)",
                _prof0.display() if _prof0 else "?",
                self._rate_limiter.effective_rpm(_prof0.name if _prof0 else None))

        # ── tool 消息清理 — 累积式已见集合（对齐 deepseek sourceEventSeqs 思想）──
        # 2026-09-06 陷阱：原逻辑用"最近一次 assistant 的 tool_calls"集合，跨轮被覆盖：
        #   第1轮工具A → 第2轮 assistant 带工具B → 集合={B} → 第1轮的A消息被误判孤儿删除
        #   → agent 看不到自己 write_file 的结果 → 写了又写空转循环。
        # 修正：已见集合只增不减（跨 assistant 累积）。只要调用历史上出现过 id，就不删。
        # 真孤儿（LLM 幻觉 id）仍会被清理（API 400 防护保留）。
        try:
            _cleaned = []
            _seen_tool_ids: set = set()
            for _m in messages:
                if _m["role"] == "assistant":
                    _tc = _m.get("tool_calls", [])
                    for _tc_ in _tc:
                        if isinstance(_tc_, dict) and _tc_.get("id"):
                            _seen_tool_ids.add(_tc_["id"])
                    _cleaned.append(_m)
                elif _m["role"] == "tool":
                    _tid = _m.get("tool_call_id", "")
                    if _tid and _tid not in _seen_tool_ids:
                        continue  # 真孤儿才删
                    _cleaned.append(_m)
                else:
                    _cleaned.append(_m)
            messages = _cleaned
        except Exception:
            pass

        # 档案驱动选流式 client/model: 命中已配置档案 → 该档案; 未命中
        # (测试宇宙清空 key) → legacy openrouter_client 回退 (test_tool_cleanup 注入 mock 走这里)。\
        client, s_model, _profile, reasoning_fb = self._resolve_stream_client(target)
        if _profile is not None and not await asyncio.to_thread(_profile.ensure_ready):
            logger.warning("%s 未就绪 (拉起失败或超时), 继续调用走失败兜底", _profile.display())
        if client:
            # P1: 消息预处理
            messages = _profile.prepare_messages(messages) if _profile else messages
            # P1: fixed_temperature 覆盖
            # 支持三种状态: None(用caller值) / float(固定值) / OMIT_TEMPERATURE(不发送)
            _effective_temp = temperature  # 默认用 caller 传入值
            if _profile and _profile.fixed_temperature is not None:
                if _profile.fixed_temperature is OMIT_TEMPERATURE:
                    _effective_temp = OMIT_TEMPERATURE  # 标记为省略
                else:
                    _effective_temp = _profile.fixed_temperature
            try:
                # P1: 请求体扩展
                _extra_body = (_profile.build_extra_body(session_id=None)
                               if _profile else {})
                _kwargs_extras_top, _kwargs_extras_body = (
                    _profile.build_api_kwargs_extras(model=s_model)
                    if _profile else ({}, {}))
                _payload = dict(model=s_model, messages=messages,
                                max_tokens=max_tokens,
                                stream=True, stream_options={"include_usage": True},
                                **_kwargs_extras_top)
                if _effective_temp is not OMIT_TEMPERATURE:
                    _payload["temperature"] = _effective_temp
                _merged_body = {**_extra_body, **_kwargs_extras_body}
                if _merged_body:
                    _payload["extra_body"] = _merged_body
                payload = _payload
                if tools:
                    payload["tools"] = tools
                    payload["tool_choice"] = "auto"
                _label = _profile.display() if _profile else "Legacy"
                logger.info("LLM → %s(stream) (model=%s, tools=%s)", _label, s_model, bool(tools))
                # C (2026-10-20): 在飞闸 — 流式占槽到聚合结束 (provider 压力在产出期间)
                async with provider_inflight(
                        _profile.name if _profile else None,
                        timeout=_provider_queue_timeout()):
                    response = await asyncio.wait_for(
                        client.chat.completions.create(**payload),
                        timeout=120,
                    )
                    full_content, tool_calls, finish_reason, stream_usage = await self._accumulate_stream(
                        response, on_text=on_text, reasoning_fallback=reasoning_fb)
                self._consecutive_failures = 0
                try:
                    self._rate_limiter.note_ok(_profile.name if _profile else None)
                except Exception:
                    pass
                logger.info("LLM %s(stream)返回: content_len=%d tool_calls=%s finish=%s",
                            _label, len(full_content), bool(tool_calls), finish_reason)
                # P3-遗留1: 流式 usage 回填 (stream_options={"include_usage": True})
                try:
                    if stream_usage is not None:
                        resp = LLMResponse(content=full_content, tool_calls=tool_calls or None,
                                           truncated=(finish_reason == 'length'),
                                           usage=TokenUsage(
                                               prompt_tokens=getattr(stream_usage, 'prompt_tokens', 0) or 0,
                                               completion_tokens=getattr(stream_usage, 'completion_tokens', 0) or 0,
                                               total_tokens=getattr(stream_usage, 'total_tokens', 0) or 0,
                                               model=s_model,
                                               timestamp=time.time(),
                                           ))
                        self._record_usage(resp)
                    else:
                        resp = LLMResponse(content=full_content, tool_calls=tool_calls or None,
                                           truncated=(finish_reason == 'length'))
                except Exception:
                    resp = LLMResponse(content=full_content, tool_calls=tool_calls or None,
                                       truncated=(finish_reason == 'length'))
                # 缓存存储 (对齐非流式路径 _cache_store)
                # 2026-11-13: 旧代码用未定义的 `_cache_key` → 整段被 except 吞掉,
                # 流式路径的缓存**从来没写进去过** (静默失效)。
                try:
                    _cache_key = hashlib.sha256(
                        json.dumps({"m": messages, "t": temperature,
                                    "tok": max_tokens, "mod": s_model,
                                    "tools": False},
                                   sort_keys=True, default=str).encode()
                    ).hexdigest()[:16]
                    self._resp_cache[_cache_key] = (resp, time.time())
                except Exception:
                    pass
                log_llm_call("ok", s_model, time.time() - _t0, extra="stream")
                return resp
            except asyncio.CancelledError:
                raise
            except Exception as e:
                err_msg = str(e)
                # 2026-10-03: 429 流式路径与非流式对齐 — 独立连击计数 + 退避 + 故障转移。
                # 旧 bug: 流式 429 直接 _consecutive_failures=0 重置, 与非流式
                # _rate_429_streak 累加语义割裂 → 同一请求链交替走非流式/流式时
                # 连击 "1→2→1" 横跳, 且流式路径从不启动跨提供商故障转移。
                if is_rate_limit(e, err_msg):
                    self._rate_429_streak += 1
                    _bk = _429_backoff_seconds(e, self._rate_429_streak)
                    logger.warning("%s 流式 429 限流 (连击=%d) → 冷却 %.0fs 让其他调用方让路, 先试切备用模型; 无备用则交上层重试 (链内最多等 %.0fs)",
                                   _label, self._rate_429_streak, _bk,
                                   _llm_429_retry_max_backoff())
                    # 4b: 流式路径 legacy 兜底无档案 → None 通配戳 (堵全员,
                    # 与旧行为一致); 有档案只堵自己
                    _cd_was_active = global_429_cooldown_until(
                        _profile.name if _profile else None) > time.time()
                    set_global_429_cooldown(
                        _bk, provider=_profile.name if _profile else None)
                    if not _cd_was_active:
                        try:
                            self._rate_limiter.note_429(
                                _profile.name if _profile else None)
                        except Exception:
                            pass
                    # 心跳 (2026-10-20): 流式路径同步口径 — 窗口内零成功 → 不再退避硬等
                    _hb = _ph.HEARTBEAT.state(_profile.name if _profile else None)
                    if (self._rate_429_streak >= _llm_429_failover_threshold()
                            or _hb["stalled"]):
                        _fo = await self._try_failover_429(
                            exclude=_profile, messages=messages,
                            temperature=_effective_temp, max_tokens=max_tokens,
                            tools=tools,
                            kwargs_extras_top=_kwargs_extras_top,
                            extra_body=_kwargs_extras_body,
                        )
                        if _fo is not None:
                            return _fo
                    # C2: 429 throttle 事件 (流式路径) — 纯旁路, 全吞异常
                    try:
                        from core.multi_agent_v2.agents.subagent.events import emit as _ev_emit, EventKind as _ev_kind
                        _ev_emit(_ev_kind.THROTTLE, "main", "", "", provider=_label, backoff_s=_bk, streak=self._rate_429_streak)
                    except Exception:
                        pass
                    if _hb["stalled"]:
                        self._note_429_stall(
                            _profile.name if _profile else None, _label, _hb)
                    else:
                        # 2026-10-20 修: 流式路径同样"退避完真重试" (旧实现睡完
                        # 直接掉到函数尾部 `[LLM_MOCK] 流式调用失败`)。
                        if (_retry < _llm_429_retry_max()
                                and _bk <= _llm_429_retry_max_backoff()):
                            await _429_sleep(_bk)
                            logger.warning("%s 429 退避结束 → 重试本次流式请求 (%d/%d)",
                                           _label, _retry + 1, _llm_429_retry_max())
                            return await self.chat_structured_stream(
                                messages, temperature=temperature,
                                max_tokens=max_tokens, model=model, tools=tools,
                                on_text=on_text, _retry=_retry + 1,
                                _skip_rate_limit=True)
                else:
                    logger.error("%s 流式调用异常: %s", _label, e)

        # GLM / 旧 OpenRouter-直连流式 — [已关闭]
        # 现在由档案驱动: 加提供商 = provider_profiles.py 加一个 register_provider(),
        # 流式 client/model/思考兜底全部走档案字段 (_resolve_stream_client + _accumulate_stream),
        # 本方法不再写平行 if 块。

        # 非 429 异常才计系统失败; 429 走 _rate_429_streak (上面已处理)。
        self._consecutive_failures += 1
        # XIAOLEI_LLM_FORBID_MOCK=1 → 流式也抛真实错误 (对标非流式 + hermes)
        if _llm_429_forbid_mock():
            # 只有这条出口是真异常 (不兜 mock), 落 exception 账
            log_llm_call("exception", target, time.time() - _t0, extra="stream:exhausted")
            raise RuntimeError(
                f"LLM 流式后端 [{self.backend_name}] 全链耗尽且 FORBID_MOCK 开启: "
                f"consecutive_failures={self._consecutive_failures}, "
                f"429_streak={self._rate_429_streak}"
            )
        # 修复 #295: 同上，流式失败占位响应补 is_mock 标记
        # P2 (2026-10-27 治可观测缺口): 流式 mock 兜底原本不写账本 — 15:18-15:32
        # 事故"全 provider 挂"在延迟账本里完全隐身 (非流式路径 1651 行有 log_llm_call
        # ("mock",...), 流式路径这里漏了)。补 all_backends_unavailable 记录, 让
        # 心跳队列 (provider_health) 能看到"全挂", 事后能区分"欠费"vs"真挂"。
        # 注意: 与 forbid_mock 分支二选一 (一次调用只落一条账, 不双记 exception)。
        # 延迟记 0.0 对齐非流式 mock 口径 — 兜底不是真实响应, 不该进 p95。
        log_llm_call(
            "all_backends_unavailable", target, 0.0,
            extra=(f"stream:consecutive_failures={self._consecutive_failures} "
                   f"429_streak={self._rate_429_streak}"),
        )
        return LLMResponse(content="[LLM_MOCK] 流式调用失败", is_mock=True)

    def is_available(self) -> bool:
        if self._consecutive_failures >= self._max_consecutive_failures:
            logger.warning(f"LLM 连续 {self._consecutive_failures} 次调用失败，标记为不可用")
            return False
        # 档案驱动: 任一档案的运行时客户端属性存在即可用。
        # 旧实现只认 openrouter_client → 纯 DeepSeek/OpenRouter 配置被误判不可用 (潜在缺陷)。
        # client_attr 即 legacy 属性名 (openrouter_client/deepseek_client/...),
        # 手工注入 mock 的场景同样命中 (agnes.client_attr = openrouter_client)。
        for p in pp.list_profiles():
            if p.client_attr and getattr(self, p.client_attr, None):
                return True
        return False

    def _generate_fallback_response(self, messages) -> str:
        for msg in reversed(messages):
            if msg.get("role") == "user":
                return f"已收到请求：{msg.get('content', '')[:50]}... 系统正在处理。"
        return "您好！系统已就绪。"


# ============================================================
# LLMRouter — GLMBackend 门面（旧接口兼容）
# ============================================================

class LLMRouter:
    """LLM 路由器 — 兼容旧接口，底层委托 GLMBackend"""

    def __init__(self):
        self.backend = GLMBackend()

    async def chat(self, messages, temperature=0.7, max_tokens=4096,
                   model=None, tools=None) -> str:
        return await self.backend.chat(messages, temperature=temperature,
                                       max_tokens=max_tokens, model=model, tools=tools)

    async def chat_stream_compat(self, messages, temperature=0.7, max_tokens=4096,
                                 model=None, tools=None, on_text=None) -> str:
        """流式调用但返回与 chat() 完全相同的字符串格式（drop-in 替换）。

        ponytail: 流式下 token 逐个流出、连接持续活跃，长内容生成不会被
        请求级超时中途杀死（对齐 deepseek-harness：无请求级 timeout）。
        """
        _cs_t0 = time.time()  # 修⑤: 流式出口延迟起点 (供慢熔断 note_success)
        # 性能优化: 流式路径不可靠的提供商强制非流式 — 改读档案 force_non_stream 字段。
        # 旧实现用模型名 startswith("deepseek")/"agnes" 字符串嗅探, 把"经 OpenRouter
        # 调用的 deepseek 模型"误判成"DeepSeek 原生提供商"。现在按档案路由: 只有真正
        # 路由到 deepseek/agnes 档案 (force_non_stream=True) 才强制非流式; 经 OpenRouter
        # 的 deepseek 模型走 openrouter 档案 (force_non_stream=False) 正常流式。
        _target = model or self.get_model()
        _profile = pp.route(_target)
        # T4 灰度: AGNES_FORCE_NON_STREAM=0 时即使档案标 force_non_stream 也走流式
        # (看门狗兜底卡死; 默认 "1" 保持原非流式行为, 零行为变化)
        _force_non = bool(_profile is not None and _profile.force_non_stream
                          and os.environ.get("AGNES_FORCE_NON_STREAM", "1") == "1")
        if _force_non:
            resp = await self.chat_structured(
                messages, temperature=temperature, max_tokens=max_tokens,
                model=model, tools=tools,
            )
        else:
            resp = await self.chat_structured_stream(
                messages, temperature=temperature, max_tokens=max_tokens,
                model=model, tools=tools, on_text=on_text,
            )
        if resp.tool_calls or resp.reasoning_content:
            d = {"role": "assistant", "content": resp.content}
            if resp.tool_calls:
                d["tool_calls"] = resp.tool_calls
            if resp.reasoning_content:
                d["reasoning_content"] = resp.reasoning_content
            # P3-遗留1: ctx.last_usage 回填需 JSON 顶层 usage
            if resp.usage is not None:
                d["usage"] = {
                    "prompt_tokens": resp.usage.prompt_tokens,
                    "completion_tokens": resp.usage.completion_tokens,
                    "model": resp.usage.model,
                }
            out = _StreamReply(json.dumps({"choices": [{"message": d}]}, ensure_ascii=False))
        else:
            # 纯文本分支也需顶层 usage（向后兼容：外层包 choices 用统一结构）
            if resp.usage is not None:
                d = {"role": "assistant", "content": resp.content or "",
                     "usage": {
                         "prompt_tokens": resp.usage.prompt_tokens,
                         "completion_tokens": resp.usage.completion_tokens,
                         "model": resp.usage.model,
                     }}
                out = _StreamReply(json.dumps({"choices": [{"message": d}]}, ensure_ascii=False))
            else:
                out = _StreamReply(resp.content or "")
        out.truncated = resp.truncated
        # 2026-10-19: is_mock 透传 (占位响应标记, 上层据此走"服务暂不可用"分支,
        # 而不是把 "[LLM_MOCK] ..." 当有效回答继续解析/交付)。
        out.is_mock = bool(getattr(resp, "is_mock", False))
        # 心跳 (2026-10-20): 流式出口原本不落 llm_latency, 心跳看不到主线成功
        # → 会误判"排队不动" (主线走的正是这条路)。非流式分支由 _chat_impl 自己记, 不重复。
        if not _force_non:
            try:
                _stream_lat = time.time() - _cs_t0
                if out.is_mock:
                    _ph.HEARTBEAT.note_failure(_provider_name_of(model or _target))
                else:
                    # 修⑤ (2026-11-04): 流式成功传延迟, 供慢熔断 p95 窗口判定
                    _ph.HEARTBEAT.note_success(
                        _provider_name_of(model or _target),
                        latency_s=_stream_lat,
                    )
            except Exception:
                pass
        return out

    async def chat_structured(self, messages, temperature=0.7, max_tokens=4096,
                              model=None, tools=None) -> LLMResponse:
        return await self.backend.chat_structured(messages, temperature=temperature,
                                                  max_tokens=max_tokens, model=model, tools=tools)

    async def simple_chat(self, user_message: str, system_prompt=None,
                          temperature=0.7, max_tokens=None) -> str:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_message})
        kwargs = {"temperature": temperature}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        return await self.backend.chat(messages, **kwargs)

    async def chat_stream(self, messages, temperature=0.7, max_tokens=4096,
                          model=None) -> AsyncIterator[str]:
        # FIFO 队列 (2026-10-20): 流式也排队 — 槽位占到流读完为止
        # (流式的 provider 压力在产出期间, 不是"发出去就完")。
        async with _ph.provider_queue_slot(
                _provider_name_of(model or getattr(self.backend, "model", None))):
            async for chunk in self.backend.chat_stream(messages, temperature, max_tokens, model):
                yield chunk

    async def chat_structured_stream(self, messages, temperature=0.7, max_tokens=4096,
                                      model=None, tools=None, on_text=None) -> LLMResponse:
        """流式工具调用（路由层代理）"""
        async with _ph.provider_queue_slot(
                _provider_name_of(model or getattr(self.backend, "model", None))):
            return await self.backend.chat_structured_stream(
                messages, temperature=temperature, max_tokens=max_tokens,
                model=model, tools=tools, on_text=on_text,
            )

    def is_available(self) -> bool:
        return self.backend.is_available()

    def switch_model(self, model: str) -> bool:
        return self.backend.switch_model(model)

    def get_model(self) -> str:
        return self.backend.get_model()

    def get_token_stats(self) -> Dict[str, Any]:
        return self.backend.get_token_stats()


# ============================================================
# 全局单例
# ============================================================

_router_instance: Optional[LLMRouter] = None
_router_lock = threading.Lock()


def get_llm_router() -> LLMRouter:
    global _router_instance
    if _router_instance is None:
        with _router_lock:
            if _router_instance is None:
                _router_instance = LLMRouter()
    return _router_instance


def get_llm_backend() -> "GLMBackend":
    """P0-2: 共享 GLMBackend 单例 (经 LLMRouter 唯一实例的 backend).

    3 处直接 `GLMBackend()` 实例化 (cli/agent_tools / web_app/engine /
    core/tools/text_matcher) 各带独立 RateLimiter (各 300 RPM) → 聚合上限被放大,
    是 429 惊群根因之一。改走此单例, 全进程共享同一 RateLimiter + 全局 429 冷却窗口。
    """
    return get_llm_router().backend
