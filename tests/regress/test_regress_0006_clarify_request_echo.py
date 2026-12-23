"""回归守卫: C6 澄清递归前关外层 trace — 治"Request:" 重复回显

根因: chat_handler.handle_smart_request 澄清弹窗选中选项后, 递归调用
handle_smart_request(followup), 每层进入都 trace.start(request[:80]) 打
"Request: ..." 回显到 TUI, 用户看到多行重复 Request。
修法: 递归前 trace.done(True, detail=f"补充：{sel}") 关外层 trace,
递归层 trace.start 打新 Request 是正确行为(新请求描述不同), 但外层 trace
已关闭, 不再叠加。
"""

import inspect
import re


def test_recursive_clarify_calls_trace_done_before_recursion():
    """正向断言: chat_handler 递归 handle_smart_request(followup) 前有 trace.done"""
    import cli.handlers.chat_handler as ch
    src = inspect.getsource(ch.ChatHandler.handle_smart_request)
    # 匹配真实调用 (await 前缀), 排除注释行
    m2 = re.search(r"await\s+self\.handle_smart_request\(followup\)", src)
    assert m2, "递归调用 await self.handle_smart_request(followup) 应存在"
    # trace.done 应在递归调用点之前
    before_recurse = src[:m2.start()]
    assert "trace.done" in before_recurse, \
        "递归前应有 trace.done(...) 关外层 trace (C6)"


def test_trace_done_passes_supplement_detail():
    """trace.done 调用应带 detail 参数说明补充信息"""
    import cli.handlers.chat_handler as ch
    src = inspect.getsource(ch.ChatHandler.handle_smart_request)
    assert re.search(r"trace\.done\(True.*detail=", src), \
        "trace.done 应以 success=True + detail= 形式关外层"
