import json
import tempfile
from pathlib import Path
from core.memory.user_profile import UserProfile, get_user_profile


def test_profile_creation():
    with tempfile.TemporaryDirectory() as tmpdir:
        p = UserProfile("test_001", base_dir=tmpdir)
        assert p.name is None
        assert p.facts == []
        assert p.preferences == []


def test_set_name():
    with tempfile.TemporaryDirectory() as tmpdir:
        p = UserProfile("test_002", base_dir=tmpdir)
        p.name = "小雷"
        assert p.name == "小雷"
        p2 = UserProfile("test_002", base_dir=tmpdir)
        assert p2.name == "小雷"


def test_add_fact_dedup():
    """阶段 4: add_fact 返回 fact_id(str) 而非 bool — 首条成功, 重复幂等返回同一 id"""
    with tempfile.TemporaryDirectory() as tmpdir:
        p = UserProfile("test_003", base_dir=tmpdir)
        id1 = p.add_fact("用户喜欢Python")
        assert id1 is not None  # 首条成功, 返回稳定 fact_id
        id2 = p.add_fact("用户喜欢Python")
        assert id2 == id1  # 重复 → 幂等返回既有 id(不新增)
        assert len(p.facts) == 1
        # 门控拦截返回 None(非旧 API 的 False)
        assert p.add_fact("帮我查一下北京天气") is None


def test_add_preference():
    with tempfile.TemporaryDirectory() as tmpdir:
        p = UserProfile("test_004", base_dir=tmpdir)
        p.add_preference("喜欢深色主题")
        assert len(p.preferences) == 1
        assert p.preferences[0]["content"] == "喜欢深色主题"


def test_remove_fact():
    with tempfile.TemporaryDirectory() as tmpdir:
        p = UserProfile("test_005", base_dir=tmpdir)
        p.add_fact("用户住在北京")
        p.add_fact("用户喜欢Python")
        assert p.remove_fact("北京") is True
        assert len(p.facts) == 1
        assert "Python" in p.facts[0]["content"]


def test_to_system_prompt_block():
    with tempfile.TemporaryDirectory() as tmpdir:
        p = UserProfile("test_006", base_dir=tmpdir)
        p.name = "小帅"
        p.add_fact("用户是程序员")
        block = p.to_system_prompt_block()
        assert "小帅" in block
        assert "程序员" in block
        assert "用户画像" in block


def test_empty_profile_prompt():
    with tempfile.TemporaryDirectory() as tmpdir:
        p = UserProfile("test_007", base_dir=tmpdir)
        assert p.to_system_prompt_block() == ""


def test_singleton():
    p1 = get_user_profile("test_008")
    p2 = get_user_profile("test_008")
    assert p1 is p2
