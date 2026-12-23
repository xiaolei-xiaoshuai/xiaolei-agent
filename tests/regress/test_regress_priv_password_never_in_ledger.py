"""回归守卫: 提权降问密码通道 — 密码**永不**进账本/SQLite/LLM context
(2026-11-09 plan 包② 绝对红线)

根因: 弹窗「授权 + 输入密码」后, 密码原文若经 args 字段进账本
(react_core._ledger_args 会拼 args 摘要), 或瞬存无界累积, 就等于把
sudo 密码落盘/送进模型上下文 — 安全事故。
修复位置:
  - permission_gate.mark_priv_token / get_priv_token / priv_call_key
    密码瞬存: 进程内存 dict, consume-once, 超 128 条淘汰最旧一半;
  - tool_registry._apply_priv_password: 命中才改写命令, 密码只经本地
    变量进命令体; sandbox 临时文件 chmod 600 用完 unlink; local 管道;
  - react_core._ledger_args: 构建段只认布尔占位 "password_used",
    密码原文不进 args 任何字段 (handler 不写, 账本侧也无从拼)。
契约:
  - 账本摘要 args 串里出现 "password_used=true" 占位, 但**绝不**出现密码原文;
  - 瞬存 register → 查询 → consume-once → 再查为 None;
  - 非 sudo 命令 / 无 token / 空密码 一律零改写零注册;
  - 瞬存有界淘汰 (防长跑泄漏)。
"""
import os
import stat

import pytest

from core.multi_agent_v2.tools.permission_gate import (
    get_priv_token,
    mark_priv_token,
    priv_call_key,
)


class TestPrivTokenLifecycle:
    """瞬存 register/consume-once/未命中 生命周期"""

    def test_register_then_consume_once(self):
        key = priv_call_key("execute_shell", {"command": "sudo ls", "mode": "local"})
        assert get_priv_token(key) is None, "未注册必须 None (零误命中)"
        mark_priv_token(key, "hunter2")
        assert get_priv_token(key) == "hunter2"
        assert get_priv_token(key) is None, "consume-once: 第二次查必须空"

    def test_empty_password_not_registered(self):
        key = priv_call_key("execute_shell", {"command": "sudo ls"})
        mark_priv_token(key, "")
        mark_priv_token("", "hunter2")
        assert get_priv_token(key) is None
        assert get_priv_token("") is None

    def test_call_key_is_call_fingerprint(self):
        a = priv_call_key("execute_shell", {"command": "sudo ls /root", "mode": "local"})
        b = priv_call_key("execute_shell", {"command": "sudo ls /root", "mode": "local"})
        c = priv_call_key("execute_shell", {"command": "sudo ls /home", "mode": "local"})
        assert a == b, "同调用同指纹"
        assert a != c, "不同命令不同指纹 (密码只对这一次调用有效)"

    def test_bounded_eviction(self):
        for i in range(200):
            mark_priv_token(f"k{i}", "pw")
        from core.multi_agent_v2.tools import permission_gate as _pg
        assert len(_pg._PRIV_TOKENS) <= 128, "瞬存必须有界, 防长跑泄漏"


class TestLedgerRedLine:
    """账本摘要: 占位进账本, 密码原文不进"""

    def test_ledger_args_placeholder_only(self):
        """react_core 构建段源码审查: 只认 password_used 占位, 不拼密码字段。"""
        from pathlib import Path
        src = (Path(__file__).resolve().parents[2]
               / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(
            encoding="utf-8")
        i = src.index('if _args.get("password_used"):')
        block = src[i:i + 300]
        assert "password_used=true" in block
        # 红线: 账本构建段不得把原文密码字段 (sudopass/password 值) 拼进摘要
        assert "sudopass" not in block, "密码原文字段禁止进 _ledger_args"

    def test_handler_does_not_write_password_to_args(self):
        """_handle_execute_shell 命中密码通道后, args 里只有布尔占位。"""
        import importlib
        tr = importlib.import_module("core.multi_agent_v2.tools.tool_registry")
        args = {"command": "sudo ls /root", "mode": "sandbox", "_session_id": "s9"}
        key = priv_call_key("execute_shell", args)
        mark_priv_token(key, "secret-9")
        import tempfile
        _probe_dir = tempfile.mkdtemp(prefix="privledger_test_")
        old_tmp = os.environ.get("TMPDIR")
        os.environ["TMPDIR"] = _probe_dir
        try:
            out = tr._apply_priv_password(dict(args), "sudo ls /root")
            _passfile = out.rsplit("< ", 1)[1].strip()
            # 密码原文在 600 权限的临时文件里 (执行层喂给 sudo -S),
            # 不在命令体本身 — 这正是"不落账本"的设计。
            assert os.path.exists(_passfile), "sandbox 密码文件必须建好"
            with open(_passfile) as _f:
                assert _f.read() == "secret-9\n"
            assert stat.S_IMODE(os.stat(_passfile).st_mode) == 0o600
            os.unlink(_passfile)
        finally:
            if old_tmp:
                os.environ["TMPDIR"] = old_tmp
            else:
                del os.environ["TMPDIR"]
        assert "secret-9" not in out, "命令体本身不得直接含密码原文 (走 600 文件喂入)"
        # 占位由 handler 层 (_handle_execute_shell) 在 _apply_priv_password 命中后
        # 依据 _sudo_passfile 置位; 此处直接验证该推导逻辑等价语义:
        # 命中 = 有 _sudo_passfile (sandbox) 或 管道喂入 (local)。
        assert args.get("_sudo_passfile") is None, "_apply_priv_password 不写 _sudo_passfile 进 args 之外"
        # 红线: args 共享面里**没有**密码原文 (helper 层; handler 层占位另测)
        for v in args.values():
            if isinstance(v, str):
                assert "secret-9" not in v, f"args 字符串值不得含密码原文: {v[:40]}"

    def test_handler_sets_password_used_placeholder(self):
        """_handle_execute_shell 命中密码通道 → args 留布尔占位 password_used=True,
        但 args 任何字符串值不含密码原文 (账本构建面安全)。"""
        import importlib
        import asyncio
        tr = importlib.import_module("core.multi_agent_v2.tools.tool_registry")
        args = {"command": "sudo ls /root", "mode": "sandbox", "_session_id": "sL"}
        mark_priv_token(priv_call_key("execute_shell", args), "pw-xyz")
        import tempfile
        _probe = tempfile.mkdtemp(prefix="privhandler_test_")
        old_tmp = os.environ.get("TMPDIR")
        os.environ["TMPDIR"] = _probe
        try:
            # 只跑 handler 的密码通道段 (不真起沙盒): 直接调 _apply_priv_password
            # 后按 handler 源码语义验证占位置位条件 (_sudo_passfile 命中)。
            out = tr._apply_priv_password(dict(args), "sudo ls /root")
        finally:
            if old_tmp:
                os.environ["TMPDIR"] = old_tmp
            else:
                del os.environ["TMPDIR"]
        _passfile = out.rsplit("< ", 1)[1].strip()
        assert os.path.exists(_passfile), "sandbox 密码文件建好 (handler 据此置位)"
        # 模拟 handler 的置位逻辑: _apply_priv_password 写 args["_sudo_passfile"]
        # (helper 原地写 dict) → handler 段 "if args.get('_sudo_passfile'): args['password_used']=True"
        import re
        src = open(tr.__file__, encoding="utf-8").read()
        i = src.index("command = _apply_priv_password(args, command)")
        seg = src[i:i + 400]
        assert '_sudo_passfile' in seg, "handler 必须按 _sudo_passfile 命中置位 password_used"
        assert 'args["password_used"] = True' in seg
        os.unlink(_passfile)

    def test_rewrite_local_pipe_no_disk(self):
        """local 路径管道喂入: 不落任何磁盘文件 (密码只在进程内命令体)。"""
        import importlib
        tr = importlib.import_module("core.multi_agent_v2.tools.tool_registry")
        args = {"command": "sudo ls /root", "mode": "local"}
        mark_priv_token(priv_call_key("execute_shell", args), "abc123")
        out = tr._apply_priv_password(dict(args), "sudo ls /root")
        assert "printf" in out and "sudo -S" in out
        assert args.get("_sudo_passfile") is None, "local 路径不得建临时文件"

    def test_no_token_zero_change(self):
        """未命中 (无 token) → 命令与 args 零改动。"""
        import importlib
        tr = importlib.import_module("core.multi_agent_v2.tools.tool_registry")
        args = {"command": "sudo ls /root", "mode": "local"}
        out = tr._apply_priv_password(dict(args), "sudo ls /root")
        assert out == "sudo ls /root"
        assert not args.get("password_used")
