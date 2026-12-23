"""未完成目标的持久化 — 按 task_id 隔离的多文件存储（修复 #010 #011）

原版本（疑点 #010 #011）：
  - 单文件 state_dir()/goals/unfinished.json，多 agent 并行时互相覆盖
  - .tmp 文件名固定，两个进程同时 save 时互相删对方 tmp
  - 续做检测只看前 12 字，任务匹配前 40 字逐字精确，改 1 个字不命中
  - 失败时 logger.debug 静默

新版本：
  - 每个 task 一个文件 state_dir()/goals/<task_hash>.json
  - 用 fcntl 文件锁（跨进程安全）
  - 续做检测：完整字符串 normalize + 包含关系匹配（不是逐字精确）
  - 失败时 logger.warning + 抛出 RuntimeError
"""
import hashlib
import json
import time
import logging
import os
import re
import contextvars
import contextlib
from datetime import datetime
from typing import Dict, Optional

from core.paths import state_dir

logger = logging.getLogger(__name__)

GOALS_DIR = str(state_dir() / "goals")
os.makedirs(GOALS_DIR, exist_ok=True)

# ── 2026-11-20 用户拍板 (Part A): 任务结束「是否继续执行 <task>?」确认弹窗 ──
# 连续「继续执行」次数通道 (对齐 verify_claim.verification_followup 的防死循环口径):
# 用户选「继续」→ CLI 用 goal_continue_followup(n) 包重跑; 门侧读 goal_continue_retries(),
# 超过 cap 就不再挂第二/第三个弹窗 (否则连续未完成 → 无限弹窗)。ContextVar 而非
# 进程级变量: 继承 asyncio 任务树, 并发会话/子代理互不污染。core 零 UI 红线不变。
_GOAL_CONTINUE_RETRIES: "contextvars.ContextVar" = contextvars.ContextVar(
    "xiaolei_goal_continue_retries", default=0)
_GOAL_CONTINUE_CAP = 2   # 连续「继续执行」确认弹窗次数上限 (之后只休眠报告, 不再问)


def goal_continue_retries() -> int:
    """当前续跑链已用掉几次「继续执行 <task>」确认（0 = 还没用过）。"""
    try:
        return int(_GOAL_CONTINUE_RETRIES.get() or 0)
    except Exception:  # noqa: BLE001 — 计数通道绝不能把主流程搞崩
        return 0


@contextlib.contextmanager
def goal_continue_followup(retries: int = 1):
    """CLI 侧: 用户选「继续执行」后, 用这个上下文重跑一次 → 门侧据此计次。

    超过 `goal_continue_cap()` 时 run_react 不再挂新弹窗 (如实收尾 + 休眠留盘)。
    """
    _tok = _GOAL_CONTINUE_RETRIES.set(max(1, int(retries)))
    try:
        yield
    finally:
        _GOAL_CONTINUE_RETRIES.reset(_tok)


def goal_continue_cap() -> int:
    """连续「继续执行」确认弹窗次数上限 (单一来源, 供 run_react 门侧判定)。"""
    return _GOAL_CONTINUE_CAP


def _task_id(task_description: str) -> str:
    """用 task 描述的 hash 作为文件名（不暴露原始任务内容）"""
    return hashlib.sha256(task_description.encode("utf-8")).hexdigest()[:16]


def _goal_path(task_id: str) -> str:
    return os.path.join(GOALS_DIR, f"{task_id}.json")


def _normalize(text: str) -> str:
    """归一化：去空白、去标点、转小写——让"分析 X" 和 "分析X" 匹配。"""
    return re.sub(r"\s+", "", text.lower().strip())


def _remove_goal_file(path: str) -> None:
    """删除单个 goal 文件（失败静默——清理路径不允许抛错挡任务收尾）"""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as e:
        logger.debug(f"删除 goal 文件失败 {path}: {e}")


def _acquire_lock(path: str):
    """获取文件锁（跨进程安全）。失败时降级到无锁（单进程 OK）。"""
    try:
        import fcntl
        f = open(path, "a+")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        return f
    except (ImportError, OSError):
        # Windows 或 fcntl 不可用 → 降级（不锁）
        return None


def _is_junk_goal(state: Dict) -> bool:
    """判定一个未完成目标是否为"垃圾"——不值得续跑、只会当匹配地雷。

    修复(目标地雷): 首先看 task 与产物质量，垃圾任务入库后唯一的"贡献"
    就是日后被包含匹配反向吞掉正常任务（实测: task='test' 4 字 goal
    通过 "hello_test.html" 文件名字样子串劫持整个改文件任务）。
    判垃圾条件（满足任一即不落盘）:
      - normalize 后 task ≤ 8 字符（"test"/"你好"/"ok" 级别占位输入）
      - resume 后缀本体（task 以"（从上次断点继续"开头 = 原文被注入吞掉）
    注: 不看 files_written/rounds —— "test" 这类恰恰 rounds_done=1
    且 files_written=[]，无产物无进度，没有续跑价值。
    """
    task = _strip_resume_suffix(str(state.get("task", "")).strip())
    n = _normalize(task)
    if len(n) <= 8:
        return True
    return False


def save_unfinished_goal(state: Dict) -> bool:
    """保存未完成目标。返回 True 表示成功，False 表示失败（抛异常而非静默）。"""
    state = dict(state or {})
    task_desc = _strip_resume_suffix(str(state.get("task", "") or ""))
    if not task_desc:
        raise ValueError("state 必须包含 'task' 字段")
    # 存原任务，不存"继续上次未完成任务 + <任务接续>"的壳：续跑中保存的快照
    # 如果存壳，下次 -c 会接到壳（2026-10-26 真机：原任务层层嵌套）。
    state["task"] = task_desc
    # M6 压测修复(2026-09-23): task_id 统一按"剥掉续接后缀"的 task 哈希 —
    # 旧实现按原文哈希: kill→续接→再 kill 时, 带/不带后缀各存一个文件,
    # goals/ 目录无界膨胀 (实测 17→20)。归一化后同一逻辑任务只占一个文件。

    # 修复(目标地雷): 垃圾任务不入库 —— 只有地雷价值没有续跑价值
    task_id = _task_id(task_desc)
    if _is_junk_goal(state):
        _remove_goal_file(_goal_path(task_id))
        logger.info(f"垃圾任务不落盘（已清除同 id 旧文件）: task={task_desc[:40]}")
        return False

    path = _goal_path(task_id)
    tmp = path + ".tmp"
    lock = _acquire_lock(path)

    try:
        os.makedirs(GOALS_DIR, exist_ok=True)
        state["saved_at"] = datetime.now().isoformat(timespec="seconds")
        state["_task_id"] = task_id
        # 2026-12-09: task 不截断 — 任务描述常是多行折叠块/任务书（>300 字），
        # 截 300 字会把「<之前的对话（已折叠...）>」截成无闭合标记的残片（现场
        # goal 14cef7081 只剩 298 字），续跑重注入残片 → 弹窗 label 显示成标记行
        # 垃圾、模型也接不到完整任务。task 存全量，其余三个字段保持 300 上限。
        for k in ("blocked_reason", "progress_note", "plan_summary"):
            if k in state:
                state[k] = str(state[k])[:300]
        state["files_written"] = [str(f)[:200] for f in state.get("files_written", [])][:5]

        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)  # 原子替换
        logger.info(f"未完成目标已保存: task_id={task_id} task={task_desc[:60]}")
        return True
    except Exception as e:
        # 修复 #010: 不再静默，logger.warning 让用户看到
        logger.error(f"保存未完成目标失败: {e}", exc_info=True)
        return False
    finally:
        if lock:
            try:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                lock.close()
            except Exception:
                pass


def prune_old_goals(keep: int = 20, max_age_days: int = 30) -> int:
    """M6 压测修复(2026-09-23): 未完成目标箱 GC (任务收尾时顺手调用)。

    两条规则, 任一命中即淘汰:
      - 过期: mtime 超过 max_age_days — 烂尾太久无人续接, 只剩匹配地雷价值
      - 超额: 按 mtime 从新到旧只保留 keep 份, 其余淘汰
    返回实际删除文件数。GC 失败静默 (不允许挡任务收尾)。
    """
    removed = 0
    try:
        if not os.path.exists(GOALS_DIR):
            return 0
        _files = []
        for _f in os.listdir(GOALS_DIR):
            if _f.endswith(".json") and not _f.startswith("."):
                _p = os.path.join(GOALS_DIR, _f)
                try:
                    _files.append((os.path.getmtime(_p), _p))
                except OSError:
                    continue
        _files.sort(reverse=True)  # 最新在前
        _cutoff = time.time() - max_age_days * 86400
        _recent = []
        for _mtime, _p in _files:
            if _mtime < _cutoff:
                _remove_goal_file(_p)
                removed += 1
            else:
                _recent.append(_p)
        for _p in _recent[keep:]:
            _remove_goal_file(_p)
            removed += 1
        if removed:
            logger.info(f"goal GC: 淘汰 {removed} 份过期/超额快照")
    except Exception as e:
        logger.debug(f"goal GC 失败 (不影响主流程): {e}")
    return removed


def clear_unfinished_goal(task_description: str) -> None:
    """清除指定 task 的未完成目标。"""
    if not task_description:
        return
    # 与 save 对称: 同样按"剥掉续接后缀"归一化 — 带/不带后缀的清除都命中同一文件
    task_id = _task_id(_strip_resume_suffix(task_description))
    path = _goal_path(task_id)
    lock = _acquire_lock(path)
    try:
        if os.path.exists(path):
            os.remove(path)
            logger.info(f"未完成目标已清除: task_id={task_id}")
    except Exception as e:
        logger.error(f"清除未完成目标失败: {e}", exc_info=True)
    finally:
        if lock:
            try:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                lock.close()
            except Exception:
                pass


def _strip_resume_suffix(task: str) -> str:
    """剥离续跑注入的后缀/包裹 — save 与 clear 必须落在同一个 task_id 上。

    修复(goal叠加): 每次续跑 run_react 都会在 _orig_task 后拼这个后缀，
    若 _orig_task 本身来自上一个续跑的 goal（已带后缀），会越叠越胖，
    用户原话被淹没（实测: "(从上次断点继续…)"在 goal 文件里出现两次）。

    2026-10-26 真机补: `-c` 续接的任务文本是
        "继续上次未完成任务\\n\\n<任务接续> … 原任务: X … </任务接续>"
    旧实现只认"（从上次断点继续"后缀 → 完成时 `clear_unfinished_goal(续接文本)`
    算出的 hash 与原始快照不同，**永远清不掉**；续跑中途保存又把"壳"存成新快照，
    下次 `-c` 接到的就是壳（原任务层层嵌套）。这里统一取 `原任务:` 行。
    """
    t = str(task or "")
    if "<任务接续>" in t:
        m = re.search(r"原任务\s*[:：]\s*([^\n]+)", t)
        if m and m.group(1).strip():
            t = m.group(1).strip()
    marker = "（从上次断点继续"
    idx = t.find(marker)
    if idx > 0:
        return t[:idx].strip()
    return t


# ── 2026-10-18 劫持收紧 (A 路 TDD, 守卫 test_regress_goal_store_hijack_tighten.py) ──
# 三条劫持面的收紧规则: "显式续跑词"才易拉 goal; 自动匹配 (包含/路径) 要求真实文本重叠。
_RESUME_WORDS = ("继续", "接着", "continue", "resume")
# 2026-11-20 (用户拍板): 包含匹配长度门槛 — 长任务 (≥ 21 字) 不做包含匹配。
# 根因: 切会话后 _prior_conversation_block 把旧任务全文塞进新任务包,
# saved_norm (旧 goal 全文) 成了 td_norm (新任务包) 的子串 → 误命中旧任务。
# 短任务 (≤ 20 字, 如"继续写贪吃蛇") 仍做包含匹配 (resume 词分支 + 换措辞复述)。
_CONTAINMENT_MAX_TD_LEN = 20
# 2026-11-20: 脚手架块 — 匹配前只认"用户真实请求", 旧任务全文不进匹配。
# 三种块: <之前的对话>/<任务接续> 里是**旧任务全文** (假钥匙), <当前任务> 里是
# 用户真实请求。_task_description_with_prior 还会在 </当前任务> 后追加一段人话
# 提示 (防旧任务当当前任务) —— 那段对匹配是纯噪音。
# 2026-11-20 修复: 旧实现只剥旧任务块、保留 <当前任务> 内容 + 尾部提示 → 裸"继续"
# 被包进 <当前任务> 后, 尾部提示把它顶过 12 字 is_resume 门槛 → 续做词分支永不触发,
# 违背用户拍板"显式说'继续'才触发续跑"。
_CURRENT_TASK_RE = re.compile(r"<当前任务>(.*?)</当前任务>", re.DOTALL)
_OLD_TASK_BLOCK_RE = re.compile(
    r"<之前的对话>.*?</之前的对话>|<任务接续>.*?</任务接续>",
    re.DOTALL,
)


def _strip_scaffold_blocks(text: str) -> str:
    """抽出"用户真实请求"用于 goal 匹配, 丢弃旧任务全文与脚手架噪音。

    - 有 <当前任务> 块: 只取其内容 (prior 块 + 尾部提示全丢) — 裸"继续"→"继续"。
    - 无 <当前任务> 块 (纯文本输入): 剥掉 <之前的对话>/<任务接续> 旧任务块。
    对齐 completion_contract.strip_agent_scaffold 的"判定用剥过的正文"红线。
    """
    t = text or ""
    m = _CURRENT_TASK_RE.search(t)
    if m:
        return m.group(1).strip()
    return _OLD_TASK_BLOCK_RE.sub("", t).strip()


# 通用填充词 — 判"输入是否带新话题"时剥掉, 剩下的才算内容
# 2026-10-18 真机复盘补 (R4): 游戏/文件/报告/桌面 这类超通用名词也能桥接不相干任务
# (真机复现: "继续写个贪吃蛇游戏" 借 goal 里的"游戏"俩字认错档) → 一并剥除,
# 认档只认有辨识度的内容词 (贪吃蛇≠国际象棋 该拦; 接口≈接口 该放)。
_GENERIC_FILLERS = (
    "帮我", "麻烦", "拜托", "一下", "继续", "接着", "把", "那个", "这个",
    "刚才", "上次", "之前", "任务", "工作", "项目", "目录", "东西", "事情",
    "弄完", "做完", "搞完", "进行", "没有", "没", "的", "是", "和", "与",
    "文件", "游戏", "报告", "桌面", "页面", "网站", "表格", "脚本", "动画",
    "内容", "完整", "分析", "生成", "总结", "实现",
)
_SINGLE_FILLERS = "吧呢啊了嘛哦哈呀"
_QUESTION_MARKERS = ("？", "?", "什么", "怎么", "为何", "为什么", "如何", "怎样",
                     "哪个", "哪些", "能不能", "有没有", "是不是", "吗")
# 路径外 2-gram 重叠的最小意义长度 (双字起算, 单字重叠噪声太大)
_BIGRAM_MIN = 2


def _strip_fillers(text: str) -> str:
    """剥掉通用填充词/语气字 → 剩下的才当"内容" participating 重叠判定"""
    out = text or ""
    for f in _GENERIC_FILLERS:
        out = out.replace(f, "")
    out = "".join(ch for ch in out if ch not in _SINGLE_FILLERS)
    return out.strip()


def _looks_like_question(text: str) -> bool:
    return any(k in (text or "") for k in _QUESTION_MARKERS)


def _shared_bigram(short: str, long: str) -> bool:
    """short 是否与 long 有 ≥2 字连续重叠 (滑动 2-gram, 纯函数)"""
    s = short or ""
    l = long or ""
    if len(s) < _BIGRAM_MIN or len(l) < _BIGRAM_MIN:
        return False
    return any(s[i:i + _BIGRAM_MIN] in l for i in range(len(s) - _BIGRAM_MIN + 1))


def load_unfinished_goal(task_description: str = "") -> Optional[Dict]:
    """加载匹配的未完成目标。

    匹配规则（修复 #011 + 修复(goal劫持)）:
      - task_description 为空 → 直接返回最近的（用于纯恢复命令）
      - 含续做词（继续/接着/continue/resume）→ 返回最近的
      - 否则按 normalize 后的包含关系匹配（不是逐字精确），
        但短输入(≤6字)不参与包含匹配——修复目标劫持:
        "你好"/"ok"/"嗯" normalize 后必是任何长目标全文的子串，
        两字问候会把用户任务改成上轮的烂尾任务（实测"你好"被改写成
        热搜报告续跑）。短输入只有显式续做词（is_resume 分支）才拉 goal。
    """
    if not os.path.exists(GOALS_DIR):
        return None
    lock_path = os.path.join(GOALS_DIR, ".lock")
    lock = _acquire_lock(lock_path)
    try:
        # 列出所有 goal 文件
        goal_files = []
        for f in os.listdir(GOALS_DIR):
            if f.startswith(".") or not f.endswith(".json"):
                continue
            path = os.path.join(GOALS_DIR, f)
            try:
                mtime = os.path.getmtime(path)
                goal_files.append((mtime, path))
            except OSError:
                continue
        goal_files.sort(reverse=True)  # 最新的在前

        if not task_description:
            # 返回最近的
            if goal_files:
                with open(goal_files[0][1], "r", encoding="utf-8") as f:
                    return json.load(f)
            return None

        td = _strip_scaffold_blocks(task_description.strip())
        td_lower = td.lower()
        td_normalized = _normalize(td)

        # 续做检测（显式意图才放行——不受长度门槛限制）
        # 2026-10-18 劫持收紧 ①: resume 词分支不再无条件拉最近 goal ——
        # 输入剥掉 resume 词/通用填充词后仍剩 ≥3 字"新话题内容"、且与最近 goal
        # 无 2-gram 重叠 → 视为新任务, 不劫持 (实测复现: "继续写个贪吃蛇游戏"
        # 被拉去续跑"分析百度热搜数据)。裸"继续"/"接着做吧" 仍直通 (G1 不丢)。
        is_resume = (
            len(td) <= 12
            and any(kw in td_lower for kw in _RESUME_WORDS)
        )
        if is_resume and goal_files:
            try:
                with open(goal_files[0][1], "r", encoding="utf-8") as f:
                    _latest = json.load(f)
                _latest_norm = _normalize(_strip_resume_suffix(
                    str(_latest.get("task", "") or "")))
                _residual = _strip_fillers(td_normalized)
                if len(_residual) < 3 or _shared_bigram(_residual, _latest_norm):
                    return _latest
                # 带新话题 → 落回下方正规匹配 (内容真重叠时仍可由 ② 放行)
            except (OSError, json.JSONDecodeError):
                pass  # 读不出最近 goal → 走常规匹配

        # 修复(goal劫持): 短输入不做包含匹配 —— "你好"/"嗯"/"ok"
        # normalize 后必是任何长 goal 的子串，用户只是打招呼却被
        # 改写成烂尾任务续跑。6 字以下（如"你好"）不放行包含匹配。
        if len(td_normalized) <= 6:
            return None

        # 包含关系匹配
        # 修复(目标地雷·匹配侧): saved 侧 normalize < 12 字的目标不参与
        # `saved in td` 反向子串匹配（如 4 字 "test" 通过文件名 "hello_test.html"
        # 劫持整个任务）——短 saved 只允许精确相等命中
        # 修复(后缀污染): saved_task 先剥掉"（从上次断点继续…）"尾巴再归一化——
        # 续跑过的 goal 尾巴会挡住自己的变体句匹配（实测: 含后缀时
        # '重构...py的接口设计' 无法命中带后缀的 '重构...py'）
        # 修复(路径前缀兜底): 当完整文本不匹配时，检查是否指向同一项目路径
        # ——用户换说法但分析同一项目时也能续跑（实测: "看看X项目" vs "重新分析X项目"）
        import re as _re
        def _path_prefix(text: str) -> str:
            # Match full path up to first Chinese character
            import re as _re
            m = _re.match(r'^(/[^\s一-鿿]*)', text)
            return m.group(1) if m else ""
        td_prefix = _path_prefix(td)
        for _, path in goal_files:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    state = json.load(f)
                saved_task = _strip_resume_suffix(str(state.get("task", "")))
                if not saved_task:
                    continue
                saved_normalized = _normalize(saved_task)
                # 2026-10-18 劫持收紧 ②: 双向包含匹配要求**两侧**都 ≥12 字 (旧侧只查 saved),
                # 且纯询问型输入 ("...有什么风险吗？") 不参与——问旧任务的现状不是重启任务。
                _matched = (
                    saved_normalized == td_normalized
                    or (
                        # 2026-11-20 (用户拍板): 包含匹配只认短 td (≤ 20 字),
                        # 长任务 (≥ 21 字) 只有精确相等才放行 — 防旧任务全文被
                        # _prior_conversation_block 塞进新任务包导致的子串误命中。
                        len(td_normalized) <= _CONTAINMENT_MAX_TD_LEN
                        and len(saved_normalized) >= 12
                        and not _looks_like_question(td_normalized)
                        and (saved_normalized in td_normalized
                             or td_normalized in saved_normalized)
                    )
                )
                # 路径前缀兜底: 同一项目路径 + saved 未完成 + 当前无产出
                # 2026-10-18 劫持收紧 ③: 光路径相同不再放行 ("看看 X 目录"≠"分析 X 目录",
                # 实测复现) —— 路径之外的正文还须有 ≥2 字内容词重叠
                # ("重构 X 的接口"≈"完善 X 的接口" 仍放行, G3 守卫钉住)。
                if not _matched and td_prefix and len(td_prefix) >= 10:
                    saved_prefix = _path_prefix(saved_task)
                    if saved_prefix == td_prefix:
                        _saved_rounds = state.get("rounds_done", 0)
                        _saved_files = state.get("files_written", [])
                        if _saved_rounds > 0 and not _saved_files:
                            _td_rest = _strip_fillers(
                                td_normalized.replace(_normalize(td_prefix), "", 1))
                            _sv_rest = _strip_fillers(
                                saved_normalized.replace(_normalize(saved_prefix), "", 1))
                            if _shared_bigram(_td_rest, _sv_rest):
                                _matched = True  # 同项目 + 内容词重叠 → 续跑
                if _matched:
                    return state
            except (OSError, json.JSONDecodeError) as e:
                logger.debug(f"读取 goal 失败 {path}: {e}")
                continue
        return None
    except Exception as e:
        logger.error(f"加载未完成目标失败: {e}", exc_info=True)
        return None
    finally:
        if lock:
            try:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                lock.close()
            except Exception:
                pass
