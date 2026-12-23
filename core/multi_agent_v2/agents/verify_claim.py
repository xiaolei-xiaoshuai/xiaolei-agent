"""「已验证」口头声称门 + 验证器证据门 (2026-10-21, 2026-10-24 扩展)。

## 真实事故 1 (2026-10-21)

任务明确要求"写完用 read_file 读回来确认内容"。模型写完交付物直接
`update_goal(complete)`，最终答复写"✅ 已写入并验证通过（65 字节）"——
但整个会话**没有任何一次 read_file/运行交付物**。

为什么过门: `update_goal` 的交付物证据门只查"文件存在"；完成文本
"声明完成 + 有实质回答"还会走豁免通道（react_core 完成门
`_agent_declared_complete and _has_substantive_answer`）→ 口头验证畅通无阻。

## 真实事故 2 (2026-10-24 基准题 session 05127a28)

agent 改完 4 处代码，最后跑了 `verify.sh`，输出里是：

```
=== VERIFY ===  === Run A (PYTHONHASHSEED=0) ===
python3: can't open file '/app/pipeline.…'
```

它随后 `update_goal(complete)`，最终答复"全部修复完成，验证通过"。
系统照收 —— 复跑真实验证器是 **9/10**（`cluster_format` FAIL）。

根因：**验证器跑没跑成，账本里没有任何地方消费**。旧门只问"交付物读过/跑过吗"，
跑过 `python3 pipeline.py` 就算"验证过"，验证器失败这件事完全不算数。

## 本模块的两层判定

第一层（改动前就有）：声称「已验证」+ 写过交付物但没 read/run → 催真验证。
第二层（2026-10-24 加）：**验证器运行事实**
  - `verification_runs(ctx)` — 从 tool_results 里认验证器命令（verify.sh /
    pytest / npm test / go test / make test / run_tests.sh …），解析
    "返回码/退出码"、"N/M checks passed"、"N failed"、"can't open file" 等。
  - 最后一次验证器**失败**且失败后没再改文件 → `failed`：硬拦，
    `update_goal(complete)` 直接驳回。
  - 验证器失败后又改过文件 → `stale_failure`：只催一次"改完必须重跑"。
  - 交付物/答复里声称「验证通过 / 测试通过 / checks passed」，但没有
    **改动之后**的通过记录、也没贴验证器输出 → `unbacked_claim`：催证据。

判定口径与 `_check_deliverable_verified` 保持"单一来源"哲学：不另立
"什么算验证过"，只是把"验证器到底跑成了没有"补进同一个账本。

有界：硬类最多催 3 次（stale 只催 1 次），绝不无限循环烧配额；
用尽后主代理侧挂「继续修 / 收手」弹窗（只给 1 次续接），子代理侧直接如实
失败收尾，不是假装成功。
"""

import contextlib
import contextvars
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

MAX_NUDGES = (
    3  # 同会话最多催 3 次; 用尽后挂「继续修/收手」弹窗 (不再静默判死, 2026-11-11)
)

# 与 completion_contract.py 保持一致的 shell 重定向提取逻辑 (Pit 3 修复：统一交付物判定口径)
_SHELL_DEV_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
_SHELL_REDIRECT_RE = re.compile(r"(?<!\d)(>>?)\s*([A-Za-z0-9._~/\-]+)")
_SHELL_TEE_RE = re.compile(r"\btee(?:\s+-a)?\s+([A-Za-z0-9._~/\-]+)")
_SHELL_QUOTE_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
MAX_STALE_NUDGES = 1  # "改完没重跑"只提醒一次, 不判死

# ── 「继续修」续接通道计数 (2026-11-11) ─────────────────────────────────
# 弹窗选「继续」后 CLI 会**另起一次 run_react**（新 ctx），所以计数必须跨 run
# 传递，否则第二次耗尽又弹一次 → 用户被无限弹窗。用 ContextVar 而不是进程级变量:
# 继承 asyncio 任务树（run_react 在同一 task 树里跑），并发会话/子代理互不污染。
# 红线: 这只是个整数通道，core 不 import cli，CLI 侧用 verification_followup() 包一次。
_FOLLOWUP_RETRIES: contextvars.ContextVar[int] = contextvars.ContextVar(
    "xiaolei_verification_followup_retries", default=0
)


def verification_followup_retries() -> int:
    """当前续跑链已用掉几次「继续修」续接（0 = 还没用过）。"""
    try:
        return int(_FOLLOWUP_RETRIES.get() or 0)
    except Exception:  # noqa: BLE001 — 计数通道绝不能把主流程搞崩
        return 0


@contextlib.contextmanager
def verification_followup(retries: int = 1):
    """CLI 侧: 用户选「继续修」后，用这个上下文重跑一次 → 门侧不再二次弹窗。

    只给 1 次（retries>=1 时 `_verification_evidence_gate` /
    `_completion_contract_gate` 直接走原「如实失败」路径）。
    """
    _tok = _FOLLOWUP_RETRIES.set(max(1, int(retries)))
    try:
        yield
    finally:
        _FOLLOWUP_RETRIES.reset(_tok)


# ── 纠正语统一尾巴: 只补缺的, 不得从头重做 (2026-11-09 cdd6e9ae) ────────────
# 现场: 完成契约门 / 验证门只催「请补文件 / 请跑 pytest」, LLM 拿到纠正后把整条
# 链路从头重来一遍（重读已读文件、重跑已跑过的测试），单轮烧掉 9 分钟。
# 这里做成单一来源常量, 三处门（完成契约 / 验证门 failed+stale / 交付物自测）
# 一律**追加在旧文案之后** —— 旧文案保留, 既有守卫按原文断言的语义不变。
ONLY_MISSING_PARTS_HINT = (
    "\n\n【只补缺的，不得从头重做】本回合已完成的步骤都记在工具流水里"
    "（读过的文件、跑过的工具/验证器一律算已完成）：不要重读已读过的文件，"
    "不要重跑已经跑过的工具或验证器，只补上面点名缺少的那部分，补完立即收尾。"
)

# ── 类 1: 「已验证」口头声称（旧口径, 与 read/run 证据配对）──
# 只收"明确说已做验证"的短语, 宁可漏也不滥收
# ("应该没问题"这类不确定语气不算声称, 不催)
#
# 2026-10-31 现场 (074336_general 八数码): 子代理只调了 write_file + update_goal,
# 正文写「**自检结论**：… / **验证过的关键点**：document.getElementById…均存在」,
# 交付物从头到尾没回读、没运行。上面这套老措辞一个都没命中 ("验证过的"不是
# "已验证", "自检结论"不是"验证通过") → 声称门漏网, 最后由"读取完整性"旁路兜底,
# 用户看到的是"文件明明写好了却 ✗ 未完成"。这里补齐中文里最常见的**过去式**声称。
_VERIFY_CLAIM_RE = re.compile(
    r"(已验证|验证通过|验证无误|校验通过|校验无误|已回读|读回确认|回读确认|"
    r"读取并确认|已读取并|运行成功|执行成功并核对|"
    r"验证过|核对过|已核对|回读验证|自检(?:结论|通过|完成|过)|"
    r"verified\s*(?:\s|ok|pass|successfully)?(?![-_a-z]))",
    re.I,
)

# ── 类 2: 验证器命令识别（2026-12-11 已删除命令名正则）─────────────────
# 不再基于命令名字（verify.sh / pytest / npm test / run_tests.sh …）来判定
# 什么是"验证器命令"。旧 `_VERIFIER_CMD_RE` / `_JS_TEST_CMD_RE` 两条白名单
# 正则已删除：`python3 validate.py` 这类自带 `__main__` 自测的脚本，只要
# 真跑通过了（verification_verdict 对输出做实质判定：退出码 / pass-fail
# 证据 / 硬失败），就应该被验证器证据门认可。
# 真正的 pass/fail 判定交给 `verification_verdict`；这里不再卡命令名字。

_EXIT_CODE_RE = re.compile(r"(?:返回码|退出码)\s*[:：]?\s*(-?\d+)")
_CHECKS_SUMMARY_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s*checks?\s+passed", re.I)
# 2026-11-21 多 agent 任务现场: QA 把 `32/32 PASS` 的 Node 实跑输出写进
# qa_report.md, 却仍被判 unbacked hard（连催 2 轮 + failover 重派）—— 旧口径
# 只认 "N/N checks passed" / "N passed"，不认 JS/TS 生态最常见的计数格式。
_FRACTION_PASS_RE = re.compile(
    r"(?<![\d/])(\d+)\s*/\s*(\d+)\s*(?:tests?\s*|checks?\s*)?(?:PASS(?:ED)?|通过)",
    re.I,
)
_TESTS_PASSED_RE = re.compile(r"(?<![\d/])(\d+)\s+tests?\s+PASS(?:ED)?\b", re.I)
_PASSED_COUNT_RE = re.compile(r"(?<![\d/])(\d+)\s+passed\b", re.I)
_FAILED_COUNT_RE = re.compile(r"(\d+)\s+(?:failed|errors?|error)\b", re.I)
# 2026-12-14 修复(b96676a9 C): 权限/ShellGuard 阻断的中文文案 —— 这类命令压根没执行,
# 不是"验证器跑挂"。只认这些明确的阻断标记, 不碰英文 "permission denied"(那是真失败)。
_SECURITY_BLOCK_RE = re.compile(
    r"命令被安全策略阻止|权限禁止清单内|已禁止执行|不询问也不会执行"
    r"|高危命令已被 ShellGuard 拦截|permission_denied_by_user",
    re.I,
)
_HARD_FAIL_RE = re.compile(
    r"traceback \(most recent call last\)"
    r"|no such file or directory|can't open file|command not found"
    r"|module not found|syntaxerror|permission denied"
    r"|执行超时|pipeline crashed",
    re.I,
)
_ALL_PASS_RE = re.compile(r"all\s+tests?\s+pass(?:ed)?", re.I)

# 脚本自测的通过标记（2026-11-05 run 1793846293 现场）。
# `python3 fib.py` 这类自测的通过证据不是 pytest 的 `N passed`，而是
# `全部 assert 校验通过 ✅` / `EXIT=0` / `退出码 0`。旧口径一概不认，于是
# 模型把**真实输出**原样贴出来，验证证据门仍判「没贴输出」→ 每节点白催两轮。
_EXIT_ZERO_RE = re.compile(
    r"(?:\bEXIT\s*[=:]\s*0\b|(?:退出码|返回码)\s*[:：]?\s*0\b)", re.I
)
_SELFTEST_PASS_LINE_RE = re.compile(
    r"assert[^\n。；;]{0,24}?(?:校验)?\s*(?:通过|passed)", re.I
)

# 我们自己的 postcondition 回执（write_file 成功后由工具打印）。
# 模型把它原样引用在答复里（"系统校验结果：✅ 交付物验证通过！"）不是它自己的
# 验证主张 —— 2026-11-05 现场 readme_doc 因此被判 unbacked_claim。
_SYSTEM_ECHO_RE = re.compile(r"交付物验证通过|结构/语法有效")


def _mask_system_echo(text: str) -> str:
    """抹掉系统回执原文，避免引用被当成模型自己的验证声称。"""
    return _SYSTEM_ECHO_RE.sub("〔系统回执〕", str(text or ""))


# ── 类 3: 体系型验证声称（必须配验证器输出, 不能只靠"我读过"）──
_SUITE_CLAIM_RE = re.compile(
    r"(?:验证|校验|检查|测试|自测)\s*(?:已)?\s*(?:全部|均|都)?\s*(?:通过|成功)"
    r"|(?:全部|所有|各项)\s*(?:测试|检查|校验|验证)?\s*(?:通过|成功)"
    r"|checks?\s+pass(?:ed)?"
    r"|all\s+tests?\s+pass(?:ed)?"
    r"|tests?\s+pass(?:ed)?",
    re.I,
)
_NEGATION_PREFIX = ("未", "没", "不", "无", "非", "尚未", "无法", "还没")


def claims_verification(reply_text: str) -> bool:
    """答复文本里是否出现明确的验证类声称（旧口径）。

    2026-10-31: 加否定前缀守卫 —— 「没有验证过 / 未核对 / 不打算自检」不是声称,
    不该催 (否则模型如实说"没验证"反被要求去验证, 逻辑倒置)。
    """
    t = reply_text or ""
    for m in _VERIFY_CLAIM_RE.finditer(t):
        prefix = t[max(0, m.start() - 4) : m.start()]
        if any(neg in prefix for neg in _NEGATION_PREFIX):
            continue
        return True
    return False


def claims_suite_verification(text: str) -> bool:
    """是否声称「测试/验证/检查通过」—— 这类声称必须拿验证器输出才能兜住。"""
    t = text or ""
    for m in _SUITE_CLAIM_RE.finditer(t):
        prefix = t[max(0, m.start() - 4) : m.start()]
        if any(neg in prefix for neg in _NEGATION_PREFIX):
            continue
        return True
    return False


# ── 工具结果文本提取 ─────────────────────────────────────────────────


def _tool_text(result: Dict[str, Any]) -> str:
    """从 tool_results 单条里取可读文本（兼容 content 列表 / 纯字符串 / 旧格式）。

    红线：只返回工具输出本身的可读文本；取不到的形状一律返回 ""，绝不
    `str(整个条目)` —— 那会把 tool_call/arguments 的 dict repr 泄进验证证据
    （卡片【验证】脚注渲染成 `{'tool_call': ...` 被 200 字切一半），且 repr 里
    内嵌的命令文字会让「退出码 0」正则误判成 pass。2026-12-14《我的市长父亲》
    现场：最后一条 shell 的 result 载荷丢了形状 → 证据行变成整条 entry 的 repr。
    """
    if isinstance(result, str):
        return result
    r = (result or {}).get("result")
    if isinstance(r, str):
        return r
    if isinstance(r, dict):
        content = r.get("content")
        if isinstance(content, str):
            # content 直接是纯字符串（个别 executor 路径），它本身就是输出
            return content
        if isinstance(content, list):
            parts: List[str] = []
            for c in content:
                if isinstance(c, dict) and "text" in c:
                    parts.append(str(c.get("text") or ""))
                elif isinstance(c, str):
                    parts.append(c)
            if parts:
                return "\n".join(parts)
        for key in ("text", "output", "stdout", "data"):
            if isinstance(r.get(key), str):
                return r[key]
    # 旧格式：条目顶层直接挂 data/output（没有 result 键）
    for key in ("data", "output", "stdout"):
        if isinstance((result or {}).get(key), str):
            return (result or {})[key]
    # 取不到可读文本 → ""，绝不 str(整个条目)（防 dict repr 泄漏进验证证据）
    return ""


def _args_of(result: Dict[str, Any]) -> Dict[str, Any]:
    tc = (result or {}).get("tool_call") or {}
    args = tc.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    return args if isinstance(args, dict) else {}


# 引号里出现 `|verify` 时会被 `_VERIFIER_CMD_RE` 的 `(?:^|[;&|]\s*)` 当成命令词
# (`grep -E '(test|spec|check|verify)'` 现场事故: grep 无匹配返回 1 被读成
# "验证器失败" → 完成被拒)。分类前把"不是命令本体"的引号段屏蔽掉:
# `bash -c "pytest"` 这种例外保留 (引号里就是命令)。
_QUOTED_SEGMENT_RE = re.compile(r"""(['"])((?:\\.|(?!\1).)*)\1""", re.S)
_CMD_STRING_LEAD_RE = re.compile(
    r"(?:^|[;&|])\s*(?:bash|sh|zsh|python[\d.]*)\s+"
    r"(?:-{1,2}[\w-]+\s+)*-{1,2}[\w-]*c\s*$",
    re.I,
)
# 只屏蔽"像正则/通配模式"的引号段 (含 | ( ) { } * + ? [ ] 的)。
# 普通引号参数要保留: `bash "/path/to/verify.sh"` 是真实验证器调用
# (基准实跑的原样命令, 见 test_regress_verifier_failed_blocks_complete)。
_PATTERNISH_RE = re.compile(r"[|(){}\]\[*+?]")


def _mask_non_command_quotes(command: str) -> str:
    """把"像模式的"引号内容替换成空格（保持长度/位置不变）。

    `sh -c "..."` 的引号是命令本体 → 保留外层，但**内部**再按普通规则屏蔽
    (否则 `bash -c "grep -E '(a|verify)'"` 又会把 `|verify` 当命令词)。
    """

    def _mask(text: str, allow_cmd_string: bool) -> str:
        def _repl(m: re.Match) -> str:
            if allow_cmd_string and _CMD_STRING_LEAD_RE.search(text[: m.start()]):
                inner = _mask(m.group(2) or "", False)
                return m.group(1) + inner + m.group(1)
            if not _PATTERNISH_RE.search(m.group(2) or ""):
                return m.group(0)
            return " " * (m.end() - m.start())

        return _QUOTED_SEGMENT_RE.sub(_repl, text)

    return _mask(command, True)


_MAX_CMD_STRING_DEPTH = 3  # `bash -c "bash -c '...'"` 最多剥 3 层

# ── 被拒的验证动作豁免 (2026-11-13 八数码现场) ──────────────────────────
# 八数码 seq 38: 模型想跑 `node -e "..."` 自检 JS 语法，被用户拒了
# (permission_denied_by_user, 零副作用)。模型在收尾总结里写"刚才想用 node
# 自检但被拒了" —— 旧口径把这条**被拒的验证动作**记成"未验证"，八数码看着
# 像"又失败了"（围棋没试 shell 验证反而看着干净）。
#
# 口径: 区分**被拒的验证动作**（node/grep/wc/ls 解析类，零副作用）和
# **被拒的副作用动作**（rm/write/curl 外发类）。前者不影响交付判定 ——
# 用户拒了只读自检，不等于"交付失败"。这里给 `verification_issue` 提供
# "本会话有被拒验证动作"的事实，让收尾文案别把被拒自检渲染成失败证据。
#
# 识别判据（宁漏勿误杀）:
#   ① tool_results 里有 success=False + permission_denied_by_user=True 的
#     execute_shell；
#   ② 命令是**只读验证类**（node/grep/wc/ls/cat/python 解析，不含 rm/mv/
#     curl 外发/写操作）；
#   ③ 命令里带本会话 write_file 过的交付物文件名（证明是"在验证交付物"）。
# 满足 ①②③ → 该交付物有"被拒验证动作"事实，收尾文案豁免。
_VERIFICATION_DENIAL_RE = re.compile(
    r"node\s+(?:-e|--check)|\bgrep\s|\bwc\s|\bls\s|\bcat\s"
    r"|\bpython[\d.]*\s+(?:-c|m\s+\w)|\bpip\s+show\b",
    re.I,
)
# 副作用动作标记（命中任一则不算"只读验证"，豁免失效）。
# 注意: 不含 \bwrite\b —— `index.html` 等交付物文件名/内容里常有 "write"
# 字样 (grep -c 自检输出里就有)，会把 grep 自检误判成副作用而漏豁免。
# 重定向判据 `>\s` 要 `>` 后跟**空白**才算 (真重定向) —— `>"` 是 grep 引号
# 参数里的字面 `>` (如 `grep -c "</html>"`), 不是重定向, 不误杀。
# 真正的写副作用靠 rm/mv/cp/curl/wget/重定向/tee 这些**命令词**识别。
_SIDE_EFFECT_RE = re.compile(
    r"\brm\s|\bmv\s|\bcp\s|\bcurl\s|\bwget\s" r"|>\s|\btee\b|\bunlink\b|\btruncate\b",
    re.I,
)


def _denied_verification_actions(ctx) -> List[Dict[str, Any]]:
    """本会话被用户拒掉的**只读验证动作**清单（命令 + 交付物 basename）。

    返回: [{"command": ..., "target": <basename or ''>}, ...]
    空列表 = 无被拒验证动作（不影响交付判定）。
    """
    out: List[Dict[str, Any]] = []
    # 先收集本会话 write_file 过的交付物 basename（验证动作要指向它们）
    written_basenames: List[str] = []
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") in ("write_file", "edit_file"):
            args = _args_of(r)
            p = str(args.get("path") or "")
            if p:
                _bn = os.path.basename(p)
                if _bn and _bn not in written_basenames:
                    written_basenames.append(_bn)
    if not written_basenames:
        return out
    for r in getattr(ctx, "tool_results", None) or []:
        if (r or {}).get("success") is not False:
            continue
        # permission_denied_by_user 在 result dict 顶层或 result.result 里
        _res = r.get("result")
        _denied = False
        if isinstance(_res, dict):
            _denied = bool(_res.get("permission_denied_by_user"))
        if not _denied:
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("execute_shell", "execute_python"):
            continue
        args = _args_of(r)
        cmd = str(args.get("command") or args.get("code") or "")
        if not cmd:
            continue
        # ② 只读验证类（不含副作用动作）
        if not _VERIFICATION_DENIAL_RE.search(cmd):
            continue
        if _SIDE_EFFECT_RE.search(cmd):
            continue
        # ③ 指向本会话交付物 —— basename **精确**出现在命令里才算 (防
        # `node --check /tmp/other_file.js` 误豁免：other_file.js ≠ index.html)
        target = next(
            (b for b in written_basenames if re.search(re.escape(b), cmd)), ""
        )
        if not target:
            continue
        out.append({"command": cmd[:300], "target": target})
    return out


def has_denied_verification_action(ctx) -> bool:
    """本会话是否有被用户拒掉的只读验证动作（八数码 seq 38 口径）。

    True → 收尾文案别把"被拒自检"渲染成失败证据；交付判定不受影响。
    纯内存判定（只读 tool_results），不落盘、不读文件，hermetic。
    """
    return bool(_denied_verification_actions(ctx))


def _command_candidates(command: str, depth: int = 0) -> list:
    """命令本体 + 每个 `sh -c "..."` 引号里的内容（递归，限深）。

    嵌套写法 `bash -c "bash -c 'pytest -q'"` 光看外层是认不出的（`pytest` 既不在
    行首、也不在 `;|&` 之后）—— 把每层命令串单独当命令再判一次，就不会漏判。
    """
    out = [command]
    if depth >= _MAX_CMD_STRING_DEPTH:
        return out
    for m in _QUOTED_SEGMENT_RE.finditer(command):
        if not _CMD_STRING_LEAD_RE.search(command[: m.start()]):
            continue
        inner = (m.group(2) or "").strip()
        if inner:
            out.extend(_command_candidates(inner, depth + 1))
    return out


def is_verifier_command(command: str) -> bool:
    """不再基于命令名字正则匹配。

    2026-12-11: `_VERIFIER_CMD_RE` / `_JS_TEST_CMD_RE` 已删除。什么是"验证器
    命令"不再靠命令名字白名单卡，而是靠 `verification_verdict` 对工具结果
    的实质判定（退出码 / pass-fail 证据 / 硬失败）。这里只负责放行：任何
    execute_shell / execute_python 命令都进入 verdict 判定流程，True/None/False
    都由 verdict 层决定。
    """
    return True


def _evidence_line(text: str) -> str:
    """挑一行最能说明结论的证据（供注入给模型 / 报错文案）。"""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    for ln in lines:
        if _CHECKS_SUMMARY_RE.search(ln):
            return ln[:200]
    for ln in lines:
        if _HARD_FAIL_RE.search(ln):
            return ln[:200]
    for ln in lines:
        if re.search(r"\b\d+\s+(?:passed|failed|errors?)\b", ln, re.I):
            return ln[:200]
    for ln in lines:
        if _EXIT_CODE_RE.search(ln):
            return ln[:200]
    return lines[-1][:200] if lines else ""


def verification_verdict(result: Dict[str, Any]) -> tuple:
    """单次验证器运行 → ("pass" | "fail" | None, 证据行)。

    判定顺序刻意让"输出里的硬失败"压过"退出码 0"：
    基准实跑就是外层命令返回 0、验证器自己 `can't open file` 崩掉。

    2026-11-12: 退出码事实（本地 executor 回显「返回码 N」/ 结构化回执 exit_code）
    先于绿色短语判定 —— 脚本 echo 的 "OK: 1/1 checks passed" 只是回显内容,
    exit 1 才是事实。旧实现 _CHECKS_SUMMARY_RE 不看退出码 → 红验证器被 echo
    骗成 verdict=pass → 假完成（非交互 E2E Phase A 暴露）。

    2026-12-14 修复(b96676a9 C): 权限/ShellGuard 阻断的探测命令不是"验证器跑挂",
    是"压根没执行"。这类 success=False 不计 fail, 返回 None(无结论)。
    """
    if (result or {}).get("success") is False:
        _txt = _tool_text(result)
        if _SECURITY_BLOCK_RE.search(_txt):
            return None, ""
        return "fail", _evidence_line(_txt) or "工具执行失败"

    text = _tool_text(result)
    if _HARD_FAIL_RE.search(text):
        return "fail", _evidence_line(text)

    # 2026-11-12: 先取退出码事实 (结构化回执 → 文本回显「返回码/退出码 N」) ——
    # 本地 executor 回显退出码 1 时, 验证器真失败, 脚本 echo 的绿色短语
    # ("OK: 1/1 checks passed" / "0/1 checks passed") 是误导, 一律判 fail。
    _exit_code: Optional[int] = None
    try:
        from core.multi_agent_v2.tools.fact_receipt import exit_code_of as _fact_exit

        _exit_code = _fact_exit(result)
    except Exception:
        _exit_code = None
    if _exit_code is None:
        _m_exit = _EXIT_CODE_RE.search(text)
        if _m_exit:
            try:
                _exit_code = int(_m_exit.group(1))
            except ValueError:
                _exit_code = None

    # 2026-11-21: JS/TS 的 `32/32 PASS` / `32 tests passed`（多 agent QA 现场）——
    # 与 checks 摘要同口径: 退出码事实优先，计数不等判 fail。
    m_fraction = _FRACTION_PASS_RE.search(text)
    if m_fraction:
        try:
            _fp, _ft = int(m_fraction.group(1)), int(m_fraction.group(2))
        except ValueError:
            _fp, _ft = 0, 0
        if _exit_code is not None and _exit_code != 0:
            return "fail", _evidence_line(text)
        return ("pass" if _ft > 0 and _fp == _ft else "fail"), _evidence_line(text)
    if _TESTS_PASSED_RE.search(text):
        if _exit_code is not None and _exit_code != 0:
            return "fail", _evidence_line(text)
        return "pass", _evidence_line(text)

    m = _CHECKS_SUMMARY_RE.search(text)
    if m:
        try:
            passed, total = int(m.group(1)), int(m.group(2))
        except ValueError:
            passed = total = 0
        if _exit_code is not None and _exit_code != 0:
            return "fail", _evidence_line(text)
        return ("pass" if passed == total else "fail"), _evidence_line(text)

    # 大写 FAIL/FAILED = 验证器逐项判负（小写 "0 failed" 走下面的计数分支）
    if re.search(r"\bFAIL(?:ED)?\b", text):
        return "fail", _evidence_line(text)

    fails = []
    for raw in _FAILED_COUNT_RE.findall(text):
        try:
            fails.append(int(raw))
        except ValueError:
            pass
    if any(f > 0 for f in fails):
        return "fail", _evidence_line(text)

    # 2026-11-12: 退出码事实已在上文提取 —— 非 0 直接判 fail (绿短语压不过事实)。
    if _exit_code is not None and _exit_code != 0:
        return "fail", _evidence_line(text)

    if _ALL_PASS_RE.search(text):
        return "pass", _evidence_line(text)
    if any(int(p) > 0 for p in _PASSED_COUNT_RE.findall(text) if str(p).isdigit()):
        return "pass", _evidence_line(text)
    if _exit_code == 0:
        return "pass", _evidence_line(text)
    return None, ""


def verification_runs(tool_results) -> List[Dict[str, Any]]:
    """本会话所有验证器运行（按发生顺序）。

    不再按命令名字白名单过滤：对每条 execute_shell / execute_python 运行都
    跑 `verification_verdict`，记录其 verdict（pass / fail / None）。verdict
    为 None 的命令（如 `ls` / `cat` / 无 pass-fail 信号的 `python3 -m pytest`）
    仍会进入结果，供上层按需回退渲染；真正的 pass/fail 判定由
    `latest_verification` 负责（它会跳过 None）。
    """
    out: List[Dict[str, Any]] = []
    for idx, r in enumerate(list(tool_results or [])):
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("execute_shell", "execute_python"):
            continue
        args = _args_of(r)
        cmd = str(args.get("command") or args.get("code") or "")
        if not cmd:
            continue
        verdict, evidence = verification_verdict(r)
        out.append(
            {
                "idx": idx,
                "command": cmd[:300],
                "verdict": verdict,
                "evidence": evidence,
            }
        )
    return out


def latest_verification(tool_results) -> Optional[Dict[str, Any]]:
    """最后一次**判定得出来**的验证器运行（unknown 结果跳过, 免得误判）。"""
    for run in reversed(verification_runs(tool_results)):
        if run.get("verdict") in ("pass", "fail"):
            return run


# ── 类 4: 交付物自带 __main__ 自测（2026-11-02 cli.py 实跑）────────────
# 判据刻意保守（宁漏勿误杀）：
#   ① 任务文本明确要 自测/自检/self-test/可运行；
#   ② 本会话 write_file 过 .py 且内容含 if __name__ == "__main__"；
#   ③ 该文件没有"最后一次写之后"的成功运行记录 → 报问题。
# "成功运行" = execute_shell/execute_python 命令里带该文件名 且
# 输出无 Traceback/AssertionError/FAILED（即便工具层 success=True）。

_SELFTEST_ASK_RE = re.compile(
    r"自测|自检|自己跑|跑通|可运行|能运行|运行通过|跑一遍|自行验证|self[-\s]?test",
    re.I,
)
_MAIN_GUARD_RE = re.compile(r"if\s+__name__\s*==\s*['\"]__main__['\"]")
_SELFTEST_FAIL_RE = re.compile(
    r"AssertionError|Traceback \(most recent call last\)|\bFAILED\b|SyntaxError",
    re.I,
)


def _py_selftest_deliverables(ctx) -> List[str]:
    """本会话写过的、内容自带 __main__ 自测的 .py 交付物（绝对路径，去重）。"""
    out: List[str] = []
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("write_file", "edit_file"):
            continue
        args = _args_of(r)
        path = str(args.get("path") or "")
        content = str(args.get("content") or args.get("new_text") or "")
        if not path.endswith(".py") or not content:
            continue
        if not _MAIN_GUARD_RE.search(content):
            continue
        try:
            abspath = os.path.abspath(os.path.expanduser(path))
        except Exception:
            continue
        if abspath not in out:
            out.append(abspath)
    return out


def _selftest_runs(tool_results, abspath: str) -> List[Dict[str, Any]]:
    """本会话"跑了这个交付物"的记录（execute_shell 命令/execute_python 代码
    文本里出现绝对路径或文件名）。verdict: pass/fail。"""
    base = os.path.basename(abspath)
    out: List[Dict[str, Any]] = []
    for idx, r in enumerate(list(tool_results or [])):
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("execute_shell", "execute_python"):
            continue
        args = _args_of(r)
        cmd = str(args.get("command") or args.get("code") or "")
        if not cmd or (base not in cmd and abspath not in cmd):
            continue
        text = _tool_text(r)
        _fact_failed = False
        try:
            from core.multi_agent_v2.tools.fact_receipt import (
                did_pass as _fact_did_pass,
            )

            _fact_failed = _fact_did_pass(r) is False
        except Exception:
            _fact_failed = False
        if (r or {}).get("success") is False or _fact_failed:
            verdict = "fail"
        elif _HARD_FAIL_RE.search(text) or _SELFTEST_FAIL_RE.search(text):
            verdict = "fail"
        else:
            verdict = "pass"
        out.append(
            {
                "idx": idx,
                "command": cmd[:300],
                "verdict": verdict,
                "evidence": _evidence_line(text),
            }
        )
    return out


def _last_write_idx_for(tool_results, abspath: str) -> int:
    """该交付物最后一次被写入的下标（-1 = 没写过）。"""
    last = -1
    for idx, r in enumerate(list(tool_results or [])):
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("write_file", "edit_file"):
            continue
        p = str(_args_of(r).get("path") or "")
        try:
            if os.path.abspath(os.path.expanduser(p)) == abspath:
                last = idx
        except Exception:
            continue
    return last


def selftest_issue(ctx) -> Optional[Dict[str, Any]]:
    """交付物自带自测却没跑/跑红/改后没重跑 → dict；None = 无问题。"""
    from .completion_contract import strip_agent_scaffold

    # 2026-11-03: 任务正文要剥脚手架 —— SharedBus 的「📋 其他 Agent 已有成果」里
    # 别人的 summary 写着"自测/验证"不该逼本节点去跑自测（run 1793680085 同类）。
    task = strip_agent_scaffold(str(getattr(ctx, "task_description", "") or ""))
    if not _SELFTEST_ASK_RE.search(task):
        return None
    files = _py_selftest_deliverables(ctx)
    if not files:
        return None
    results = list(getattr(ctx, "tool_results", None) or [])
    for path in files:
        runs = _selftest_runs(results, path)
        base = os.path.basename(path)
        if not runs:
            return {
                "kind": "selftest_not_run",
                "counter": "_selftest_nudges",
                "message": (
                    "⚠️ 交付物自带 __main__ 自测，但本会话从头到尾没跑过它 —— "
                    f"系统账目里查无此运行：{base}\n"
                    f"现在真跑一次：`python3 {path}`（必要时先 cd 到目录），"
                    "把输出贴出来；跑红了就修到绿再交，不要只靠 write_file 就宣布完成。"
                    f"{ONLY_MISSING_PARTS_HINT}"
                ),
            }
        last_run = runs[-1]
        if last_run["verdict"] == "fail":
            return {
                "kind": "selftest_failed",
                "counter": "_selftest_nudges",
                "message": (
                    f"⛔ 交付物 {base} 的自测跑挂了，不能声明完成：\n"
                    f"  命令: {last_run.get('command', '')}\n"
                    f"  证据: {last_run.get('evidence', '') or '(无输出)'}\n"
                    f"先修到 `python3 {path}` 真能跑绿（退出码 0、无 AssertionError）"
                    "再交；修不动就 update_goal(action='blocked') 说明卡点。"
                    f"{ONLY_MISSING_PARTS_HINT}"
                ),
            }
        if last_run["idx"] < _last_write_idx_for(results, path):
            return {
                "kind": "selftest_stale",
                "counter": "_selftest_stale_nudges",
                "message": (
                    f"⚠️ {base} 的自测上次是通过的，但那之后你又改过文件 —— "
                    f"通过记录已过期，改完必须重跑：`python3 {path}`。"
                    f"{ONLY_MISSING_PARTS_HINT}"
                ),
            }
    return None


def _last_write_idx(tool_results) -> int:
    """最后一次成功写文件的下标（-1 = 没写过）。"""
    last = -1
    for idx, r in enumerate(list(tool_results or [])):
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") in ("write_file", "edit_file"):
            last = idx
    return last


# ── 类 5: .py 自测运行作为「验证证据」（2026-11-05 run 1793846293）─────
# `is_verifier_command` 刻意不认 `python3 xxx.py`（`python3 pipeline.py` 崩了也可能
# 退出码 0），所以这里**不**把它塞进 verification_runs（那会污染 failed/stale 判定），
# 只作为一种**附加证据**：改动之后真跑通过一个 .py 自测脚本 → 收尾时的
# 「验证通过」声称有据，不必再催。
# 「自测脚本」= 本会话写过的带 __main__ 的 .py，或盘上已有且带 __main__ 守卫的脚本
# （文档节点跑上游交付物核对文档里的预期输出，也算验证）。
_PY_RUN_TARGET_RE = re.compile(r"\bpython[\d.]*\s+([^\s;&|()<>`'\"]+\.py)")
_CD_PREFIX_RE = re.compile(r"\bcd\s+([^\s;&|]+)")


def _run_ok(result: Dict[str, Any]) -> bool:
    """单次工具调用是否"跑绿了"（工具 success=False / 输出里有硬失败都算红）。

    2026-11-09 事实回执: 先读结构化退出码 —— 本地 shell/python 跑出非 0 时
    工具层仍可能 success=True (文案不是以 ❌ 开头), 旧实现只靠正则看文本,
    `python pipeline.py` 抛异常退出 2 也可能被当成"跑过了"。回执未知(None)
    时保持旧口径, 不误杀老快照。
    """
    if (result or {}).get("success") is False:
        return False
    try:
        from core.multi_agent_v2.tools.fact_receipt import did_pass as _fact_did_pass

        if _fact_did_pass(result) is False:
            return False
    except Exception:
        pass
    text = _tool_text(result)
    return not (_HARD_FAIL_RE.search(text) or _SELFTEST_FAIL_RE.search(text))


def _script_has_main_guard(path: str) -> bool:
    try:
        p = os.path.expanduser(str(path or ""))
        if not p or not os.path.isfile(p):
            return False
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return bool(_MAIN_GUARD_RE.search(f.read(200_000)))
    except Exception:
        return False


def _resolve_script(path: str, cmd: str) -> str:
    """命令里的脚本路径 → 可读绝对路径（`cd dir && python3 x.py` 按 dir 解析）。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    cand = os.path.expanduser(raw)
    if os.path.isabs(cand):
        return cand
    m = _CD_PREFIX_RE.search(str(cmd or ""))
    if m:
        base = os.path.expanduser(m.group(1).strip("'\""))
        if not os.path.isabs(base):
            base = os.path.abspath(base)
        return os.path.join(base, os.path.basename(cand))
    return os.path.abspath(cand)


def _selftest_evidence_ok(ctx, results) -> bool:
    """改动之后真跑通过一个 .py 自测脚本 → True（声称有据）。"""
    last_write = _last_write_idx(results)
    own = [os.path.basename(p) for p in _py_selftest_deliverables(ctx)]
    for idx, r in enumerate(results):
        if idx <= last_write:
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("execute_shell", "execute_python"):
            continue
        args = _args_of(r)
        cmd = str(args.get("command") or args.get("code") or "")
        if not cmd or not _run_ok(r):
            continue
        if any(b and b in cmd for b in own):
            return True
        for raw in _PY_RUN_TARGET_RE.findall(cmd):
            if _script_has_main_guard(_resolve_script(raw, cmd)):
                return True
    return False


def _has_tool_output_evidence(results, last_write: int) -> bool:
    """本会话 execute_* 的**真实输出**里是否含通过证据（2026-11-21 P0-B）。

    口径: QA 贴出 32/32 PASS 的 Node 实跑输出，即使该命令没被识别为验证器族、
    也没把输出原样贴进答复，只要账本里有可核验的通过计数且晚于最后一次改动，
    就不该把「验证通过」hard 判 unbacked。fresh 口径与 _selftest_evidence_ok
    一致（idx > last_write），测试跑在改文件之前的 stale 场景不误放行。
    """
    for idx, r in enumerate(results):
        if idx <= last_write:
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("execute_shell", "execute_python"):
            continue
        if (r or {}).get("success") is False:
            continue
        text = _tool_text(r)
        if not text or _HARD_FAIL_RE.search(text) or _SELFTEST_FAIL_RE.search(text):
            continue
        m = _CHECKS_SUMMARY_RE.search(text) or _FRACTION_PASS_RE.search(text)
        if m and int(m.group(1)) == int(m.group(2)):
            return True
        if _TESTS_PASSED_RE.search(text) or _ALL_PASS_RE.search(text):
            return True
    return False


def has_attached_pass_output(text: str) -> bool:
    """文本里是否贴了"通过"的验证器输出（贴了就算证据, 不必再跑）。"""
    t = text or ""
    m = _CHECKS_SUMMARY_RE.search(t)
    if m:
        try:
            return int(m.group(1)) == int(m.group(2))
        except ValueError:
            return False
    # 2026-11-21: Node 实跑的 `32/32 PASS` / `32 tests passed` 也算贴了输出
    m_fraction = _FRACTION_PASS_RE.search(t)
    if m_fraction:
        try:
            return int(m_fraction.group(1)) == int(m_fraction.group(2))
        except ValueError:
            return False
    if _TESTS_PASSED_RE.search(t):
        return True
    if _ALL_PASS_RE.search(t):
        return True
    try:
        if any(int(x) > 0 for x in _FAILED_COUNT_RE.findall(t)):
            return False
    except ValueError:
        return False
    try:
        if any(int(x) > 0 for x in _PASSED_COUNT_RE.findall(t)):
            return True
    except ValueError:
        pass
    # 脚本自测的通过标记（`EXIT=0` / `全部 assert 校验通过`）—— 放在最后，且
    # 有任何硬失败标记时一票否决（跑红的输出里也可能带一句"assert 通过"）。
    if _HARD_FAIL_RE.search(t) or _SELFTEST_FAIL_RE.search(t):
        return False
    return bool(_EXIT_ZERO_RE.search(t) or _SELFTEST_PASS_LINE_RE.search(t))


def _written_text(ctx) -> str:
    """本会话 write_file/edit_file 写进文件的内容（只看交付物本体）。"""
    parts: List[str] = []
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("write_file", "edit_file"):
            continue
        args = _args_of(r)
        content = args.get("content") or args.get("new_text") or ""
        if content:
            parts.append(str(content)[:200_000])
    return "\n".join(parts)


def _deliverable_text(ctx) -> str:
    """答复 + 写进文件的内容（交付物里说"验证通过"同样要证据）。"""
    return "\n".join(
        p
        for p in (str(getattr(ctx, "final_answer", "") or ""), _written_text(ctx))
        if p
    )


def _failed_message(run: Dict[str, Any]) -> str:
    return (
        "⛔ 本会话最后一次验证是失败的，不能声明完成：\n"
        f"  命令: {run.get('command', '')}\n"
        f"  证据: {run.get('evidence', '') or '(无输出)'}\n"
        "先修到验证器真正通过（退出码 0 / 全部 PASS）再 update_goal(action='complete')；"
        "修不动就 update_goal(action='blocked') 说明卡点，不要口头宣布完成。"
        f"{ONLY_MISSING_PARTS_HINT}"
    )


def _stale_message(run: Dict[str, Any]) -> str:
    return (
        "⚠️ 验证器上次是失败的"
        f"（{run.get('evidence', '') or run.get('command', '')}），"
        "之后你又改了文件，但没有重跑 —— 改完必须重跑验证器，再声明完成。"
        f"{ONLY_MISSING_PARTS_HINT}"
    )


def _claim_message(run: Optional[Dict[str, Any]], ctx) -> str:
    wrote = _written_paths(ctx)
    target = wrote[0] if wrote else "交付物"
    last_note = ""
    if run and run.get("verdict") == "pass":
        last_note = "（上次通过是在改动之前，已经过期）"
    return (
        "⚠️ 你的交付物/答复说「验证通过 / 测试通过」，但本会话没有改动之后的验证器通过记录"
        f"{last_note}，也没贴验证输出。二选一：\n"
        "1. 真跑一次并贴输出：如 `bash verify.sh` / `python -m pytest`，"
        "要能看到 `N/N checks passed` 或 `N passed`；\n"
        f"2. read_file 回读 {target} 逐项确认。\n"
        "不要用口头结论代替验证。"
    )


# ── P0-A 误伤根治 (2026-11-21, 会话 8614b72b 下载任务) ─────────────────
# 现场: 「用 github-mcp 查 Univer 并下载到本地」全程没有任何验证器
# （git clone / du / ls 都不属验证器族）。agent 把系统回执「✅ 交付物验证通过」
# 转述成「（3350 字节，验证通过）」—— _mask_system_echo 只遮逐字原文，转述版
# 被当成 agent 自己的声称 → unbacked_claim hard → 连催 3 轮 + 弹窗，门要的东西
# （验证器输出）agent 根本给不出，3 轮全是空转。
# 口径: 会话**零**验证器族运行 且 任务**不要求**跑测试/自测 → unbacked_claim
# 从 hard 降 soft（轻推 1 次 → 放行 + `_verification_unverified_claim` 标记，
# 不挂弹窗）。三层防线各管各的，05127a28 类假完成没有缝:
#   ① 任务要求跑测试但没跑 → 契约门 (completion_contract) 接住;
#   ② 交付物自带 __main__ 自测 → selftest 门 (类 4) 接住;
#   ③ 验证器真跑红 → failed / stale_failure 在上游已拦 (本处降级碰不到)。


def _task_requires_test_run(ctx) -> bool:
    """任务文本是否明确要求跑测试 / 自测（P0-A 降级的否决信号）。

    复用 completion_contract 的自测提取口径（extract_required_test_commands,
    单一来源）+ 本模块自己的自测措辞口径（_SELFTEST_ASK_RE，selftest_issue
    同判据）—— 任一信号在场都算「任务要求跑测试」，unbacked_claim 保持 hard
    （宁少降级，不多放；真没跑由契约门 / selftest 门接住）。
    """
    from .completion_contract import (
        extract_required_test_commands,
        strip_agent_scaffold,
    )

    task = strip_agent_scaffold(str(getattr(ctx, "task_description", "") or ""))
    if not task:
        return False
    if _SELFTEST_ASK_RE.search(task):
        return True
    try:
        if extract_required_test_commands(task):
            return True
    except Exception:  # noqa: BLE001 — 判据失败不许把主流程搞崩
        logger.debug("P0-A: extract_required_test_commands 判定跳过")
    return False


_CODE_EXT_RE = re.compile(
    r"\.(?:py|js|mjs|ts|tsx|jsx|go|rs|sh|bash|java|rb|php|c|cc|cpp|h|swift|kt)\b",
    re.I,
)
_CODE_WORK_RE = re.compile(
    r"修复|修正|实现|重构|调试|排查|写(?:个|一个)?(?:脚本|函数|模块|程序)"
    r"|fix\s|implement|refactor|debug|patch",
    re.I,
)
_CODE_NOUN_RE = re.compile(
    r"代码|函数|脚本|模块|程序|接口|管道|pipeline|bug|算法|逻辑|"
    r"class|function|module|script|codebase",
    re.I,
)


def _is_code_work_task(ctx) -> bool:
    """任务/交付物是否属「代码改动类」—— 决定交付物正文的验证声称要不要催。

    纯分析/报告任务（写 .md 总结、引用需求原文「所有测试通过」）→ False：
    正文里的验证字样多半是**记录/转述**，催一次必然空转（门要的验证器输出
    本就不存在）。代码任务（修复/实现/重构，写 .py/.js 等）→ True：正文
    声称"测试通过"却没跑验证器属真实假声称，保留 soft 轻推（不判死）。
    """
    if getattr(ctx, "is_code_task", False):
        return True
    for p in _written_paths(ctx):
        if _CODE_EXT_RE.search(str(p)):
            return True
    from .completion_contract import strip_agent_scaffold

    task = strip_agent_scaffold(str(getattr(ctx, "task_description", "") or ""))
    if not task:
        return False
    return bool(
        _CODE_WORK_RE.search(task)
        and (_CODE_NOUN_RE.search(task) or _CODE_EXT_RE.search(task))
    )


def _no_verifier_claim_message(ctx) -> str:
    """无验证器 soft 档的轻推文案。

    要点: 不再要「真跑一次验证器」（本会话没有验证器可跑），改成
    「回读交付物逐项核对 / 贴已有核对输出」。保留 read_file + 目标路径,
    与类 1 旧门同形（既有守卫按原文断言的「read_file / 目标路径」语义不变）。
    """
    wrote = _written_paths(ctx)
    target = wrote[0] if wrote else "交付物"
    return (
        "⚠️ 你说「验证通过 / 测试通过」，但本会话从头到尾没有跑过任何验证器族命令"
        "（verify.sh / pytest / npm test / make test 等一次都没有）—— 门要不到"
        "验证器输出，不用再假装跑了。若这句是转述系统回执或交付物原文，不必"
        "为此再辩护；若确需补证据，二选一：\n"
        f"1. 用 read_file 回读 {target} 逐项确认内容正确；\n"
        "2. 贴出你已做过的真实核对输出（文件计数 / 来源交叉核对等），"
        "然后如实收尾。"
    )


# ── 类 6: 可运行 HTML 的入口/引用一致性静态守卫（2026-11-06 mario_game 会话）─
# 现场: JS 编排生成 ~/Desktop/mario_game/（index.html + src/*.js），能写出来、
# 静态语法全对，但打开卡在「未检测可用的游戏入口」。根因是入口/引用命名不一致:
#   · index.html 内联 boot 探测 window.game|window.Game|window.UI.init|window.Engine,
#     而 JS 模块实际暴露 global.MarioEngine|global.UIAPI|global.ui|global.MarioGame
#     → 探测名全落空;
#   · engine.js autoBoot 找 getElementById('game'), 但 canvas 是 id="game-canvas"。
# 旧三道门（file_validator 标签数 / selftest 只认 .py / contract 只查文件存在）
# 对「可运行 HTML」零覆盖 → 「6707 字节、结构/语法有效」就 update_goal(complete) 了。
#
# 判据（与类 4 selftest 严格同构, 宁漏勿误杀）: 三前置全过才查; 只读 tool_results
# 里 agent **真写过的** .html/.js 内容在内存判一致性（不读磁盘, hermetic）。
#   前置 a: 剥脚手架后的任务文本含「可运行/能打开/在浏览器/能玩/自动运行…」;
#   前置 b: 本会话 write_file 过 .html/.htm;
#   前置 c: 该 HTML 引用了外部 <script src>（纯静态无 JS 不查）。
#   检查:
#     html_ref_missing       （soft, 只催 1 次不判死） 引用的 src/*.js 本会话没写过
#     html_element_mismatch  （hard, 催 3 次判死/挂弹窗）JS 里 getElementById('X') 找的
#                                                      X 在 HTML 里无 id/class
#     html_entry_mismatch    （hard, 催 3 次判死/挂弹窗）HTML 探测的 window.NAME 与 JS
#                                                      暴露的 global.NAME= 交集为空
# 遗留: headless 动态验证（浏览器加载断言出帧）P1; edit_file 局部 new_text 不进入
#       HTML/JS 全文判断; ../ 跨目录兄弟 JS 可能误报 ref_missing（soft 代价可控）。

_HTML_RUN_ASK_RE = re.compile(
    r"可运行|能运行|运行通过|浏览器|能打开|能玩|跑起来|自动运行|playable|runnable",
    re.I,
)
# <script src="..."> / <script  src='...'>（只抓本地引用, 外部 http(s)/协议相对另行过滤）
_HTML_SCRIPT_SRC_RE = re.compile(r"<script\b[^>]*\bsrc\s*=\s*([\"'])([^\"']+)\1", re.I)
# JS/内联里字面量 getElementById('X') —— 接收者可能是 document / global.document / this
_DOM_GET_ELEMENT_BY_ID_RE = re.compile(
    r"getElementById\s*\(\s*['\"]([A-Za-z_$][\w$-]*)['\"]"
)
_HTML_ID_ATTR_RE = re.compile(r"\bid\s*=\s*([\"']?)([\w-]+)\1")
_HTML_CLASS_ATTR_RE = re.compile(r"\bclass\s*=\s*([\"']?)([\w\s-]+)\1")
# 入口探测名: HTML（含内联脚本）里 window.NAME 的 NAME
_HTML_PROBE_RE = re.compile(r"window\.([A-Za-z_$][\w$]*)")
# JS 暴露名: global.NAME= / window.NAME= / self.NAME=（IIFE 里 global 常是 window 别名）
_JS_GLOBAL_ASSIGN_RE = re.compile(
    r"\b(?:global|window|self)\.([A-Za-z_$][\w$]*)\s*=(?!=)"
)
# 内联 <script>（无 src 的）—— 同外部 JS 一起扫 getElementById / 兜底
_HTML_INLINE_SCRIPT_RE = re.compile(
    r"<script\b(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>", re.I | re.S
)
# 兜底识别: 源里带 querySelector(/querySelectorAll) → 作者预期该 id 可能不存在,
# 用 querySelector 兜底（getElementById('game') || querySelector('canvas') 是常见防御）,
# 跳过该源的 element 检查（宁漏勿误杀）。
_JS_QUERYSEL_RE = re.compile(r"querySelector(?:All)?\s*\(")


def _html_contents(ctx) -> Dict[str, str]:
    """本会话 write_file 写过的 .html/.htm 全文（绝对路径 → 内容, 最后一次写生效）。

    刻意不含 edit_file：它的 new_text 是局部替换，拼不出完整 HTML（边角写进遗留项）。
    路径用 os.path.abspath(expanduser(...))，纯字符串操作，不落盘。
    """
    out: Dict[str, str] = {}
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") != "write_file":
            continue
        args = _args_of(r)
        p = str(args.get("path") or "").strip()
        c = str(args.get("content") or "")
        if not p or not c or not p.lower().endswith((".html", ".htm")):
            continue
        try:
            out[os.path.abspath(os.path.expanduser(p))] = c[:500_000]
        except Exception:
            pass
    return out


def _js_contents(ctx) -> Dict[str, str]:
    """本会话 write_file 写过的 .js/.mjs（绝对路径 → 内容, 最后一次写生效）。"""
    out: Dict[str, str] = {}
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") != "write_file":
            continue
        args = _args_of(r)
        p = str(args.get("path") or "").strip()
        c = str(args.get("content") or "")
        if not p or not c or not p.lower().endswith((".js", ".mjs")):
            continue
        try:
            out[os.path.abspath(os.path.expanduser(p))] = c[:500_000]
        except Exception:
            pass
    return out


def _resolve_script_src(src: str, html_dir: str) -> Optional[str]:
    """HTML 里的 <script src> → 本地绝对路径; 外部资源/协议相对 → None。"""
    s = str(src or "").strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith(("http://", "https://")) or s.startswith("//"):
        return None  # CDN / 协议相对, 不是本会话的产物
    if s.startswith("data:"):
        return None
    if s.startswith("/"):
        return s  # 站点根绝对路径, 无法归一到本会话产物目录
    if s.startswith("../"):
        return os.path.normpath(os.path.join(html_dir, s))
    return os.path.normpath(os.path.join(html_dir, s))


def html_runnability_issue(ctx) -> Optional[Dict[str, Any]]:
    """可运行 HTML 的入口/引用一致性静态守卫 → dict(kind/severity/counter/message);
    None = 无问题（三前置缺任一即放行, 宁漏勿误杀）。"""
    from .completion_contract import strip_agent_scaffold

    task = strip_agent_scaffold(str(getattr(ctx, "task_description", "") or ""))
    if not _HTML_RUN_ASK_RE.search(task):  # 前置 a
        return None
    html_map = _html_contents(ctx)
    if not html_map:  # 前置 b
        return None
    html_path = next(reversed(html_map))
    html = html_map[html_path]
    html_base = os.path.basename(html_path)
    html_dir = os.path.dirname(html_path)
    refs = [m[1] for m in _HTML_SCRIPT_SRC_RE.findall(html)]  # 取组 2（src 值）
    if not refs:  # 前置 c
        return None
    refs = [s for s in refs if _resolve_script_src(s, html_dir)]

    # ① 引用缺失（soft）—— 引用的本地 JS 本会话根本没 write_file 过
    written_js = _js_contents(ctx)
    missing = [s for s in refs if _resolve_script_src(s, html_dir) not in written_js]
    if missing:
        return {
            "kind": "html_ref_missing",
            "severity": "soft",
            "counter": "_html_ref_missing_nudges",
            "message": (
                f"⚠️ {html_base} 引用了这些外部脚本, 但本会话没 write_file 过它们: "
                f"{', '.join(missing)}。请确认这些 JS 已落盘（与 HTML 同目录的相对"
                "路径一致）再声明完成; 若引用写错, 请改正 src 后再交。"
            ),
        }

    js_texts = [
        written_js[_resolve_script_src(s, html_dir)]
        for s in refs
        if _resolve_script_src(s, html_dir) in written_js
    ]

    # ② 元素/入口 id 对不上（hard）—— JS/内联 getElementById('X') 的 X 在 HTML 无
    #    id/class, 且该源没有 querySelector 兜底（带兜底的防御性代码放行, 防误杀）
    html_ids = {m[1] for m in _HTML_ID_ATTR_RE.findall(html)}
    html_classes: set = set()
    for _q, val in _HTML_CLASS_ATTR_RE.findall(html):
        html_classes.update(val.split())
    # 扫描源 = 本会话写过的被引用 JS + HTML 内联 <script>; 逐源判, 带兜底的源跳过
    abs_js = [
        _resolve_script_src(s, html_dir)
        for s in refs
        if _resolve_script_src(s, html_dir) in written_js
    ]
    sources = [(os.path.basename(p), written_js[p]) for p in abs_js]
    for _block in _HTML_INLINE_SCRIPT_RE.findall(html):
        if _block.strip():
            sources.append((html_base + " (inline)", _block))
    for label, text in sources:
        if _JS_QUERYSEL_RE.search(text):
            continue  # 该源有 querySelector 兜底 → 作者已预期 id 可能缺失, 跳过
        for elem in _DOM_GET_ELEMENT_BY_ID_RE.findall(text):
            if elem in html_ids or elem in html_classes:
                continue
            return {
                "kind": "html_element_mismatch",
                "counter": "_html_element_mismatch_nudges",
                "message": (
                    f"⛔ {label}: document.getElementById('{elem}') 找的「{elem}」,"
                    f'{html_base} 里没有任何 id="{elem}"（class 也没有）, 且该源没有'
                    " querySelector 兜底 —— 页面拿不到该节点, 大概率起不来。请对齐: 改"
                    "JS 找的名字, 或给 HTML 元素补上该 id 后, 把两个文件都重写再声明完成。"
                ),
            }

    # ③ 入口全局名交集为空（hard）—— 不校验方法名, 交集非空即放行（防 UI.init 边角）
    probes = set(_HTML_PROBE_RE.findall(html))
    exposed: set = set()
    for js in js_texts:
        exposed.update(_JS_GLOBAL_ASSIGN_RE.findall(js))
    if probes and not (probes & exposed):
        return {
            "kind": "html_entry_mismatch",
            "counter": "_html_entry_mismatch_nudges",
            "message": (
                f"⛔ 入口对不上: {html_base} 探测的全局名 {sorted(probes)[:6]}, "
                f"本会话写过的 JS 实际暴露的是 {sorted(exposed)[:6] or '(空)'} —— 交集为空, "
                "页面打开会停在「未检测到可用入口」类提示。请让 HTML 探测的名字与 JS 模块"
                "暴露的名字一致（或 HTML 侧改用暴露名）, 改完再 update_goal(action='complete')。"
            ),
        }
    return None


def verification_issue(ctx, text: str = "") -> Optional[Dict[str, Any]]:
    """验证证据问题 → dict（kind / counter / message）；None = 无问题。

    kind:
      failed          — 最后一次验证器失败, 且失败后没有新改动（硬拦）
      stale_failure   — 验证器失败后又改过文件（只催重跑）
      unbacked_claim  — 声称测试/验证通过, 但无改动后的通过记录、也没贴输出
      selftest_not_run — 任务要求自测，交付物自带 __main__，但从未执行过
      selftest_failed  — 交付物自测跑红了（输出里有 AssertionError/Traceback）
      selftest_stale   — 自测通过后又改了文件，没重跑
      html_ref_missing       — 可运行 HTML 引用的外部 JS 本会话没写过（soft）
      html_element_mismatch  — JS getElementById('X') 找的 X 在 HTML 无 id/class（hard）
      html_entry_mismatch    — HTML 探测全局名 与 JS 暴露全局名 交集为空（hard）

    2026-11-13 豁免: 本会话有**被用户拒掉的只读验证动作**（node/grep/wc 解析
    类，指向本会话交付物）时，`unbacked_claim` 降级 — 用户拒了自检不等于
    "交付失败"，收尾文案不渲染成红证据。`failed` / `stale_failure` /
    `selftest_*` / `html_*`（**真**验证器失败 / 交付物对不上）不豁免，照旧硬拦。
    判据: `has_denied_verification_action(ctx)`（纯内存，只读 tool_results）。

    2026-11-21 P0-A (会话 8614b72b 误伤根治): 会话**零**验证器族运行且任务不
    要求跑测试/自测（`_task_requires_test_run` 否决）时，答复里的 unbacked_claim
    从 hard 降 soft（轻推 1 次放行 + `_verification_unverified_claim` 标记，
    不挂弹窗）。转述系统回执「✅ 交付物验证通过」是主要触发形态。分层防线不
    互吃: 任务要求跑测试没跑 → 契约门; 自带 __main__ → selftest 门; 验证器
    真红 → failed/stale_failure（本降级碰不到，`verification_runs` 非空即不降）。
    """
    # ── 类 4: 交付物自带 __main__ 自测（2026-11-02 cli.py 实跑）────────────
    # 现场: /orchestrate 生成的 cli_probe_calc.py 自带 __main__ 自测但跑红
    # （AssertionError），节点 status=done、DAG success=True、收尾节点还宣称
    # "两个交付物均已实际落盘 ✅"。旧三道门全部漏网: 契约只查文件存在、
    # 验证器证据门没有验证器命令（无对象）、口头声称门没有"验证通过"字样。
    # 判定: 任务明确要求自测 + 本会话写过带 __main__ 的 .py + 该文件没有
    # "最后一次写之后"的成功运行 → 报问题（宁漏勿误杀，见类 4 注释）。
    # 注意顺序：先算验证器证据 —— 改动之后有**通过**的验证器运行时，验收已
    # 发生过，自测门放行（防误杀）；没有通过记录才检查自测。
    results = list(getattr(ctx, "tool_results", None) or [])
    last_write = _last_write_idx(results)
    last = latest_verification(results)

    fresh_pass = bool(
        last and last.get("verdict") == "pass" and last["idx"] > last_write
    )
    if not fresh_pass:
        _selftest = selftest_issue(ctx)
        if _selftest:
            return _selftest
        # 类 6 (2026-11-06 mario_game ex_9a9c1e33): 可运行 HTML 的入口/引用一致性 ——
        # 与 selftest 同门槛并列; 改动之后有通过的验证器（fresh_pass）时验收已发生,
        # 同 selftest 一起跳过（防误杀）。
        _html = html_runnability_issue(ctx)
        if _html:
            return _html

    if last and last.get("verdict") == "fail":
        if last["idx"] > last_write:
            return {
                "kind": "failed",
                "counter": "_verify_fail_nudges",
                "message": _failed_message(last),
            }
        return {
            "kind": "stale_failure",
            "counter": "_verify_stale_nudges",
            "message": _stale_message(last),
        }

    fresh_pass = bool(
        last and last.get("verdict") == "pass" and last["idx"] > last_write
    )
    if fresh_pass:
        return None

    # 自己的收尾答复里声称"验证/测试通过" → 硬要求证据；
    # 只有写进文件的正文这么写（比如报告里转述需求）→ 只轻推一次，不判死
    # （防误杀"报告里引用任务要求"这类正常产物）。
    written = _written_text(ctx)
    own_text = _mask_system_echo(
        f"{text or ''}\n{getattr(ctx, 'final_answer', '') or ''}"
    )
    attached = has_attached_pass_output(own_text + "\n" + written)
    if attached or _has_tool_output_evidence(results, last_write):
        return None
    # 2026-11-05: .py 自测真跑通过（改动之后）同样是证据 —— pytest 之外最常见
    # 的验收形态（`python3 fib.py` 退出码 0 + 「全部 assert 校验通过」）。
    if _selftest_evidence_ok(ctx, results):
        return None
    # 2026-11-13 八数码现场: 被用户拒掉的只读验证动作（node/grep 解析类）
    # 不渲染成失败证据 —— 用户拒自检 ≠ 交付失败。仅对 unbacked_claim 降级，
    # 真验证器失败 / 交付物对不上照旧硬拦（防误放）。
    _has_denied = has_denied_verification_action(ctx)

    if claims_suite_verification(own_text):
        if _has_denied:
            # 有被拒验证动作 → 不催改（避免模型反复"想自检又被拒"死循环），
            # 收尾文案标注"验证被用户拒了，非交付失败"，交用户决定。
            logger.info(
                "验证证据门: unbacked_claim 但本会话有被拒的只读验证动作 → 降级放行"
                "（八数码 seq 38 口径，被拒自检不渲染成失败证据）"
            )
            return None
        # P0-A (2026-11-21 8614b72b): 会话零验证器族运行 + 任务不要求跑测试/自测
        # → 从 hard 降 soft（轻推 1 次放行 + 标记，不挂弹窗）—— 门要的东西
        # agent 给不出时 3 轮催改全是空转。红线不回退: 真验证器失败在上游
        # (failed/stale_failure) 已拦; 任务要求跑测试没跑由契约门接住;
        # 自带 __main__ 自测由 selftest 门接住。
        if not verification_runs(results) and not _task_requires_test_run(ctx):
            logger.info(
                "验证证据门: unbacked_claim 但会话零验证器运行且任务无测试要求 "
                "→ 降 soft 档（P0-A 8614b72b 误伤根治，不挂弹窗）"
            )
            return {
                "kind": "unbacked_claim",
                "severity": "soft",
                "counter": "_verify_claim_soft_nudges",
                "message": _no_verifier_claim_message(ctx),
            }
        return {
            "kind": "unbacked_claim",
            "severity": "hard",
            "counter": "_verify_claim_nudges",
            "message": _claim_message(last, ctx),
        }
    if claims_suite_verification(written):
        if _has_denied:
            logger.info(
                "验证证据门: 交付物正文 unbacked_claim 但本会话有被拒验证动作 → 放行"
            )
            return None
        # 2026-11-26 方案A (报告任务误伤根治): 交付物正文（如 report.md /
        # IMPLEMENTATION.md）里出现「测试通过 / 验证通过」多半是在**如实记录或
        # 转述**验证结果，不是模型自己的声称 —— 静态正则分不出"记录事实"与
        # "口头吹牛"。**非代码改动类**任务（纯分析/报告，交付物是 .md 等）
        # 催这 1 次必然空转（门要的验证器输出本来就不存在）→ 直接放行，只打
        # 标记留痕。**代码改动类**任务（修复/实现/重构，交付物含 .py/.js 等）
        # 正文声称"测试通过"却没跑验证器属真实假声称 → 保留 soft 轻推
        # （真没跑还有完成契约门兜底，此处不判死，原口径不变）。
        if not _is_code_work_task(ctx):
            ctx._verification_unverified_claim = True
            logger.info(
                "验证证据门: 交付物正文 unbacked_claim 但非代码改动类任务"
                "（报告/分析类）→ 直接放行只打标记（2026-11-26 方案A，不白烧一轮）"
            )
            return None
        return {
            "kind": "unbacked_claim",
            "severity": "soft",
            "counter": "_verify_claim_soft_nudges",
            "message": _claim_message(last, ctx),
        }
    return None


def consume_verification_nudge(ctx, issue: Dict[str, Any]) -> Optional[str]:
    """按类计数, 返回要注入的纠正文本；预算用尽返回 None。"""
    key = str(issue.get("counter") or "_verify_fail_nudges")
    soft = issue.get("severity") == "soft" or issue.get("kind") == "stale_failure"
    cap = MAX_STALE_NUDGES if soft else MAX_NUDGES
    used = int(getattr(ctx, key, 0) or 0)
    if used >= cap:
        return None
    setattr(ctx, key, used + 1)
    ctx._last_verification_issue = issue
    logger.warning(f"验证证据门: {issue.get('kind')} → 纠正 {used + 1}/{cap}")
    return str(issue.get("message") or "")


# ── 旧的「口头验证」门 ───────────────────────────────────────────────


def _shell_redirect_targets(command: str) -> List[str]:
    """从 shell 命令里提取「可能真写盘」的重定向目标（`>`/`>>`/`tee`）。

    与 completion_contract.py 保持一致 (Pit 3: 统一交付物判定口径)。
    """
    cmd = _SHELL_QUOTE_RE.sub(" ", (command or "").strip())
    targets: List[str] = []
    for m in list(_SHELL_REDIRECT_RE.finditer(cmd)) + list(_SHELL_TEE_RE.finditer(cmd)):
        t = m.group(2) if m.re is _SHELL_REDIRECT_RE else m.group(1)
        if t in _SHELL_DEV_TARGETS or t.startswith(("-", "&")) or t.endswith("/"):
            continue
        if not t or t in targets:
            continue
        targets.append(t)
    return targets


def _normalize_written_path(p: str) -> str:
    """把写入证据路径归一成真实可寻址的路径。

    处理 LLM 的路径幻觉：任务要求写 `~/Desktop/…`，LLM 在系统提示的「工作目录」
    前拼了 cwd，write_file 收到 `<cwd>/~/Desktop/…`（或 `<cwd>/../~/Desktop/…`）。
    这种路径在盘上不存在，但去掉 cwd 前缀后的 `~/Desktop/…` 是真实的；
    os.path.expanduser 只处理 `~` 在开头的情况，故需单独还原。

    与 completion_contract.py 保持一致。
    """
    if not isinstance(p, str) or not p.strip():
        return p
    p = p.strip()
    cand = os.path.expanduser(p)
    if os.path.exists(cand):
        return cand
    if "~/" in p:
        idx = p.index("~/")
        if idx > 0:
            cand2 = os.path.expanduser(p[idx:])
            if os.path.exists(cand2):
                return cand2
    return cand


def _written_paths(ctx) -> List[str]:
    """本会话经 write_file/edit_file/shell重定向 写过的交付物路径 (去重展开 ~)。

    与 completion_contract._written_paths 保持一致 (Pit 3: 统一交付物判定口径)。
    """
    raw = list(getattr(ctx, "_written_files", None) or [])
    if not raw:
        tp = getattr(ctx, "task_progress", None)
        if tp is not None:
            raw = [
                c.metadata.get("path")
                for c in getattr(tp, "completed_capabilities", None) or []
                if getattr(c, "kind", "") == "file_written" and c.metadata.get("path")
            ]
    # 兜底: 直接从 tool_results 里捞 write_file/edit_file 的 path + shell 重定向 (测试/子代理上下文常缺 _written_files)
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        args = _args_of(r)
        if tc.get("name") in ("write_file", "edit_file"):
            for key in ("path", "file_path", "filename", "target"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    raw.append(val.strip())
                    break
        elif tc.get("name") == "execute_shell":
            cmd = args.get("command") or args.get("cmd")
            if isinstance(cmd, str):
                for t in _shell_redirect_targets(cmd):
                    raw.append(t)
    out: List[str] = []
    for p in raw:
        try:
            _abs = os.path.abspath(os.path.expanduser(str(p)))
        except Exception:
            continue
        if _abs and _abs not in out:
            out.append(_abs)
    return out


def _unverified_written_files(ctx) -> List[str]:
    """写过但从未被 read_file 回读 / execute 类运行过的交付物。"""
    from core.multi_agent_v2.agents.react_core import (
        _check_deliverable_verified,  # 防循环导入
    )

    return [p for p in _written_paths(ctx) if not _check_deliverable_verified(ctx, p)]


def gate_verification_claim(ctx, reply_text: str) -> Optional[str]:
    """声称已验证但会话里没有验证记录 → 返回续轮注入文本; None=放行。

    先走 2026-10-24 的验证器证据门（验证器失败 / 声称无输出），再落到
    旧口径（口头验证 + 没 read/run 过交付物）。
    """
    try:
        issue = verification_issue(ctx, reply_text or "")
    except Exception as e:  # 门禁不能把主循环搞崩
        logger.debug(f"验证证据门跳过: {e}")
        issue = None
    if issue:
        nudge = consume_verification_nudge(ctx, issue)
        if nudge:
            return nudge
        if issue.get("kind") == "stale_failure" or issue.get("severity") == "soft":
            return None  # 只提醒一次, 不判死（soft = 声称只出现在交付物正文里）
        # failed / unbacked_claim 预算耗尽 → 交给完成门如实失败

    if not claims_verification(reply_text or ""):
        return None
    unverified = _unverified_written_files(ctx)
    if not unverified:
        return None
    used = int(getattr(ctx, "_verify_claim_nudges", 0) or 0)
    if used >= MAX_NUDGES:
        logger.info("验证声称门: 已催 %d 次, 放行 (防死循环)", used)
        return None
    ctx._verify_claim_nudges = used + 1
    _first = unverified[0]
    _rest = f" ({len(unverified) - 1} 个其它文件同理)" if len(unverified) > 1 else ""
    return (
        f"⚠️ 你回复里说「已验证/验证通过/已确认」，但本会话从头到尾没有一次 "
        f"read_file 或运行过交付物 —— 系统账目里查无此验证（共 {len(unverified)} 个未验证: "
        f"{_first}{_rest}）。\n"
        f"不要口头验证，现在真的做：\n"
        f"1. read_file 读取 {_first} 检查内容是否完整正确\n"
        f"2. 可运行的用 execute_python/execute_shell 跑一次\n"
        f"3. 确认无误再交最终答复；发现错漏先修再交"
    )


# ── T2 · P1-1 不变量自检门 (2026-11-30, ARC-14 16号 38 格 near-miss 不可检出) ──────
# 交接报告: Hermes执行记录/2026-11-30-ARC遗留任务交接报告.md §T2。
# 样式沿用 2026-10-24 验证器证据门: issue dict (kind/counter/message), 消费方
# react_core 完成门 + tool_registry update_goal 驳回口 + orchestrator 回炉链。
# 宁缺勿误杀: 门控 XIAOLEI_INVARIANT_GATE=0 回滚 / 无声明 / 网格读不到 → None。

_INVARIANT_GATE_OFF = frozenset({"0", "off", "false", "no"})
_INVARIANT_VIOLATION_CAP = 2          # 催改预算 (与验证器门 MAX_NUDGES 同口径)
_INVARIANT_COUNTER_EXAMPLES = 10      # 反例坐标最多报 10 个


def invariant_gate_enabled() -> bool:
    """XIAOLEI_INVARIANT_GATE (默认开; 0/off/false/no = 回滚老行为)。"""
    return str(os.environ.get("XIAOLEI_INVARIANT_GATE", "1")).strip().lower() not in _INVARIANT_GATE_OFF


def _load_invariant_namespace(ctx, inv: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """从声明记录 + 本会话账本里凑出谓词求值命名空间 (best-effort, 读不到 → None)。

    sol = 交付网格: 优先声明里的 data_file, 否则取本会话最后一次成功写入的 .json
    (json 可解析成 list[list] 才算)。train/test = 任务素材 (声明 data_file 指向
    ARC 对文件时尽力带出, 失败不影响主路径)。
    """
    data_file = str(inv.get("data_file") or "").strip()
    sol = None
    if data_file:
        try:
            import os as _os
            _p = _os.path.expanduser(data_file)
            with open(_p, encoding="utf-8") as _f:
                _parsed = json.load(_f)
            if isinstance(_parsed, dict):
                # ARC 对文件: {"train": [...], "test": {"input": [...]}}
                sol = None
                _train = _parsed.get("train")
                _test = _parsed.get("test")
                ns_extra = {}
                if isinstance(_train, list):
                    ns_extra["train"] = _train
                if isinstance(_test, dict):
                    ns_extra["test"] = _test.get("input")
                return {"sol": sol, "train": ns_extra.get("train"),
                        "test": ns_extra.get("test"), "_no_sol": True}
            if isinstance(_parsed, list) and _parsed and isinstance(_parsed[0], list):
                sol = _parsed
        except Exception:
            sol = None
    if sol is None:
        # 本会话最后一次成功 write_file/edit_file 到 .json
        results = list(getattr(ctx, "tool_results", None) or [])
        for entry in reversed(results):
            if not (entry or {}).get("success"):
                continue
            _name = ((entry or {}).get("tool_call") or {}).get("name")
            if _name not in ("write_file", "edit_file"):
                continue
            _path = str(((entry or {}).get("tool_call") or {}).get("path") or "")
            if not _path.lower().endswith(".json"):
                continue
            try:
                import os as _os
                _p = _os.path.expanduser(_path)
                with open(_p, encoding="utf-8") as _f:
                    _parsed = json.load(_f)
                if isinstance(_parsed, list) and _parsed and isinstance(_parsed[0], list):
                    sol = _parsed
                break
            except Exception:
                break
    if sol is None:
        return None
    return {
        "sol": sol,
        "r": 0, "c": 0,
        "sum": sum, "len": len, "all": all, "any": any, "abs": abs,
        "min": min, "max": max, "int": int, "float": float, "round": round,
        "list": list, "range": range, "zip": zip, "enumerate": enumerate,
        "True": True, "False": False, "None": None,
    }


def invariant_issue(ctx, text: str = "") -> Optional[Dict[str, Any]]:
    """T2 · P1-1 不变量自检门: agent 声明过的不变量谓词在交付网格上违例 → 拒收。

    声明源: `ctx._declared_invariants` (self_check 工具登记, 每条
    {"expr": 逐格判定式 (sol/r/c 变量), "name": 不变量名, "data_file": 可选})。
    违例 → hard issue + **反例坐标** (前 10 个), 消费方:
      - react_core 完成门 (kind 映射 exit_reason=invariant_violation, 接质检回炉链)
      - tool_registry update_goal complete 驳回口
      - orchestrator _REWORK_STANDBY_REASONS / _RETRY_DIRECTIVES (定向重派自修)
    宁缺勿误杀: 门控关 / 无声明 / 网格读不到 / 谓词求值报错 → 一律 None (不拦)。
    """
    if not invariant_gate_enabled():
        return None
    invariants = [d for d in (getattr(ctx, "_declared_invariants", None) or [])
                  if isinstance(d, dict) and str(d.get("expr") or "").strip()]
    if not invariants:
        return None
    for inv in invariants:
        ns = _load_invariant_namespace(ctx, inv)
        if ns is None or ns.get("sol") is None:
            continue  # 网格读不到 → 宁缺勿误杀
        expr = str(inv["expr"])
        # 受限命名空间: sol/train/test 数据 + 纯函数工具 (无 __builtins__, 不能
        # import/开文件/起进程) — 谓词写 sum(sol[r]) 这类合法式子不 NameError。
        _safe_globals = {k: v for k, v in ns.items()
                         if k in ("sol", "train", "test", "sum", "len", "all",
                                   "any", "abs", "min", "max", "int", "float",
                                   "round", "list", "range", "zip", "enumerate",
                                   "True", "False", "None")}
        _safe_locals: Dict[str, Any] = {}
        violations: List[str] = []
        _eval_error = False
        for _row in range(len(ns["sol"])):
            for _col in range(len(ns["sol"][_row])):
                _safe_locals = dict(_safe_globals)
                _safe_locals["r"], _safe_locals["c"] = _row, _col
                try:
                    _holds = bool(eval(expr, {"__builtins__": {}}, _safe_locals))  # noqa: S307 - 受限命名空间
                except Exception:
                    _eval_error = True
                    break
                if not _holds:
                    violations.append(f"({_row},{_col})")
                    if len(violations) >= _INVARIANT_COUNTER_EXAMPLES:
                        break
            if len(violations) >= _INVARIANT_COUNTER_EXAMPLES or _eval_error:
                break
        if _eval_error:
            continue  # 谓词本身写挂了 → 不拦 (agent 下一轮会修谓词)
        if violations:
            _name = str(inv.get("name") or expr)[:40]
            return {
                "kind": "invariant_violated",
                "counter": "_invariant_violation_nudges",
                "severity": "hard",
                "message": (
                    f"⛔ 不变量自检不通过: 你声明的不变量「{_name}」"
                    f"({expr[:80]}) 在交付网格上 {len(violations)} 处违例, "
                    f"反例坐标: {' '.join(violations)}。"
                    "你的答案违背了你自己声明的规律 —— 按判词定位实质修改交付物, "
                    "修到该不变量全格成立后再交。"
                ),
            }
    return None
