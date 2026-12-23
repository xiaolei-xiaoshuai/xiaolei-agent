# tests/regress/test_regress_v1_profile_mtime.py
"""V1-F3 回归守卫 — profile/agent_notes 缓存 mtime 失效

诊断报告 1.4: coordinator 的 _cache_profile 一个会话只读一次,
用户中途改偏好当轮不生效, LLM 还在按旧规则执行 → "听不懂人话"。
修复: UserProfile/AgentNotes 单例加 reload_if_changed() (mtime 变才重读文件),
coordinator.get_context_for_llm 每轮 stat 一次, 变了就清缓存重渲染。

hermetic: base_dir 指 tmp_path, 不碰 ~/.xiaolei。
"""
import asyncio
import json
import os

import pytest

import core.memory.user_profile as up_mod
import core.memory.vector_memory as vm_mod
from core.memory.agent_notes import AgentNotes
from core.memory.user_profile import UserProfile


class _StubVectorMemoryStore:
    def wait_for_collection(self, timeout=None):
        return False


def _write_profile(tmp_path, uid, content):
    d = tmp_path / "profiles"
    d.mkdir(exist_ok=True)
    p = d / f"{uid}.json"
    p.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    return p


class TestUserProfileReload:
    def test_new_file_triggers_reload(self, tmp_path):
        up = UserProfile("u1", base_dir=str(tmp_path / "profiles"))
        assert up._data.get("facts", []) == []
        _write_profile(tmp_path, "u1", {"user_id": "u1", "name": "小雷",
                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                "facts": ["fact_new"], "preferences": []})
        assert up.reload_if_changed() is True, "文件从无到有必须触发 reload"
        assert up._data.get("facts") == ["fact_new"]

    def test_no_change_no_reload(self, tmp_path):
        p = _write_profile(tmp_path, "u1", {"user_id": "u1", "name": "小雷",
                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              "facts": ["a"], "preferences": []})
        up = UserProfile("u1", base_dir=str(tmp_path / "profiles"))
        assert up._data.get("facts") == ["a"]
        assert up.reload_if_changed() is False, "文件没变不应 reload"
        assert up._data.get("facts") == ["a"]

    def test_modified_file_triggers_reload(self, tmp_path):
        p = _write_profile(tmp_path, "u1", {"user_id": "u1", "name": "小雷",
                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              "facts": ["旧偏好"], "preferences": []})
        up = UserProfile("u1", base_dir=str(tmp_path / "profiles"))
        # 推进 mtime (防同毫秒写)
        t = p.stat().st_mtime + 5
        p.write_text(json.dumps({"user_id": "u1", "name": "小雷",
                                 "facts": ["新偏好: 别用 edit_file"], "preferences": []}),
                     encoding="utf-8")
        os.utime(p, (t, t))
        assert up.reload_if_changed() is True, "mtime 变了必须 reload"
        assert any("新偏好" in str(f) for f in up._data.get("facts", []))

    def test_fact_index_rebuilt_on_reload(self, tmp_path):
        p = _write_profile(tmp_path, "u1", {"user_id": "u1", "name": None,
                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              "facts": [{"content": "x", "fact_id": "f1"}],
                                                          "preferences": []})
        up = UserProfile("u1", base_dir=str(tmp_path / "profiles"))
        assert up._fact_id_index.get("f1") == "facts"
        t = p.stat().st_mtime + 5
        p.write_text(json.dumps({"user_id": "u1", "name": None, "facts": [], "preferences": []}),
                     encoding="utf-8")
        os.utime(p, (t, t))
        up.reload_if_changed()
        assert up._fact_id_index.get("f1") is None, "reload 后反查表必须重建"


class TestAgentNotesReload:
    def test_mtime_reload(self, tmp_path):
        d = tmp_path / "notes"
        d.mkdir(exist_ok=True)
        p = d / "u2.json"
        p.write_text(json.dumps({"user_id": "u2", "experiences": [], "insights": [],
                                 "pitfalls": []}), encoding="utf-8")
        an = AgentNotes("u2", base_dir=str(tmp_path / "notes"))
        assert an._data.get("pitfalls", []) == []
        t = p.stat().st_mtime + 5
        p.write_text(json.dumps({"user_id": "u2", "experiences": [], "insights": [],
                                 "pitfalls": ["edit_file 精确匹配占位坑"]}), encoding="utf-8")
        os.utime(p, (t, t))
        assert an.reload_if_changed() is True
        assert an._data.get("pitfalls") == ["edit_file 精确匹配占位坑"]
        assert an.reload_if_changed() is False


class TestCoordinatorInvalidation:
    """coordinator 侧: 同一实例两次 get_context_for_llm, 中途改 profile 必须换缓存"""

    def test_profile_block_refreshed_on_mtime_change(self, tmp_path, monkeypatch):
        # 持久 tmp 目录 (两个 coordinator 调用共享)
        up_dir = tmp_path / "profiles"
        up_file = _write_profile(tmp_path, "u3", {"user_id": "u3", "name": "小雷",
                                               "facts": [{"content": "旧规则", "fact_id": "f_old"}], "preferences": []})
        real_up = UserProfile("u3", base_dir=str(up_dir))
        monkeypatch.setattr(up_mod, "get_user_profile", lambda uid: real_up)
        import core.memory.agent_notes as an_mod
        an_file = tmp_path / "notes"
        an_file.mkdir(exist_ok=True)
        (an_file / "u3.json").write_text(json.dumps(
            {"user_id": "u3", "experiences": [], "insights": [], "pitfalls": []}),
            encoding="utf-8")
        real_an = AgentNotes("u3", base_dir=str(an_file))
        monkeypatch.setattr(an_mod, "get_agent_notes", lambda uid: real_an)
        monkeypatch.setattr(vm_mod, "VectorMemoryStore", _StubVectorMemoryStore)

        from core.memory.coordinator import MemoryCoordinator
        coord = MemoryCoordinator()
        out1 = asyncio.run(coord.get_context_for_llm("u3", "hi"))
        assert "旧规则" in out1

        t = up_file.stat().st_mtime + 5
        up_file.write_text(json.dumps({"user_id": "u3", "name": "小雷",
                                       "facts": [{"content": "新规则: 以后别用 edit_file", "fact_id": "f_new"}], "preferences": []}),
                           encoding="utf-8")
        os.utime(up_file, (t, t))
        out2 = asyncio.run(coord.get_context_for_llm("u3", "hi"))
        assert "新规则: 以后别用 edit_file" in out2, \
            f"profile mtime 变了必须重渲染缓存, 实际仍含旧规则: {out2[:400]}"
        assert "旧规则" not in out2, "旧缓存内容必须被替换"
