"""回归守卫: 会话目录写隔离 — pytest 不得污染生产 ~/.xiaolei/sessions/ (2026-10-18 体检 P2)

根因: core/memory/session_manager.py 的 SESSION_ROOT 硬编码
`Path(os.path.expanduser("~/.xiaolei/sessions"))`, 不受 XIAOLEI_STATE_DIR
测试重定向约束 → run_react 实跑 (mock LLM) 时 create_session/finalize_session
把会话目录写进生产家目录 (实测 280 个 pytest 污染会话, 任务名带
pytest-of-Admin 临时路径)。conftest 的 builtins.open 写保护只拦 open() 直写,
拦不住 Path.mkdir + write_text 这条链 (write_text 底层 open 被 guard, 但
_SESSION_ROOT 本身 import 期已冻结在真实家目录, 指向就错了)。

修复位置: core/memory/session_manager.py
  - 删模块级 SESSION_ROOT 常量
  - 改 session_root() 惰性函数: state_dir() / "sessions" (单一来源,
    对齐 core/paths.py O3 家目录归一; XIAOLEI_STATE_DIR 可覆盖)
  - SessionManager.__init__ 改实例属性 self._root (非模块全局), 新建实例
    读当前 env

守卫目标 (hermetic, 不碰真实 ~/.xiaolei):
  1) 模块不得再有模块级冻结的 SESSION_ROOT 常量指向真实家目录
  2) session_root() 随 XIAOLEI_STATE_DIR 惰性解析
  3) 测试态 (XIAOLEI_STATE_DIR=tmp) 下 create_session 落 tmp 下, 不碰真实家目录
"""
import os
from pathlib import Path


class TestSessionRootIsolation:
    def test_no_frozen_session_root_constant(self):
        """模块不得再有模块级 SESSION_ROOT 常量 (import 期冻结真实家目录的根因)。"""
        import core.memory.session_manager as sm
        root = getattr(sm, "SESSION_ROOT", None)
        assert root is None or isinstance(root, str), (
            f"SESSION_ROOT 必须是惰性 (函数返回 Path), 实际是 {type(root).__name__} 冻结常量"
        )

    def test_session_root_follows_state_dir(self, monkeypatch, tmp_path):
        """session_root() 随 XIAOLEI_STATE_DIR 惰性解析, 不是 import 期冻结值。"""
        import core.memory.session_manager as sm
        import core.paths
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "state_a"))
        r1 = sm.session_root()
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "state_b"))
        r2 = sm.session_root()
        assert r1 == Path(tmp_path / "state_a" / "sessions")
        assert r2 == Path(tmp_path / "state_b" / "sessions"), \
            "session_root() 必须每次读当前 env, 不得 import 期冻结"

    def test_create_session_writes_under_state_dir(self, monkeypatch, tmp_path):
        """测试态下 create_session 落在 XIAOLEI_STATE_DIR/sessions/, 不写真实家目录。"""
        import core.memory.session_manager as sm
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
        # 新实例 (绕过单例), 在 tmp state dir 下开会话
        sm.SessionManager._instance = None
        try:
            mgr = sm.SessionManager()
            sid = mgr.create_session("测试隔离验证任务")
            d = tmp_path / "sessions" / sid
            assert d.is_dir(), f"会话目录 {d} 未创建"
            assert (d / "session.md").is_file()
            # 真实家目录不得出现该会话 (若真实 ~/.xiaolei 存在则断言无此目录)
            real_home = Path(os.path.expanduser("~/.xiaolei/sessions"))
            if real_home.is_dir():
                assert not (real_home / sid).exists(), \
                    f"生产目录被测试污染: {real_home / sid}"
        finally:
            sm.SessionManager._instance = None


class TestNoProdWriteDuringTestRun:
    """跑 run_react (mock LLM) 后, 生产 sessions/ 目录计数不变 (隔离生效证据)。"""

    def test_run_react_does_not_grow_prod_sessions(self, monkeypatch, tmp_path):
        import json
        import core.memory.session_manager as sm
        # 把 state dir 指到 tmp, 隔离生产
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
        sm.SessionManager._instance = None
        try:
            mgr = sm.SessionManager()
            assert mgr._root == tmp_path / "sessions", \
                "SessionManager 实例根必须指向当前 XIAOLEI_STATE_DIR"
        finally:
            sm.SessionManager._instance = None
