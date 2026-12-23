#!/usr/bin/env python
"""压缩模板 · 长对话真实压缩率验证 (具体样例)。

构造 40+ 条消息的真实"排查 + 修复 + 验证"对话 (~4k token),
走真实 DeepSeek 压缩, 展示:
  压缩前 token → 压缩后 token → 实际节省 (转正的压缩率)
  + 摘要原文 (看 LLM 在没字数限制下实际写了多少、保留了哪些关键事实)
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
load_dotenv(".env")

from core.memory.l3_llm_compaction import L3LLMCompaction
from core.memory.token_counter import count_messages_tokens


def M(role, content, tool=""):
    # tool 参数仅做标注(不进实际消息), 真实 messages 只有 role/content
    return {"role": role, "content": content}


# ── 构造 40+ 条消息: 模拟"向量记忆 atexit flush 丢数据" 的真实排查过程 ──
msgs = []
msgs.append(M("user", "向量记忆 atexit 批量 flush 时经常丢数据, 偶发, 麻烦查一下 root cause, 别改代码先。"))
msgs.append(M("assistant", "好, 先看 VectorMemoryStore 的 flush 实现。", "tool: read_file"))
msgs.append(M("tool", "class VectorMemoryStore: 单例 _instance; def flush_atexit(self): for rec in self._pending: self._db.write(rec); self._pending.clear()"))
msgs.append(M("assistant", "看到 _pending 队列, 再看 register 的地方。", "tool: grep 'flush_atexit'"))
msgs.append(M("tool", "core/memory/vector_store.py:212 def flush_atexit(self) / core/memory/vector_store.py:388 atexit.register(store.flush_atexit)"))
msgs.append(M("assistant", "atexit.register 在 388 行, 但 _instance 初始化在 import 时。看构造。", "tool: read_file vector_store.py L100-160"))
msgs.append(M("tool", "def __init__(self): self._pending=[]; self._db=LocalDB(); self._initialized=False; ... 注释: 半初始化对象可能被缓存"))
msgs.append(M("assistant", "线索: 半初始化对象被永久缓存。看单例 get_instance。", "tool: read_file vector_store.py L60-100"))
msgs.append(M("tool", "def get_instance(): global _instance; if _instance is None: _instance=VectorMemoryStore(); return _instance"))
msgs.append(M("assistant", "如果 import 中途 VectorMemoryStore.__init__ 抛了, _instance 已被设成半初始化对象, 后续 get_instance 永远返回它, _initialized=False 永久。", "tool: grep '_initialized'"))
msgs.append(M("tool", "L142 self._initialized=True (在 __init__ 末尾) / L215 if not self._initialized: return  # flush 直接跳过"))
msgs.append(M("assistant", "确认 root cause: __init__ 中途抛异常时 _initialized 没置 True, 但对象已缓存; flush_atexit 里 `if not self._initialized: return` 直接空跑, 数据全丢。且失败后不可重试。", ""))
msgs.append(M("user", "嗯这个说法我有点怀疑, 你确认 import 中途真会抛吗? 给我证据。"))
msgs.append(M("assistant", "查 LocalDB 构造会不会抛。", "tool: read_file local_db.py L1-80"))
msgs.append(M("tool", "class LocalDB: def __init__(self, path): self.conn=sqlite3.connect(path); ... create tables (可能 disk full / permission 抛)"))
msgs.append(M("assistant", "确实: disk full 或 permission denied 时 LocalDB.connect 抛, 但此时 _instance 已赋值, 毒丸。", "tool: grep 'try:' vector_store.py L80-120"))
msgs.append(M("tool", "L88 try: self._db=LocalDB(path) except: pass  # 吞了! _db 变成 None"))
msgs.append(M("assistant", "更糟: 异常被 pass 吞了, _db=None, 后面 flush 里 self._db.write 才 NameError/NoneError, 但 atexit 里没人 catch, 进程退出时静默失败。", ""))
msgs.append(M("user", "那批量 5 轮 240 条是哪种死法?"))
msgs.append(M("assistant", "查测试场景。", "tool: grep '240' tests/"))
msgs.append(M("tool", "tests/test_vector_buffer_atexit_flush.py: for i in range(5): flush 1 轮 48 条; assert total==240"))
msgs.append(M("assistant", "偶发: 取决于 LocalDB 那轮 connect 是否赶上 IO 抖动。抖动轮 _db=None → 那 48 条丢, 总 <240。", ""))
msgs.append(M("user", "那你说说怎么修, 先别动手。"))
msgs.append(M("assistant", "两个修法: (1) _initialized 只在 __init__ 成功末尾置 True 之前校验全部子对象非 None, 失败则 _instance 重置 None 允许下次重试; (2) flush 里对 _db None 做 lazy reconnect + 重试 1 次。建议 ① 为主 ② 兜底。", ""))
msgs.append(M("user", "行, 按 ① 修, 然后 5 轮 240 要全绿。"))
msgs.append(M("assistant", "动手修 ①。", "tool: edit_file vector_store.py L88 try/except 块"))
msgs.append(M("tool", "diff: + if self._db is None or not self._initialized: _instance=None; return  # 允许重试"))
msgs.append(M("assistant", "再在 get_instance 加: 取到对象后 if not obj._initialized: 重新构造。", "tool: edit_file vector_store.py L62-68"))
msgs.append(M("tool", "diff: + if _instance and not _instance._initialized: _instance=VectorMemoryStore()"))
msgs.append(M("assistant", "跑 5 轮 240 测试。", "tool: execute_shell 'pytest tests/test_vector_buffer_atexit_flush.py -v'"))
msgs.append(M("tool", "FAILED: round3 total=192 (丢 48) — 旧毒丸残留, 上次 import 的半初始化对象还在进程里"))
msgs.append(M("assistant", "测试进程复用, 毒丸对象是上个 test 的。得在 conftest 里每 test 前清 _instance。", "tool: read_file tests/conftest.py"))
msgs.append(M("tool", "conftest 有 _hermetic_environment fixture 但没清 vector_store._instance"))
msgs.append(M("assistant", "加 fixture: yield 后 vector_store._instance=None。", "tool: edit_file tests/conftest.py"))
msgs.append(M("tool", "diff: + _instance_backup=vector_store._instance; vector_store._instance=None; yield; vector_store._instance=_instance_backup"))
msgs.append(M("assistant", "重跑 5 轮 240。", "tool: execute_shell 'pytest tests/test_vector_buffer_atexit_flush.py -v'"))
msgs.append(M("tool", "5 轮: 240/240 全绿 in 2.3s"))
msgs.append(M("user", "再跑全量 regress 确认没连带。"))
msgs.append(M("assistant", "跑全套。", "tool: execute_shell 'scripts/run_tests.sh'"))
msgs.append(M("tool", "80 files ... 1 flaky: test_scale_shape.py (自动重试 1 次过)"))
msgs.append(M("assistant", "全绿, 只有已知 flaky 的 scale_shape 重试过。root cause 是毒丸半初始化对象 + flush 不重试。", ""))
msgs.append(M("user", "提交吧, 带回归测试。"))
msgs.append(M("assistant", "commit。", "tool: git commit 'fix(vector_memory): 毒丸半初始化单例 + flush 不重试'"))
msgs.append(M("tool", "[main 1a2b3c4] fix(vector_memory): ... 3 files changed, 守卫 tests/test_vector_buffer_atexit_flush.py 已含"))
msgs.append(M("assistant", "提交完成。回归守卫 test_vector_buffer_atexit_flush.py 已在 tests/ 里, 5 轮 240 全绿。", ""))

print(f"构造对话: {len(msgs)} 条消息")
pre = count_messages_tokens(msgs)
print(f"压缩前 token: {pre}")
print("=" * 70)

l3 = L3LLMCompaction(model_limit=8000, compact_threshold=0.3, force_threshold=0.4)
res = l3.compact(msgs, force=True, compact_type="base")

post = res["post_compact_token_count"]
summary = res["summary_text"]
saved = pre - post

print(f"压缩后 token: {post}  (boundary marker + 摘要 + 保留最近 6 条原文)")
print(f"节省: {saved} tokens  压缩率: {saved/pre*100:.0f}%  ({'✅ 转正' if saved>0 else '❌ 仍为负'})")
print(f"摘要字数(中文字符): {len(summary)}")
print("=" * 70)
print("=== 真实 LLM 摘要原文 (无字数限制) ===")
print(summary)
print("=" * 70)

# 关键事实保留检查
facts = {
    "毒丸半初始化单例": "毒丸" in summary or "半初始化" in summary or "_initialized" in summary,
    "flush 不重试根因": "不重试" in summary or "reconnect" in summary or "retry" in summary,
    "LocalDB 吞异常": "pass" in summary or "吞" in summary or "None" in summary or "LocalDB" in summary,
    "修 ① 允许重试": "重试" in summary or "重新构造" in summary,
    "conftest 清 _instance": "conftest" in summary or "_instance" in summary,
    "5轮240全绿": "240" in summary,
    "全量regress绿": "regress" in summary or "全量" in summary or "80" in summary,
    "commit 已提交": "commit" in summary or "1a2b3c4" in summary,
}
print("=== 关键事实保留检查 ===")
for k, v in facts.items():
    print(f"  {'✅' if v else '❌'} {k}")
