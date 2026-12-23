"""对话线管理器单元测试

测试 ConversationThread + ConversationThreadManager 的核心功能:
  - create_thread / switch_to / list_threads / delete_thread
  - 持久化到 StandardSessionDB
  - 上下文切换 (load history)
"""

import json
import pytest
from datetime import datetime


# ── 测试夹具 ─────────────────────────────────────────────────────────────────

@pytest.fixture
def thread_manager(tmp_path):
    """创建隔离的 ConversationThreadManager (使用临时 SQLite DB)"""
    from core.memory.session_db_standard import StandardSessionDB
    from core.conversation_threads import ConversationThreadManager

    # 指向临时 DB (避免污染生产 ~/.xiaolei/session_standard.db)
    db_path = tmp_path / "test_session.db"
    db = StandardSessionDB(str(db_path))
    mgr = ConversationThreadManager(db=db)
    return mgr


# ── 创建测试 ─────────────────────────────────────────────────────────────────

def test_create_basic_thread(thread_manager):
    """创建基本对话线"""
    t = thread_manager.create_thread(name="测试对话线", task_summary="测试")

    assert t.thread_id is not None and len(t.thread_id) == 8
    assert t.display_name == "测试对话线"
    assert t.status == "active"
    assert t.task_summary == "测试"
    assert t.message_count == 0

    # 验证缓存命中
    cached = thread_manager.get_thread(t.thread_id)
    assert cached is not None
    assert cached.thread_id == t.thread_id


def test_create_thread_default_name(thread_manager):
    """创建对话线 (无名称, 用默认时间戳)"""
    t = thread_manager.create_thread()

    assert t.thread_id is not None
    assert "对话线" in t.display_name
    assert t.display_name.startswith("对话线 ")


def test_create_thread_with_model_override(thread_manager):
    """创建对话线 (带模型覆盖)"""
    model_cfg = {"provider": "anthropic", "model": "claude-3.5"}
    t = thread_manager.create_thread(name="模型测试", model_override=model_cfg)

    assert t.model_override == model_cfg

    # 验证持久化 (从 DB 重新加载)
    reloaded = thread_manager.get_thread(t.thread_id)
    assert reloaded.model_override == model_cfg


def test_create_thread_parent_link(thread_manager):
    """创建分叉对话线 (带 parent_id)"""
    parent = thread_manager.create_thread(name="父对话线")
    child = thread_manager.create_thread(name="子对话线", parent_id=parent.thread_id)

    assert child.parent_id == parent.thread_id
    assert parent.thread_id in [p for p in [child.parent_id]]


# ── 切换测试 ─────────────────────────────────────────────────────────────────

def test_switch_to_existing_thread(thread_manager):
    """切换到已存在的对话线"""
    t1 = thread_manager.create_thread(name="线 1")
    t2 = thread_manager.create_thread(name="线 2")

    # 当前 active 是 t2 (最后创建)
    assert thread_manager.get_active_thread().thread_id == t2.thread_id

    # 切换到 t1
    thread_manager.switch_to(t1.thread_id)

    active = thread_manager.get_active_thread()
    assert active.thread_id == t1.thread_id
    assert active.display_name == "线 1"


def test_switch_to_nonexistent_thread(thread_manager):
    """切换到不存在的对话线 (抛异常)"""
    with pytest.raises(ValueError, match="Conversation thread not found"):
        thread_manager.switch_to("deadbeef")


def test_switch_updates_last_active(thread_manager):
    """切换时刷新 last_active_at"""
    t1 = thread_manager.create_thread(name="线 1")
    old_ts = t1.last_active_at

    # 切换
    thread_manager.switch_to(t1.thread_id)
    reloaded = thread_manager.get_thread(t1.thread_id)

    # last_active_at 应该更新 (至少不早于旧值)
    assert reloaded.last_active_at >= old_ts


# ── 列表测试 ─────────────────────────────────────────────────────────────────

def test_list_threads(thread_manager):
    """列出最近对话线"""
    for i in range(5):
        thread_manager.create_thread(name=f"线{i}")

    threads = thread_manager.list_threads(limit=10)

    assert len(threads) == 5
    assert all(isinstance(t, type(thread_manager.get_thread(t.thread_id))) for t in threads)

    # 验证按 last_active_at 倒序 (最近的在前)
    timestamps = [t.last_active_at for t in threads]
    assert timestamps == sorted(timestamps, reverse=True)


def test_list_threads_with_limit(thread_manager):
    """列出对话线 (带限制)"""
    for i in range(10):
        thread_manager.create_thread(name=f"线{i}")

    threads = thread_manager.list_threads(limit=5)
    assert len(threads) == 5


def test_list_threads_filter_by_status(thread_manager):
    """按状态过滤对话线"""
    t_active = thread_manager.create_thread(name="活跃线")
    t_archived = thread_manager.create_thread(name="归档线")

    # 归档一条
    thread_manager.archive_thread(t_archived.thread_id)

    # 只列活跃线
    active_threads = [t for t in thread_manager.list_threads() if t.status == "active"]
    assert t_active.thread_id in [x.thread_id for x in active_threads]

    # 列全部 (含归档)
    all_threads = [t for t in thread_manager.list_threads(include_archived=True)]
    assert len(all_threads) == 2


# ── 删除/归档测试 ────────────────────────────────────────────────────────────

def test_archive_thread(thread_manager):
    """归档对话线 (软删除)"""
    t = thread_manager.create_thread(name="待归档")

    result = thread_manager.archive_thread(t.thread_id)
    assert result is True

    # 验证状态
    reloaded = thread_manager.get_thread(t.thread_id)
    assert reloaded.status == "archived"

    # 默认 list 不包含归档 (include_archived=False)
    default_list = [x.thread_id for x in thread_manager.list_threads()]
    assert t.thread_id not in default_list

    # 含归档 list 包含
    all_list = [x.thread_id for x in thread_manager.list_threads(include_archived=True)]
    assert t.thread_id in all_list


def test_delete_thread(thread_manager):
    """删除对话线 (硬删除)"""
    t = thread_manager.create_thread(name="待删除")

    result = thread_manager.delete_thread(t.thread_id, cascade_messages=False)
    assert result is True

    # 验证已删除
    assert thread_manager.get_thread(t.thread_id) is None

    # 再次删除应该失败
    result2 = thread_manager.delete_thread(t.thread_id)
    assert result2 is False


def test_delete_nonexistent_thread(thread_manager):
    """删除不存在的对话线 (返回 False)"""
    result = thread_manager.delete_thread("deadbeef", cascade_messages=False)
    assert result is False


def test_delete_thread_clears_active_pointer(thread_manager):
    """删除 active 对话线时清除 active 指针"""
    t = thread_manager.create_thread(name="测试删除")
    assert thread_manager.get_active_thread().thread_id == t.thread_id

    thread_manager.delete_thread(t.thread_id)

    # active 指针应该被清除
    active = thread_manager.get_active_thread()
    assert active is None


# ── 消息加载测试 ─────────────────────────────────────────────────────────────

def test_load_thread_messages(thread_manager):
    """加载对话线消息历史"""
    from core.conversation_threads import load_thread_messages

    t = thread_manager.create_thread(name="测试消息")

    # 写入几条消息
    thread_manager._db.record_message(t.thread_id, "user", "你好")
    thread_manager._db.record_message(t.thread_id, "assistant", "你好！有什么可以帮你的？")
    thread_manager._db.record_message(t.thread_id, "user", "帮我查一下天气")

    # 加载 (显式传入 db, 避免用单例)
    msgs = load_thread_messages(t.thread_id, limit=10, db=thread_manager._db)
    assert len(msgs) == 3
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "你好"
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["content"] == "你好！有什么可以帮你的？"


def test_load_thread_messages_with_limit(thread_manager):
    """加载对话线消息 (带限制, 按 seq 升序取最早的 N 条)"""
    from core.conversation_threads import load_thread_messages

    t = thread_manager.create_thread(name="限制测试")

    # 写入 5 条消息
    for i in range(5):
        thread_manager._db.record_message(t.thread_id, "user", f"消息{i}")

    # 取最早的 2 条
    msgs = load_thread_messages(t.thread_id, limit=2, db=thread_manager._db)
    assert len(msgs) == 2
    assert msgs[0]["content"] == "消息0"
    assert msgs[1]["content"] == "消息1"

    # 取最近的 2 条 (先 count, 再 offset)
    total = thread_manager._db.count_messages(t.thread_id)
    assert total == 5
    recent = thread_manager._db.get_messages(t.thread_id, limit=2, offset=total - 2)
    assert len(recent) == 2
    assert recent[0]["content"] == "消息3"
    assert recent[1]["content"] == "消息4"


def test_load_nonexistent_thread_messages(thread_manager):
    """加载不存在的对话线消息 (返回空列表)"""
    from core.conversation_threads import load_thread_messages

    msgs = load_thread_messages("deadbeef", limit=10)
    assert msgs == []


# ── 持久化验证 ───────────────────────────────────────────────────────────────

def test_thread_persistence(thread_manager, tmp_path):
    """验证对话线持久化到 SQLite"""
    t = thread_manager.create_thread(
        name="持久化测试",
        task_summary="验证 SQLite 存储",
        model_override={"provider": "test"},
    )

    # 手动从 DB 读
    row = thread_manager._db.get_session_row(t.thread_id)
    assert row is not None

    meta = json.loads(row["meta_json"])
    assert meta["display_name"] == "持久化测试"
    assert meta["task_summary"] == "验证 SQLite 存储"
    assert meta["model_override"] == {"provider": "test"}
    assert meta["message_count"] == 0

    # 验证 created_at
    assert row["created_at"] == t.created_at


def test_thread_message_count_update(thread_manager):
    """验证对话线 message_count 在写入消息后更新"""
    t = thread_manager.create_thread(name="计数测试")
    assert t.message_count == 0

    # 写入 3 条消息
    for _ in range(3):
        thread_manager._db.record_message(t.thread_id, "user", "test")

    # 切换触发 count 更新
    thread_manager.switch_to(t.thread_id, load_history=True)
    reloaded = thread_manager.get_thread(t.thread_id)
    assert reloaded.message_count == 3


# ── 单例模式测试 ─────────────────────────────────────────────────────────────

def test_singleton_pattern():
    """验证单例模式"""
    from core.conversation_threads import ConversationThreadManager

    # 清除单例 (如果之前测试已创建)
    ConversationThreadManager._instance = None

    mgr1 = ConversationThreadManager.get_instance()
    mgr2 = ConversationThreadManager.get_instance()

    assert mgr1 is mgr2
    assert isinstance(mgr1, ConversationThreadManager)

    # 清理 (恢复生产 DB)
    ConversationThreadManager._instance = None


def test_get_thread_manager_factory():
    """验证工厂函数"""
    from core.conversation_threads import get_thread_manager, ConversationThreadManager

    mgr = get_thread_manager()
    assert isinstance(mgr, ConversationThreadManager)

    # 多次调用返回同一实例
    mgr2 = get_thread_manager()
    assert mgr is mgr2

    # 清理
    ConversationThreadManager._instance = None
