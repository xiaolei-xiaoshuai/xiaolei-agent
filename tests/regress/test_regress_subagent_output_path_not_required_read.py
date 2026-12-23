"""守卫: task 里被指定为**输出/交付目标**的路径，不得成为"必读文件"（2026-10-31 真实会话）。

## 现场（`~/.xiaolei/subagent_sessions/05e7ee0fe8df.json`）

```
state   : error
error   : 读取不完整: task 要求读取 1 个文件，未读 1 个 (/Users/Admin/Desktop/八数码游戏.html)
phase   : wrapping          rounds_done: 2   steps_done: 2
files_touched_split = {"did_read": [], "did_write": ["/Users/Admin/Desktop/八数码游戏.html"]}
```

子代理 69s 就结束了（**不是** 300s 超时），交付物**已经写出来了**，却被判失败。

task 第一行是：

```
1. 输出文件路径：/Users/Admin/Desktop/八数码游戏.html
```

## 根因（两条通道的语义错位）

1. 正则通道 `_extract_expected_reads()` 返回 `[]` —— 它只认"读取/分析/查看"关键词行，
   这一行是**输出**路径，不该进读清单（这里它是对的）。
2. LLM 增强通道 `_llm_extract_expected_files()` 把同一行也列进了 `read`（"路径"二字
   让它难以区分读/写），于是 `_partition_llm_reads()` 拿 `_task_names_path()` 判断
   "task 文本里点名了这个 basename" → **升级成硬性读清单**。
3. `_missing_reads_from()` 找不到读证据（只有 write_file）→ `fail` → `success=False`
   → `session.state="error"`，**已落盘的交付物被报成失败**，主代理只能自己重做一遍。

## 修法

"这个路径是不是产出物"要有**单一来源**判定：`_task_write_targets(task_text)`。
任务用写入/输出/交付动词点名过的路径，永远不进硬性读清单（正则通道 + LLM 通道 +
收尾门禁最后一道过滤，三处共用）。

**这不动门的真用途**：16 份报告只读 1 份那种"task 明确列了读清单却没读"仍然驳回
（见本文件 `TestGenuineReadListStillEnforced` 的负向对照）。
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.multi_agent_v2.agents.subagent.spawn import (  # noqa: E402
    _drop_write_targets,
    _extract_expected_reads,
    _missing_reads_from,
    _partition_llm_reads,
    _read_coverage_verdict,
    _task_write_targets,
)


# 真实会话前几行（`05e7ee0fe8df`，做了等义缩写，保留"输出文件路径"这一行的原貌）
REAL_TASK = """任务：在用户桌面写一个八数码游戏（8-puzzle 数独/滑块游戏），输出一个可独立运行的单文件 HTML 游戏。

要求：
1. 输出文件路径：/Users/Admin/Desktop/八数码游戏.html
2. 单文件 HTML，内联 CSS + JavaScript，无外部依赖，双击浏览器即可运行。
3. 经典 3x3 八数码滑块拼图（8 tiles + 1 空格），随机生成可解初始盘面，步数统计、计时器。
"""
OUT = "/Users/Admin/Desktop/八数码游戏.html"


# ══════════════════════════════════════════════════════════════
# 单一来源: 从 task 文本识别"写入/交付目标"
# ══════════════════════════════════════════════════════════════

class TestTaskWriteTargets:
    def test_output_path_keyword(self):
        """现场原句「输出文件路径：…」必须被认成写入目标。"""
        assert _task_write_targets(REAL_TASK) == {"八数码游戏.html"}

    @pytest.mark.parametrize("verb", [
        "写入", "写到", "保存为", "保存到", "输出到", "输出为", "导出到",
        "落盘到", "生成到", "交付到", "汇总为", "整理成",
    ])
    def test_common_write_verbs(self, verb):
        task = f"先读取 /tmp/a.md，然后{verb} /tmp/report.md"
        assert "report.md" in _task_write_targets(task), (
            f"「{verb}」后出现的路径应被认成写入目标"
        )
        assert "a.md" not in _task_write_targets(task), (
            "读取动词后面的路径不能被误当成写入目标"
        )

    def test_no_write_keyword_no_targets(self):
        """纯读取任务不该凭空产出写入目标（否则会把真读清单也排掉）。"""
        assert _task_write_targets("读取 /tmp/a.md 和 /tmp/b.md，逐条分析。") == set()

    def test_bare_filename_write(self):
        assert "index.html" in _task_write_targets("请写一个 index.html 放在桌面")

    def test_read_after_write_on_same_line_is_not_a_target(self):
        """同一行"先写后读": 写入动词之后的读取段必须切回来，不能整行当写入语境。"""
        task = "读取 a.md 分析，写入 b.md 汇总，再读取 c.md 补充"
        t = _task_write_targets(task)
        assert "b.md" in t
        assert "c.md" not in t, f"写入语境把后面的读取目标也吞了: {t!r}"
        assert "a.md" not in t

    def test_empty_text_safe(self):
        assert _task_write_targets("") == set()
        assert _task_write_targets(None) == set()


# ══════════════════════════════════════════════════════════════
# LLM 通道分流: 输出路径不许升级成硬性读
# ══════════════════════════════════════════════════════════════

class TestPartitionExcludesOutputPath:
    def test_incident_replay_hard_list_empty(self):
        """回放现场: LLM 把输出路径列进 read → 硬性清单必须为空。"""
        regex_reads = _extract_expected_reads(REAL_TASK)
        assert regex_reads == [], "正则通道本来就不该从'输出文件路径'行捞出读目标"

        hard, advisory = _partition_llm_reads(REAL_TASK, [OUT], regex_reads)
        assert hard == [], (
            f"输出路径被升级成硬性读清单了（现场 bug）: hard={hard!r}"
        )
        assert OUT not in advisory, "输出路径连'建议读'都不该算 —— 它是要写的东西"

    def test_output_path_ignored_even_if_regex_also_has_it(self):
        """即使正则通道也把它算进来（task 写法奇怪），写入目标仍要排掉。"""
        task = "读取八数码游戏.html 的内容参考，然后输出到 /tmp/八数码游戏.html"
        out = "/tmp/八数码游戏.html"
        hard, _ = _partition_llm_reads(task, [out], [out])
        assert out not in hard, "task 明确说它是输出目标，不能同时占着'必读'"

    def test_genuine_reads_unaffected(self):
        """同一批 LLM 读清单里，真正的输入文件仍然是硬性。"""
        task = "读取 /tmp/a.md 和 /tmp/b.md，汇总后写入 /tmp/out.md"
        hard, _ = _partition_llm_reads(task, ["/tmp/a.md", "/tmp/b.md", "/tmp/out.md"], [])
        assert hard == ["/tmp/a.md", "/tmp/b.md"], f"真读清单不该被误伤: {hard!r}"


# ══════════════════════════════════════════════════════════════
# 收尾门禁最后一道过滤（覆盖正则通道 / 未来新通道）
# ══════════════════════════════════════════════════════════════

class TestDropWriteTargets:
    def test_drops_only_output_path(self):
        paths = ["/tmp/a.md", OUT, "/tmp/b.md"]
        assert _drop_write_targets(paths, REAL_TASK) == ["/tmp/a.md", "/tmp/b.md"]

    def test_no_keyword_keeps_everything(self):
        paths = ["/tmp/a.md", "/tmp/b.md"]
        assert _drop_write_targets(paths, "读取 /tmp/a.md 与 /tmp/b.md") == paths

    def test_empty_safe(self):
        assert _drop_write_targets([], REAL_TASK) == []
        assert _drop_write_targets(None, REAL_TASK) == []


# ══════════════════════════════════════════════════════════════
# 端到端: 现场这一跑必须判"完成"，而不是"读取不完整"
# ══════════════════════════════════════════════════════════════

def _write_evidence(path: str):
    """子代理真实做过的事: 一次成功的 write_file（没有 read_file）。"""
    return {
        "success": True,
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": "<html>…"}},
        "result": {"ok": True, "data": f"已写入 {path}"},
    }


class TestIncidentEndToEnd:
    def test_written_output_is_not_a_missing_read(self):
        """现场: 只写了交付物 → 期望读清单为空 → 无缺失 → 判 ok。"""
        regex_reads = _extract_expected_reads(REAL_TASK)
        hard, _ = _partition_llm_reads(REAL_TASK, [OUT], regex_reads)
        expected = _drop_write_targets(list(dict.fromkeys(regex_reads + hard)), REAL_TASK)

        missing = _missing_reads_from(expected, [_write_evidence(OUT)])
        assert missing == [], f"写出来的交付物被当成'未读': {missing!r}"
        assert _read_coverage_verdict(len(expected), len(missing)) == "ok"

    def test_before_fix_shape_would_have_failed(self):
        """反面对照: 不做写入目标过滤时，同一批数据确实会判 fail（证明这道守卫有效）。"""
        unfiltered = [OUT]  # 旧行为: LLM 通道直接并入硬性清单
        missing = _missing_reads_from(unfiltered, [_write_evidence(OUT)])
        assert missing == [OUT]
        assert _read_coverage_verdict(len(unfiltered), len(missing)) == "fail"


class TestGenuineReadListStillEnforced:
    """零回归: 门的真用途（16 份报告只读 1 份）必须还在。"""

    def test_missing_genuine_reads_still_fail(self):
        task = "读取 /tmp/r1.md /tmp/r2.md /tmp/r3.md，汇总写入 /tmp/out.md"
        regex_reads = _extract_expected_reads(task)
        hard, _ = _partition_llm_reads(task, ["/tmp/r1.md", "/tmp/r2.md", "/tmp/r3.md"], regex_reads)
        expected = _drop_write_targets(list(dict.fromkeys(regex_reads + hard)), task)
        assert set(expected) == {"/tmp/r1.md", "/tmp/r2.md", "/tmp/r3.md"}, (
            f"真读清单被误删: {expected!r}"
        )

        def _read(p):
            return {
                "success": True,
                "tool_call": {"name": "read_file", "arguments": {"path": p}},
                "result": {"ok": True, "data": "content"},
            }

        missing = _missing_reads_from(expected, [_read("/tmp/r1.md")])
        assert set(missing) == {"/tmp/r2.md", "/tmp/r3.md"}
        assert _read_coverage_verdict(len(expected), len(missing)) == "fail"


# ══════════════════════════════════════════════════════════════
# 全链路: 真实 `spawn_subagent` 门禁（只替换 LLM 与 session 管理器）
# ══════════════════════════════════════════════════════════════

class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}


class _FakeSessionManager:
    artifacts_dir = ""

    def __init__(self):
        self._n = 0

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_{self._n}")

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


def _spawn_with(monkeypatch, *, task, tool_results, llm_reads):
    """跑真实 `spawn_subagent`，只 mock 掉 LLM 与 session 存储。"""
    import core.multi_agent_v2.agents.react_core as react_mod
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    from core.multi_agent_v2.agents.subagent.types import AgentProfile

    async def _fake_react(**kw):
        return {
            "success": True,
            "answer": "已完成，交付物已写出。",
            "error": "",
            "exit_reason": "completed_with_answer",
            "iterations": 2,
            "tool_results": tool_results,
        }

    async def _fake_llm_extract(task_text):
        return ([], list(llm_reads))

    monkeypatch.setattr(react_mod, "run_react", _fake_react)
    monkeypatch.setattr(spawn_mod, "_llm_extract_expected_files", _fake_llm_extract)
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())

    import asyncio
    return asyncio.run(spawn_mod.spawn_subagent(
        task, profile=AgentProfile.GENERAL, timeout=5))


class TestSpawnGateEndToEnd:
    def test_incident_task_completes(self, monkeypatch, tmp_path):
        """现场 task + LLM 把输出路径列进 read → 必须 `completed`，不是 `读取不完整`。"""
        out_file = tmp_path / "八数码游戏.html"
        out_file.write_text("<html>game</html>", encoding="utf-8")
        out = str(out_file)
        task = f"任务：在用户桌面写一个八数码游戏，输出一个可独立运行的单文件 HTML。\n1. 输出文件路径：{out}\n2. 单文件 HTML，内联 CSS + JavaScript，无外部依赖。"

        result = _spawn_with(
            monkeypatch,
            task=task,
            tool_results=[_write_evidence(out)],
            llm_reads=[out],  # 回放现场: LLM 通道把输出路径当成读
        )
        assert result["success"] is True, (
            f"写出交付物的子代理被判失败: state={result.get('state')} "
            f"error={result.get('error')!r}"
        )
        assert result["state"] == "completed"
        assert "读取不完整" not in str(result.get("error") or "")

    def test_genuine_read_list_still_blocks(self, monkeypatch, tmp_path):
        """负向对照: 真读清单没读满 → 仍然判失败（门的用途不能被这次修复削掉）。"""
        files = []
        for i in (1, 2, 3):
            p = tmp_path / f"r{i}.md"
            p.write_text("x", encoding="utf-8")
            files.append(str(p))
        out = str(tmp_path / "summary.md")
        task = (
            f"读取 {files[0]}、{files[1]}、{files[2]}，逐个分析后汇总写入 {out}。"
        )

        def _read(p):
            return {
                "success": True,
                "tool_call": {"name": "read_file", "arguments": {"path": p}},
                "result": {"ok": True, "data": "content"},
            }

        result = _spawn_with(
            monkeypatch,
            task=task,
            tool_results=[_read(files[0]), _write_evidence(out)],
            llm_reads=files,
        )
        assert result["success"] is False, (
            "读了 1/3 却判成功 —— 读取完整性门失效了"
        )
        assert "读取不完整" in str(result.get("error") or "")

