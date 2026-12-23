"""回归守卫: 429 退避耗尽时日志不许说「LLM API 不可用，连续失败=0」(2026-11-02 实跑)。

## 现场 (cli.py `/orchestrate 2 ...`, 20:20 那两条）

```
2026-11-02 20:20:47,789 | WARNING | LLM API 不可用，连续失败=0 backend=Agnes (可用后端: Agnes; 缺凭据未启用: Ternary-Bonsai(本地fork), GLM, OpenRouter; 欠费/配额不可用: DeepSeek)
```

三处矛盾：

1. 说「不可用」，但同一行的「可用后端」列表第一个就是 Agnes —— 它只是在限流；
2. 「连续失败=0」—— 429 走的是独立连击计数（`_rate_429_streak`），
   系统失败计数确实没涨，于是数字自相矛盾；
3. 排查的人会去查欠费/凭据，真实原因是 429 退避 + 故障转移都用尽了。

## 修法

日志文案按「是不是 429 路径」分流（`_unavailable_log_line`，单一来源可测）：

- 429：`LLM 本轮被限流：Agnes 的 429 退避与故障转移已用尽（429 连击=N）→ 返回占位兜底 ...`
- 其它：保持原「LLM API 不可用，连续失败=N ...」文案（旧守卫依赖它）。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.engine.llm_backend import _unavailable_log_line  # noqa: E402


def _line(was_429, streak=3, consecutive=0):
    return _unavailable_log_line(
        was_429=was_429,
        consecutive_failures=consecutive,
        rate_429_streak=streak,
        backend="Agnes",
        available=["Agnes"],
        unavail=["GLM", "OpenRouter"],
        debt=["DeepSeek"],
        stalled=[],
    )


def test_429_exhausted_message_says_rate_limited_not_unavailable():
    line = _line(True)
    assert "限流" in line, line
    assert "连续失败=0" not in line, f"429 不算系统失败, 不许打「连续失败=0」: {line}"
    assert "429 连击=3" in line, line
    assert "Agnes" in line and "DeepSeek" in line, line


def test_non_429_message_keeps_old_wording():
    line = _line(False, consecutive=2)
    assert "LLM API 不可用" in line, line
    assert "连续失败=2" in line, line
    assert "backend=Agnes" in line, line


def test_stalled_providers_still_reported():
    line = _unavailable_log_line(
        was_429=False, consecutive_failures=1, rate_429_streak=0,
        backend="Agnes", available=["Agnes"], debt=[], unavail=[],
        stalled=["Agnes"],
    )
    assert "限流排队不动" in line, line
