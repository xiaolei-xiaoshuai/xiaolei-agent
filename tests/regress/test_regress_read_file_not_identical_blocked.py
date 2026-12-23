"""回归守卫: read_file 不被「相同调用+相同结果」护栏挡回 (2026-10-21).

## 现场 (probe_loopdiag.log, 08:32:16 / 08:32:36 / 08:32:54)

```
08:32:16 🔁 相同调用+相同结果已 2 次, 挡回: read_file
08:32:36 LOOPDIAG fail+1 mcp_servers.yml ''      ← 挡回被记成"读失败"
08:32:54 🔁 相同调用+相同结果已 2 次, 挡回: read_file
08:33:10 Subagent [636...] 超时, 保留 partial rounds=0
```

子代理第 3 遍读同一个文件被 2026-10-20 加的通用护栏挡回（success=False），
但它重读的原因是**上一轮压缩把正文抹掉了**，必须重读才能继续：
挡回 → 模型再读 → 再挡 → 空转到 60s 超时。

## 修法

`_IDENTICAL_EXEMPT` 加入 `read_file`：读循环的护栏由两处专管 ——
`tool_registry._handle_read_file` 的 `[已读]`/`已附全文` 口径，
以及 `middlewares.Layer 6a` 的"无进展读"计数 (warn@3 / hard@5)。
通用同调用护栏继续挡真正空转的重复 (例如 49 次 list_directory)。
"""

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.tool_executor import (
    _IDENTICAL_EXEMPT,
    _identical_key,
    _record_identical,
    identical_block_record,
)


def _tc(tool, args):
    return {"function": {"name": tool, "arguments": json.dumps(args)}}


def _ok(text="same"):
    return {"success": True, "result": text}


def _ctx():
    ctx = RunContext("分析项目")
    ctx.tool_results = []
    return ctx


def test_read_file_is_exempt():
    assert "read_file" in _IDENTICAL_EXEMPT


def test_repeated_identical_read_not_blocked(tmp_path):
    """同参数同结果读 4 次 → 永远放行 (压缩后重读是合法动作)。"""
    ctx = _ctx()
    tc = _tc("read_file", {"path": str(tmp_path / "README.md")})
    for _ in range(4):
        assert identical_block_record(ctx, "read_file", tc) is None, (
            "read_file 被通用同调用护栏挡回 → 压缩后无法恢复正文")
        _record_identical(ctx, _identical_key("read_file", tc), "read_file", _ok())


def test_repeated_identical_shell_still_blocked():
    """反例红线: 真正空转的重复调用 (execute_shell 同参同结果) 仍必须挡回。"""
    ctx = _ctx()
    tc = _tc("execute_shell", {"command": "ls ."})
    key = _identical_key("execute_shell", tc)
    _record_identical(ctx, key, "execute_shell", _ok("a.py\nb.py"))
    assert identical_block_record(ctx, "execute_shell", tc) is None, "第 2 次不该挡"
    _record_identical(ctx, key, "execute_shell", _ok("a.py\nb.py"))
    rec = identical_block_record(ctx, "execute_shell", tc)
    assert rec and rec.get("count") == 2, "同样的 shell 连跑两次后第 3 次必须挡回"


def test_failed_repeat_not_blocked():
    """失败结果不进挡回判定 (交给 fail_count / 降级链路)。"""
    ctx = _ctx()
    tc = _tc("execute_shell", {"command": "ls nope"})
    key = _identical_key("execute_shell", tc)
    for _ in range(3):
        _record_identical(ctx, key, "execute_shell",
                          {"success": False, "result": "not found"})
    assert identical_block_record(ctx, "execute_shell", tc) is None
