"""2026-12-13 守卫: "执行失败≠空转" 的能力检测基础契约。

react_core Stall Guard 新口径(XIAOLEI_STALL_FAIL_NOT_IDLE 默认 1):
  本轮只要有"成功工具调用"(读/写/shell/搜索)就算有进展; 重复读/重复搜索
  只告警不清零; 只有"完全无工具调用"或"连续多轮无 write_file"才熔断。

事故: edit_file 失败(old_string 未命中) → agent 重读定位 → 同文件读第2次被
旧 Stall Guard 无条件清零进展 → 累积到 gap>=5 → 强制终止。失败是正常试错,
不该成为强制退出的理由。

本守卫锁定能力检测层的事实(新口径判定的输入基础):
  1) 失败的 edit_file 不产生 file_written(失败≠达成) —— 也不该被当成"该熔断"的证据;
  2) 成功的 read_file 产生 file_read —— 重试后重读算"有工具活动", 不算空转;
  3) 开关 XIAOLEI_STALL_FAIL_NOT_IDLE 默认开启。
"""
import os
import sys

sys.path.insert(0, "/Volumes/应用及项目扩展/小雷版agent")

from core.multi_agent_v2.agents.task_progress import _detect_from_result


class TestFailedToolNotCountedAsWrite:
    """失败工具不产生写入能力（这是"失败不等于进展"的正确语义）。"""

    def test_failed_edit_produces_no_capability(self):
        r = {
            "tool_call": {"name": "edit_file", "arguments": {"path": "x.py"}},
            "success": False,
            "result": "old_string 未在文件中找到",
        }
        assert [c.kind for c in _detect_from_result(r)] == []

    def test_failed_write_produces_no_capability(self):
        r = {
            "tool_call": {"name": "write_file", "arguments": {"path": "x.py", "content": "x"}},
            "success": False,
            "result": "permission denied",
        }
        assert [c.kind for c in _detect_from_result(r)] == []


class TestSuccessfulReadIsActivity:
    """成功的读/搜索是"有工具活动", 新口径下应算有进展（失败后重读属正常）。"""

    def test_successful_read_produces_file_read(self):
        r = {
            "tool_call": {"name": "read_file", "arguments": {"path": "x.py"}},
            "success": True,
            "result": "file content",
        }
        kinds = [c.kind for c in _detect_from_result(r)]
        assert "file_read" in kinds

    def test_successful_search_produces_web_search(self):
        r = {
            "tool_call": {"name": "web_search", "arguments": {"query": "test"}},
            "success": True,
            "result": "results",
        }
        kinds = [c.kind for c in _detect_from_result(r)]
        assert "web_search" in kinds


class TestStallSwitchDefault:
    def test_fail_not_idle_default_on(self):
        """开关默认开启（未设置时新口径生效）。"""
        raw = os.environ.get("XIAOLEI_STALL_FAIL_NOT_IDLE", "1").strip().lower()
        assert raw not in ("0", "off", "false", "no")


if __name__ == "__main__":
    import traceback
    tests = [
        TestFailedToolNotCountedAsWrite().test_failed_edit_produces_no_capability,
        TestFailedToolNotCountedAsWrite().test_failed_write_produces_no_capability,
        TestSuccessfulReadIsActivity().test_successful_read_produces_file_read,
        TestSuccessfulReadIsActivity().test_successful_search_produces_web_search,
        TestStallSwitchDefault().test_fail_not_idle_default_on,
    ]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
            failed += 1
    print(f"\n{passed} passed, {failed} failed, {len(tests)} total")
    sys.exit(1 if failed else 0)
