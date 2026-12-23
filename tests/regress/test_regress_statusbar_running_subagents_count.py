"""回归守卫 — 底栏「还有 N 个在跑」计数 (2026-11-04, 用户拍板「中档」)。

背景 (用户现场「多 agent 弹窗排队」):
    聚焦窗口 (L2) 独占日志区时, 其它并行子代理全不可见 —— 用户连"还有几个在跑"
    都不知道。中档补信息: 窗口开着时底栏多一段 `⛨ 看 X │ 3 个在跑`, 告诉用户
    还有几个子代理在背后跑 (配轻档的 `[`/`]` 键, 切过去看)。

中档修法 (`cli/tui_chrome.py`):
    `ChromeInfo.sub_running` 计数字段, 由 `ChromeCollector._sub_running()` 每 tick
    从 `ev.get_event_bus()` 的 bus.agents() 快照数 running 卡 (纯内存, 排除正在
    看的 sid), 渲染侧 `status_lines` 只读快照 (TUI 渲染红线: 不查库/不读盘/不 subprocess)。

本守卫锁 7 件事:
  1. `running_sub_count` 只数 running 态 (done/error/cancelled 不算「在跑」);
  2. `running_sub_count` 排除正在看的 sid (自己不算「还有」);
  3. `running_sub_count` 对脏卡/None 不抛 (纯函数, 渲染路径必须稳);
  4. `ChromeCollector._sub_running()` 读 bus 快照 + 排除 cli.view_focus 的 sid;
  5. `ChromeInfo` 默认 `sub_running=0` (老调用方不传也兼容, 渲染侧 0 = 不显示);
  6. `status_lines`: view 非空且 sub_running>0 → 底栏多出「N 个在跑」段;
  7. `status_lines`: sub_running=0 或 view 空 → 不显示计数段 (不占位)。
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cli.tui_chrome import ChromeCollector, ChromeInfo, running_sub_count, status_lines
from tests.regress.test_regress_subagent_view_focus import FakeBus


# ── 纯函数 running_sub_count ─────────────────────────────────────────────────

def _cards(states):
    return [{"sid": f"s{i}", "state": st} for i, st in enumerate(states)]


def test_running_sub_count_counts_running_only():
    assert running_sub_count(_cards(["running", "done", "error", "running"])) == 2
    assert running_sub_count(_cards(["done", "error", "cancelled"])) == 0
    assert running_sub_count([]) == 0
    assert running_sub_count(None) == 0


def test_running_sub_count_excludes_viewed_sid():
    cards = _cards(["running", "running", "done"])
    # 正在看 s0 → 只剩 s1 算「还有」
    assert running_sub_count(cards, "s0") == 1
    # 正在看的 sid 不在表里 (已摘) → 全数
    assert running_sub_count(cards, "gone") == 2


def test_running_sub_count_robust_to_bad_cards():
    assert running_sub_count([None, {"state": "running"}, {"state": "done"}]) == 1
    assert running_sub_count([{"sid": 1}]) == 0, "缺 state 字段按非 running 处理, 不抛"


# ── 采集器 _sub_running (读 bus 快照 + 排除正在看的) ────────────────────────

class _ChromeCli:
    def __init__(self, view_focus=None):
        self.session_id = ""
        self.view_focus = view_focus


def test_collector_sub_running_reads_bus_and_excludes_viewed(monkeypatch):
    from core.multi_agent_v2.agents.subagent import events as ev
    bus = FakeBus()
    bus.card("s1", state="running")
    bus.card("s2", state="running")
    bus.card("s3", state="done")
    monkeypatch.setattr(ev, "get_event_bus", lambda: bus)

    collector = ChromeCollector(_ChromeCli(view_focus={"sid": "s1"}))
    assert collector._sub_running() == 1, "排除正在看的 s1, 只剩 s2 在跑"

    # 没开窗 (view_focus=None) → 全数
    collector2 = ChromeCollector(_ChromeCli())
    assert collector2._sub_running() == 2


# ── 渲染侧 status_lines ──────────────────────────────────────────────────────

def _line1_text(info, width=400):
    lines = status_lines(width, info)
    return " ".join(t for _, t in lines[0] if isinstance(t, str))


def test_status_lines_shows_running_count_when_viewing():
    info = ChromeInfo(view="⛨ 看 分析models", sub_running=3)
    assert "3 个在跑" in _line1_text(info), "view 非空且 sub_running>0 必须多出计数段"


def test_chromeinfo_default_sub_running_zero():
    assert ChromeInfo().sub_running == 0, "默认值 0 (老调用方不传也兼容)"


def test_status_lines_hides_count_when_zero_or_no_view():
    info_zero = ChromeInfo(view="⛨ 看 分析models", sub_running=0)
    assert "个在跑" not in _line1_text(info_zero), "0 个在跑不占位"
    info_noview = ChromeInfo(view="", sub_running=3)
    assert "个在跑" not in _line1_text(info_noview), "没开窗不显示计数段"
