"""回归守卫: @critical_path 历史噪声剥离 (Scheme A)

测试 maybe_attach_continuation 中 @critical_path 标记的处理：
- 标记及之前的全部文本被视为历史噪声剥离
- 仅保留标记后内容作为本轮任务
- 不再挂续接块 (attached=False)
- 与 --continue / -c / 继续上次 等续接标记的优先级关系
"""
import pytest

from core.memory import task_continuation


class TestCriticalPathMarker:
    @pytest.mark.parametrize(
        "text,expected_rest",
        [
            # @critical_path 在开头，后面有任务
            ("@critical_path 请实现 login 功能", "请实现 login 功能"),
            # @critical_path 在中间，前面有历史噪声
            ("之前轮次已读过核心文件，已经做了很多步骤 @critical_path 现在只需写单元测试", "现在只需写单元测试"),
            # @critical_path 在结尾，后面无内容
            ("历史噪声内容 @critical_path", ""),
            # @critical_path 前后都有空格
            ("  历史噪声  @critical_path  新任务内容  ", "新任务内容"),
            # @critical_path 单独出现
            ("@critical_path", ""),
        ],
    )
    def test_critical_path_strips_history_noise(self, text, expected_rest):
        rest, attached, marker_found = task_continuation.maybe_attach_continuation(text)
        assert marker_found is True, f"应标记 @critical_path 被找到: {text!r}"
        assert attached is False, f"@critical_path 不应挂续接块: {text!r}"
        assert rest == expected_rest, f"剥离后内容不匹配: {text!r} -> {rest!r} != {expected_rest!r}"

    def test_critical_path_takes_priority_over_continue(self):
        """@critical_path 优先于 --continue，不应挂续接块。"""
        text = "--continue 之前的旧任务 @critical_path 新任务"
        rest, attached, marker_found = task_continuation.maybe_attach_continuation(text)
        assert marker_found is True
        assert attached is False
        assert rest == "新任务"

    def test_critical_path_takes_priority_over_continue_short(self):
        """@critical_path 优先于 -c。"""
        text = "-c 旧任务 @critical_path 新任务"
        rest, attached, marker_found = task_continuation.maybe_attach_continuation(text)
        assert marker_found is True
        assert attached is False
        assert rest == "新任务"

    def test_no_critical_path_unchanged(self):
        """不含 @critical_path 且不含续接标记时，原样返回。"""
        text = "普通任务描述，无任何标记"
        rest, attached, marker_found = task_continuation.maybe_attach_continuation(text)
        assert marker_found is False
        assert attached is False
        assert rest == text

    def test_no_critical_path_with_continue(self):
        """不含 @critical_path 但含 --continue，走原有续接逻辑。"""
        text = "--continue 某个旧任务"
        rest, attached, marker_found = task_continuation.maybe_attach_continuation(text)
        assert marker_found is True
        assert rest == "某个旧任务"

    def test_critical_path_with_task_hint(self):
        """@critical_path 剥离后不应受 task_hint 影响（不挂续接块）。"""
        text = "历史噪声 @critical_path 真实任务"
        rest, attached, marker_found = task_continuation.maybe_attach_continuation(
            text, task_hint="某个旧会话的任务"
        )
        assert marker_found is True
        assert attached is False
        assert rest == "真实任务"
