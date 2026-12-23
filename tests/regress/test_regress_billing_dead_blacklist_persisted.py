"""守卫: 402 欠费黑名单**跨进程持久化**（2026-10-30，单后端现场）。

## 现场

用户问"到底是限流还是我们改坏了"。实测两条独立证据:

```
DeepSeek  → HTTP 402 {"error":{"message":"Insufficient Balance ..."}}
Agnes     → HTTP 429 RateLimitError ×3
```

`provider_health`/`_billing_dead_*` 的欠费黑名单是**纯内存**的（`_billing_dead_names: Dict`），
所以每个新 CLI 进程都要**重新撞一次 402** 才知道 DeepSeek 欠费：

  - 每开一个新会话 → 一次多余的 402 请求
  - 启动瞬间的「可用后端」文案把 DeepSeek 算成可用 → 用户以为还有备用
  - 撞到 402 之前的那次失败还会打一行 `LLM API 不可用，连续失败=N`

## 修法

黑名单落盘 `STATE_DIR/provider_billing_dead.json`（默认开，`XIAOLEI_BILLING_DEAD_PERSIST=0` 关）：

  - `_billing_dead_record()` → 写盘
  - 进程内首次 `_billing_dead_stale()` → 懒加载（**带 TTL 过滤**，过期的脏数据不许复活）
  - 过期/`_billing_dead_reset_all()` → 清盘
  - 损坏的 JSON → 当空表，绝不让读盘失败打断 LLM 调用链

**这不是"修 402"** —— 402 是账务问题，代码改不了。它治的是"每个进程都要重新发现一次
欠费"的重复代价和误导性文案。
"""

import json
import time
from pathlib import Path

import pytest

from core.engine import llm_backend as lb


@pytest.fixture(autouse=True)
def _hermetic_state_dir(tmp_path, monkeypatch):
    """黑名单落盘到 tmp_path —— 绝不碰真实 ~/.xiaolei。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_BILLING_DEAD_PERSIST", raising=False)
    # 让模块重新走"首次加载"路径
    lb._billing_dead_names.clear()
    lb._billing_dead_loaded = False
    yield tmp_path
    lb._billing_dead_names.clear()
    lb._billing_dead_loaded = False


def _state_file(tmp_path: Path) -> Path:
    return tmp_path / "provider_billing_dead.json"


def _simulate_new_process():
    """模拟"新起了个 CLI 进程"：内存状态全丢，只剩磁盘。"""
    lb._billing_dead_names.clear()
    lb._billing_dead_loaded = False


class TestPersistRoundTrip:
    def test_record_writes_file(self, tmp_path):
        lb._billing_dead_record("deepseek")
        f = _state_file(tmp_path)
        assert f.exists(), "记录欠费后必须落盘"
        data = json.loads(f.read_text(encoding="utf-8"))
        assert "deepseek" in data

    def test_new_process_sees_dead_provider_without_reprobe(self, tmp_path):
        """核心断言：新进程**不用再撞一次 402** 就知道 DeepSeek 已死。"""
        lb._billing_dead_record("deepseek")
        _simulate_new_process()

        assert lb._billing_dead_stale("deepseek") is True, (
            "新进程应直接从磁盘读到欠费状态，不必重新发起请求"
        )
        assert lb._billing_dead_stale("agnes") is False

    def test_expired_entry_not_resurrected(self, tmp_path, monkeypatch):
        """磁盘上的过期记录**不许**复活（否则充值后永久禁用）。"""
        monkeypatch.setattr(lb, "_billing_dead_ttl", lambda: 3600.0)
        f = _state_file(tmp_path)
        f.write_text(
            json.dumps({"deepseek": time.time() - 10_000}),
            encoding="utf-8",
        )
        _simulate_new_process()

        assert lb._billing_dead_stale("deepseek") is False, (
            "超过 TTL 的记录必须当已过期处理"
        )

    def test_corrupt_file_is_tolerated(self, tmp_path):
        """损坏的 JSON → 空表，绝不抛（读盘失败不能打断 LLM 链）。"""
        _state_file(tmp_path).write_text("{not json", encoding="utf-8")
        _simulate_new_process()

        assert lb._billing_dead_stale("deepseek") is False

    def test_missing_file_is_tolerated(self, tmp_path):
        assert not _state_file(tmp_path).exists()
        assert lb._billing_dead_stale("deepseek") is False

    def test_reset_clears_disk(self, tmp_path):
        """`_billing_dead_reset_all()` 必须连盘一起清 —— 否则测试互相污染，
        用户充值后也没法用一次调用解禁。"""
        lb._billing_dead_record("deepseek")
        assert _state_file(tmp_path).exists()

        lb._billing_dead_reset_all()
        assert not _state_file(tmp_path).exists(), "reset 后磁盘状态必须清掉"

        _simulate_new_process()
        assert lb._billing_dead_stale("deepseek") is False

    def test_primary_success_does_not_clear_on_disk(self, tmp_path):
        """主档案成功不能把欠费记录清掉（2026-10-20 的老口径，跨进程也要守住）。"""
        lb._billing_dead_record("deepseek")
        lb._dead_fallback_reset()  # Agnes 成功的路径会调它

        _simulate_new_process()
        assert lb._billing_dead_stale("deepseek") is True, (
            "429 的短窗口可以被成功清零，402 的长窗口不行"
        )


class TestSwitchAndAvailability:
    def test_persist_can_be_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_BILLING_DEAD_PERSIST", "0")
        lb._billing_dead_record("deepseek")
        assert not _state_file(tmp_path).exists(), "关闭开关后不该落盘"
        # 内存态仍然生效
        assert lb._billing_dead_stale("deepseek") is True

    def test_availability_lists_use_persisted_state(self, tmp_path):
        """「可用后端」文案必须吃持久化状态 —— 否则新进程仍把 DeepSeek 算成可用。"""
        class _P:
            def __init__(self, name, display):
                self.name = name
                self._d = display

            def available(self):
                return True

            def display(self):
                return self._d

        profiles = [_P("agnes", "Agnes"), _P("deepseek", "DeepSeek")]
        lb._billing_dead_record("deepseek")
        _simulate_new_process()

        avail, debt, unavail = lb._provider_availability_lists(profiles)
        assert avail == ["Agnes"]
        assert debt == ["DeepSeek"], (
            f"DeepSeek 应被归到「欠费/配额不可用」而不是「可用」: {debt!r}"
        )
        assert unavail == []


class TestRealWorldShape:
    def test_matches_measured_incident(self, tmp_path):
        """回放 2026-10-30 现场：DeepSeek 402 + Agnes 429 → 只有 1 个可用后端。"""
        lb._billing_dead_record("deepseek")
        _simulate_new_process()

        class _P:
            def __init__(self, name, up):
                self.name = name
                self._up = up

            def available(self):
                return self._up

            def display(self):
                return self.name.capitalize()

        profiles = [_P("agnes", True), _P("deepseek", True), _P("glm", False)]
        avail, debt, unavail = lb._provider_availability_lists(profiles)
        assert avail == ["Agnes"], f"现场只有 Agnes 可用: {avail!r}"
        assert debt == ["Deepseek"]
        assert unavail == ["Glm"]
