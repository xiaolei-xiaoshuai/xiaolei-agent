"""回归守卫: SQLite messages.content 不再只存 500/2000 字残片 (2026-10-23)。

根因:
  - `react_core` 写 tool 行时用 `_ledger_result = str(result)[:500]` 当正文；
  - assistant 行调用点写 `_plain[:2000]`；
  - user 任务写 `task_description[:2000]`；
  - 工具全文虽被 `bound_tool_output` 存档到 `~/.xiaolei/truncated/`，但 DB
    `tool_data` 没记 `full_text_path` → 事后翻 DB 既看不到全文，也不知道
    全文在哪。

修法:
  - `format_tool_result(..., max_content=...)` 允许归档路径放宽到 65000；
  - `react_core._format_tool_result_for_db` / `_db_tool_record` 生成完整
    tool 正文 + `tool_data["full_text_path"]`；
  - assistant/user 的 DB 调用点去掉 `[:2000]`（账本仍保留 2000 防膨胀；
    SQLite 自身在 65535 截断）。
"""

import re
from pathlib import Path

from core.memory.session_db_standard import StandardSessionDB
from core.multi_agent_v2.agents.react_core import (
    _db_tool_record,
    _format_tool_result_for_db,
)
from core.multi_agent_v2.agents.tool_evaluator import format_tool_result

ROOT = Path(__file__).resolve().parents[2]


class TestToolResultArchivalWidth:
    def test_default_still_compact_for_llm_context(self):
        """非执行类工具默认仍是 2500 字上限（LLM 上下文不爆）。

        2026-11-05 语义迁移（58bfd0f3「read_file 行数优先对齐 OpenCode view.go」）：
        `read_file` 是唯一给"读全文"用的工具，format_tool_result 对它把默认上限
        放宽到 50000 字（行数改由 `_MAX_READ_LINES_PER_CALL` 控制），免得一次读全的
        763 行 README 又被 2500 字砍成「头 70% + 尾 20%」、中间段落丢失逼 LLM 逐页重读。
        本断言真正要防的"上下文爆炸"约束的是**其它**工具，故断言对象换成 web_search。

        2026-11-26（v2_result 根因）语义迁移：execute_shell/execute_python 改走
        动态输出限额（dynamic_output_limit）——自收敛命令低档、普通命令中档、需要
        大段上下文（sed 区间/grep -A/-B/cat/跑脚本/测试）高档 50000，一次看全，
        杜绝"中段被剪 → 换写法重跑"的循环。无 command 时回落静态值 5000。
        """
        out = format_tool_result("web_search", "甲" * 8000, True, {})
        assert len(out) < 4000, "默认 2500 字上限被破坏（非执行类工具）→ LLM 上下文会爆"
        # execute_shell 动态限额：无 command 回落静态 5000，长输出仍被截断（非无限膨胀）
        sh_out = format_tool_result("execute_shell", "甲" * 8000, True, {})
        assert (
            len(sh_out) < 8000
        ), "execute_shell 无 command 应回落静态上限, 仍受截断约束"
        # 带长上下文命令 → 高档 50000：8K 内容完整保留（不再 2500 剪中段）
        full_out = format_tool_result(
            "execute_shell", "甲" * 8000, True, {"command": "pytest /repo/tests -v"}
        )
        assert "甲" * 8000 in full_out, "长上下文命令应一次看全, 不得再剪中段"
        assert "省略" not in full_out, "高档 8K 内容不应触发省略"

    def test_read_file_default_widened_but_still_capped(self):
        """read_file 放宽到 50000，但不是无上限（超大文件仍要截断 + 标注省略）。"""
        assert "甲" * 8000 in format_tool_result("read_file", "甲" * 8000, True, {})
        big = format_tool_result("read_file", "甲" * 100000, True, {})
        assert len(big) < 60000, "read_file 默认上限应封顶在 50000 字附近"
        assert "省略" in big, "超上限时必须有省略标记，不能静默丢中间段"

    def test_max_content_keeps_full_archival_body(self):
        out = format_tool_result("read_file", "乙" * 8000, True, {}, max_content=65000)
        assert "乙" * 8000 in out, "归档模式仍把正文截掉了"

    def test_db_helper_uses_archival_width(self):
        out = _format_tool_result_for_db("read_file", "丙" * 8000, True, {})
        assert "丙" * 8000 in out, "DB 归档 helper 仍在用 2500 上限"


class TestToolRowRecord:
    def test_tool_row_keeps_full_body_and_spill_path(self):
        raw = "[read_file] OK\n" + "丁" * 8000
        bounded = raw[:2500] + "\n完整输出已存档: </tmp/truncated/read_file_abc.txt>"
        content, td = _db_tool_record(
            "read_file", raw, bounded, {"tool_name": "read_file", "success": True}
        )

        assert len(content) > 8000, "tool 行 content 仍是 500 字残片"
        assert td["full_text_path"] == "/tmp/truncated/read_file_abc.txt"
        assert td["tool_name"] == "read_file"

    def test_no_spill_path_when_output_not_truncated(self):
        content, td = _db_tool_record(
            "execute_shell", "[execute_shell] OK\nhello", "short", {}
        )
        assert content.endswith("hello")
        assert "full_text_path" not in td

    def test_sqlite_roundtrip_keeps_long_content(self, tmp_path):
        db = StandardSessionDB(db_path=str(tmp_path / "s.db"))
        raw = "[read_file] OK\n" + "戊" * 8000
        content, td = _db_tool_record(
            "read_file", raw, raw, {"tool_name": "read_file", "success": True}
        )
        db.record_message("s1", "tool", content, td)

        rows = db.get_messages("s1")
        assert len(rows) == 1
        assert len(rows[0]["content"]) > 8000, "SQLite 落库时正文被提前截断"
        assert rows[0]["tool_data"]["tool_name"] == "read_file"


class TestCallSitesNotTruncated:
    """调用点守卫（2026-11-26 迁移）：react_core 经 black 重排后调用点变多行，
    单行字面断言失配 → 换空白容错正则（语义不变，测试未删）。"""

    def test_assistant_and_user_db_calls_pass_full_text(self):
        src = (ROOT / "core/multi_agent_v2/agents/react_core.py").read_text(
            encoding="utf-8"
        )
        assert not re.search(r'_sqlite_log_message\(\s*"assistant",\s*_plain\[', src)
        assert re.search(r'_sqlite_log_message\(\s*ctx,\s*"assistant",\s*_plain\b', src)
        # 2026-10-27: user 行改用 _task_safe (= str(task_description or "")),
        # 不截断; 本守卫锁死"不传 task_description[:N]" (N 任意截断都是 bug)。
        assert not re.search(r'_sqlite_log_message\(\s*"user",\s*task_description\[', src)
        assert re.search(r'_sqlite_log_message\(\s*ctx,\s*"user",\s*_task_safe\b', src)

    def test_tool_db_call_uses_db_helper_not_ledger_preview(self):
        src = (ROOT / "core/multi_agent_v2/agents/react_core.py").read_text(
            encoding="utf-8"
        )
        assert (
            '_sqlite_log_message(ctx, "tool", f"[{tool_name}] {_ledger_result}"'
            not in src
        )
        assert "_db_tool_record(" in src
        # C7 迁移：工具行落账收成单一入口 _emit_tool_row。SQLite 侧仍走 db 全量
        # 内容（helper 形参 db_tool_content，来自 _db_tool_record），而非账本
        # 500 预览 —— 原意图不变，字面断言跟随新结构更新（测试未删）。
        assert re.search(
            r"_emit_tool_row\(\s*ctx,\s*tool_name,\s*ok,\s*_ledger_result,\s*_ledger_args",
            src,
        )
        assert re.search(
            r'_sqlite_log_message\(\s*ctx,\s*"tool",\s*db_tool_content,\s*tool_data_msg',
            src,
        )
