"""B6 主 Agent 降「主席」（docs/TECH_SPEC_sharedbus_comm.md 板块 T6, 2026-11-05）

主 agent 保留的唯一目的 = **监管 + 回复用户**：不再当消息交换机/有损转述中继。
对等节点直接 query_peers / followup_task 互连；主 agent（主席）只在三处出场:

1. **verifier 证据门**（终局门禁, verify_claim 链路, 本模块不管）;
2. **回复用户**（子代理结果对用户不可见, 用户侧汇总出口仍是主 agent）;
3. **对等卡死时升级 LLM 仲裁**（本模块的 ``llm_arbitrate_stuck``）。

本模块职责（单一来源, 供 prompt 注入 + 测试断言）:
  - ``chair_duties()``        — 主席职责清单（含"不中继/不有损转述"边界声明）;
  - ``chair_mode()``          — 仲裁开关: env XIAOLEI_CHAIR_ARBITER ∈ {llm, off}（默认 llm）;
  - ``llm_arbitrate_stuck()`` — 卡死仲裁: LLM 优先 + 机械兜底, **永不抛**:
      - LLM 可用 → 喂事实（节点 label / exit_reason / 失败摘要 / 重派次数 / 在跑 peers）,
        要求回 JSON ``{"decision": ..., "reason": ...}``, decision ∈
        redispatch / interrupt_peer / skip_edge / continue;
      - LLM 不可用 / 解析失败 / 超时 → 机械兜底 decision=continue
        （不加新动作, 维持既有 failover 语义）, source="mechanical";
      - 开关 off → source="off", 同样 decision=continue（回滚路径）。
    hermetic 测试环境（无 LLM）走机械路径 → 编排行为零变化, 绿基线不动。

设计参照 ``subagent/spawn.py::_llm_handoff_v2``（LLM+机械兜底同型）:
``get_llm_router() → is_available() → asyncio.wait_for(router.chat([...])) →
re.search(r"\\{.*\\}") + json.loads → 失败回退。只喂事实, 不追加凭据类信息。

接线点（orchestrator._failover_retry 预算耗尽处）: 失败结果写
``ar.metadata["chair_arbitration"]``；仅当 **LLM 主动判 redispatch** 时加做
一次定向重派（机械/off 路径绝不加派 —— 保住旧行为）。
"""

from typing import Any, Dict, List, Optional

__all__ = [
    "DECISIONS",
    "chair_duties",
    "chair_mode",
    "llm_arbitrate_stuck",
]

# 仲裁决策枚举（LLM 只能在这四个里选, 越界一律落 continue）
DECISIONS = ("redispatch", "interrupt_peer", "skip_edge", "continue")

_DEFAULT_MODE = "llm"          # 默认开 LLM 仲裁; off = 回滚（全机械）
_DEFAULT_TIMEOUT = 20.0       # 仲裁 LLM 调用墙（与 _llm_handoff_v2 同量级）


def chair_mode() -> str:
    """仲裁模式: ``llm``（默认, LLM 优先 + 机械兜底）或 ``off``（关 LLM, 全机械）。

    读 env XIAOLEI_CHAIR_ARBITER, 大小写不敏感, 未识别值按默认 llm 处理
    （宁开勿关 —— 关闭是显式回滚动作, 不该被拼写错误触发）。
    """
    import os

    raw = os.environ.get("XIAOLEI_CHAIR_ARBITER", _DEFAULT_MODE).strip().lower()
    if raw in ("off", "0", "false"):
        return "off"
    return "llm"


def chair_duties() -> List[str]:
    """主 agent「主席」职责单一来源（prompt 注入 + 回归断言用）。

    前两条是**保留职责**（终局门禁 / 回复用户）；第三条是**卡死仲裁**；
    末段两条是**边界声明**（不中继 / 不有损转述 —— B6 删掉的东西,
    负向测试断言它出现在 prompt 里, 防止措辞复活）。
    """
    return [
        "verifier 证据门（终局门禁）: 交付声称'验证通过'必须有改动之后的验证器通过记录, "
        "主 agent 不替对等节点放行。",
        "回复用户: 子代理结果对用户不可见, 用户侧的唯一汇总出口仍是主 agent。",
        "对等卡死时升级 LLM 仲裁（chair.llm_arbitrate_stuck）: failover 预算耗尽仍失败才出场, "
        "平时不插手消息。",
        "不做消息交换机: 下游节点要上游成果 → 直接 query_peers / followup_task 对等直连, "
        "主 agent 不经手。",
        "不做有损转述中继: 上游成果不进主 agent 再压缩成摘要塞给下游 —— 保留可查询入口"
        "（操作账本 + SharedBus 知识键）, 下游自取全量。",
    ]


def _mechanical_verdict(stuck: Dict[str, Any], reason_note: str = "") -> Dict[str, str]:
    """机械兜底裁决: 一律 decision=continue（不加新动作）。

    为什么不机械判 redispatch: failover 预算耗尽本身就说明同 prompt 重派
    已试过 N 次无效, 再盲加一次只会烧 429 退避窗口; 加动作的权限只留给
    LLM（它能看全局判断"换 prompt / 掐 peer / 跳过边"）。
    """
    note = f"（{reason_note}）" if reason_note else ""
    return {
        "decision": "continue",
        "reason": (
            f"机械兜底: LLM 仲裁不可用{note} — 维持既有 failover 语义, "
            "不加新动作, 由 DAG 判定层消费失败结果。"
        ),
        "source": "mechanical",
    }


def _build_arbitration_prompt(stuck: Dict[str, Any]) -> List[str]:
    """仲裁 prompt: 只喂事实（label / 终态 / 失败摘要 / 重派次数 / 在跑 peers）。"""
    peers = stuck.get("peers") or []
    blocks = [
        "你是多 Agent 编排的主席（只监管, 不平时代转）。以下节点在 failover 预算耗尽后仍卡死, "
        "请给出**下一步处置决策**。\n"
        "可选 decision（只能四选一）:\n"
        "  redispatch     — 用不同指令重派该节点一次（同 prompt 重派已试过且无效时才用）;\n"
        "  interrupt_peer — 先软打断某个在跑的 peer（它阻塞了本节点/它自身跑偏）;\n"
        "  skip_edge      — 本节点结果缺失可接受, 建议下游跳过依赖边继续;\n"
        "  continue       — 维持现状, 不再加动作（拿不准就选这个, 保守优先）。\n"
        "只回一个 JSON 对象: {\"decision\": <四选一>, \"reason\": \"<一句话, 引上面给的事实>\"}",
        f"卡死节点: {stuck.get('label') or '?'} (exit_reason={stuck.get('exit_reason') or '?'})",
        f"最近失败摘要: {str(stuck.get('error') or '未知')[:200]}",
        f"已重派次数: {stuck.get('attempts', 0)}（failover 预算已耗尽）",
        f"在跑 peers: {', '.join(str(p) for p in peers) or '无'}",
    ]
    return blocks


async def llm_arbitrate_stuck(
    stuck: Dict[str, Any],
    router: Optional[Any] = None,
    timeout: float = _DEFAULT_TIMEOUT,
) -> Dict[str, str]:
    """B6 卡死仲裁: LLM 优先, 不可用/失败一律机械兜底。永不抛。

    Args:
        stuck: 卡死事实 dict —— 可含 label / exit_reason / error /
            attempts / peers（缺失字段安全缺省, 全部只喂事实不喂凭据）。
        router: LLM router 注入点（缺省取 get_llm_router(); 测试可注入假 router）。
        timeout: LLM 调用墙（秒）。

    Returns:
        {"decision": 四选一, "reason": str, "source": "llm" | "mechanical" | "off"}
    """
    import asyncio
    import json
    import re

    stuck = stuck or {}
    if chair_mode() == "off":
        _off = _mechanical_verdict(stuck, "XIAOLEI_CHAIR_ARBITER=off")
        _off["source"] = "off"  # 显式回滚路径与「LLM 碰巧不可用」区分开
        return _off

    if router is None:
        try:
            from core.engine.llm_backend import get_llm_router
            router = get_llm_router()
        except Exception:
            return _mechanical_verdict(stuck)
    if router is None or not router.is_available():
        return _mechanical_verdict(stuck)

    try:
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": "\n".join(_build_arbitration_prompt(stuck))}],
                temperature=0,
                max_tokens=300,
            ),
            timeout=timeout,
        )
        raw = str(resp).strip() if resp else ""
        if not raw:
            return _mechanical_verdict(stuck, "LLM 空回复")
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        data = json.loads(m.group(0) if m else raw)
        if not isinstance(data, dict):
            return _mechanical_verdict(stuck, "LLM 回复非 JSON 对象")
        decision = str(data.get("decision") or "").strip()
        if decision not in DECISIONS:
            return _mechanical_verdict(stuck, f"LLM 决策越界: {decision!r}")
        reason = str(data.get("reason") or "").strip()[:200] or "LLM 未给理由"
        return {"decision": decision, "reason": reason, "source": "llm"}
    except Exception:
        return _mechanical_verdict(stuck, "LLM 调用/解析异常")
