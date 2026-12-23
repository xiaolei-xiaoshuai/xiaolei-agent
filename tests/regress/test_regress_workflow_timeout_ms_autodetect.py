"""回归守卫: workflow 脚本里的 timeout 毫秒写法必须识别 (2026-11-02 cli.py 实跑)。

## 现场 (run 1793622187, `~/Desktop/_last_workflow.js`）

```
() => agent(`...`, { label: "cli_probe_readme", timeout: 120000 }),
...
return await agent(`...`, { label: "confirm_done", isFinal: true, timeout: 10000 })
```

LLM 按**毫秒**思维写 `120000` / `10000`，而引擎按**秒**读，且只有下限钳制
（`min_agent_timeout`，默认 300s）：

- `120000` 秒 ≈ 33 小时 → 实际等于「没有超时」；
- `10000` 秒 ≈ 2.7 小时 → 同上。

这次没炸只是因为 stall 看门狗（900s 无产出判挂死）在兜底，脚本作者写的墙形同虚设。

## 修法

`_normalize_agent_timeout(raw, default)` 单一来源：

1. 毫秒识别：`>= 10000` 且能被 1000 整除 → 除以 1000（`120000`→120s）；
2. 下限钳制：低于 `min_agent_timeout()` → 抬到下限（原有行为，不丢）；
3. `XIAOLEI_WF_TIMEOUT_MS=0` 关闭毫秒识别（回滚路径，值为「秒」时照旧）。

单节点 `agent()` 与 `batch_agents` 两条路径都走它。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.workflow.js_workflow import (  # noqa: E402
    _apply_agent_timeout,
    _normalize_agent_timeout,
)


def test_milliseconds_are_converted_to_seconds(monkeypatch):
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")  # 关掉钳制, 只看换算
    assert _normalize_agent_timeout(120000, 600) == 120.0
    assert _normalize_agent_timeout(300000, 600) == 300.0
    assert _normalize_agent_timeout(7200000, 600) == 7200.0


def test_plain_seconds_are_left_alone(monkeypatch):
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    # 3600s 是合法的 1 小时间, 不是 3.6s
    assert _normalize_agent_timeout(3600, 600) == 3600.0
    assert _normalize_agent_timeout(600, 600) == 600.0
    assert _normalize_agent_timeout(180, 600) == 180.0


def test_lower_bound_still_applies(monkeypatch):
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "300")
    assert _normalize_agent_timeout(10000, 600) == 300.0   # 10000ms = 10s → 钳到 300s
    assert _normalize_agent_timeout(120000, 600) == 300.0  # 120000ms = 120s → 钳到 300s


def test_garbage_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    assert _normalize_agent_timeout(None, 600) == 600.0
    assert _normalize_agent_timeout("abc", 600) == 600.0


def test_millisecond_detection_can_be_disabled(monkeypatch):
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    monkeypatch.setenv("XIAOLEI_WF_TIMEOUT_MS", "0")
    assert _normalize_agent_timeout(120000, 600) == 120000.0


def test_apply_agent_timeout_rewrites_opts(monkeypatch):
    """接在 agent 消息处理上的真实入口 (单一来源, 别在 handler 里再手写一遍)。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    opts = {"label": "cli_probe_calc", "timeout": 120000}
    _apply_agent_timeout(opts, default=600)
    assert opts["timeout"] == 120.0

    opts2 = {"label": "no_timeout"}
    _apply_agent_timeout(opts2, default=600)
    assert opts2["timeout"] == 600.0
