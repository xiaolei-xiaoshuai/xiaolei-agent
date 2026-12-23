"""完成契约 — 把任务里明说的“必需文件 + 测试命令”变成可验证门禁。

2026-10-23 真实评测暴露两类假完成：
  1. 任务要求写 `IMPLEMENTATION.md`，模型改完代码直接 `success=True`，文件没写；
  2. 任务要求跑测试，模型只跑了几条手工命令，pytest 一次没跑，仍报成功。

本模块只做**保守**提取：只有任务文本里出现明确的“写/创建/生成/输出到 <path>”
才把该路径当必需文件；只有出现明确的测试命令（或“运行/执行/跑测试”）才要求
测试执行。提取不到 → 空契约 → 门禁自动 no-op，不误伤问答/纯分析任务。

纯函数，不 import react_core / spawn，避免循环依赖；调用方负责传入
`can_write`（只读 agent 写不了文件，也跑不了测试，契约自动跳过）。
"""
from __future__ import annotations

import os
import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Tuple

# 常见交付物扩展名。刻意不把 .ini/.cfg 这类配置文件算进来，避免把
# pytest.ini / setup.cfg 误判成“必须写出的交付物”。
_DELIVERABLE_EXT = r"(?:md|markdown|html?|py|json|txt|js|mjs|ts|tsx|css|ya?ml|toml|sh|csv)"
_PATH = (
    r"(?:~/|\./|\.\./|/)?"
    r"[\w\u4e00-\u9fff.\-]+"
    r"(?:/[\w\u4e00-\u9fff.\-]+)*"
    r"\." + _DELIVERABLE_EXT
)

# “写文件”意图词。必须和路径同句出现；单独出现“修改 README.md”不算
# 要求创建 README.md（文件本来就在）。
_WRITE_INTENT = (
    r"(?:write_file|写入|写到|写为|写成|写|创建|新建|生成|保存到|保存为|"
    r"输出到|输出为|放到|落地到|落盘到|另存为)"
)

# 2026-11-22 qa_mario 现场: "不要写 index.html" / "不写关卡" 中的"写"不是真实
# 写意图，不能据此把后面的路径列为必需文件。在写意图匹配点前最多 6 字内
# 若以否定词收尾，视为负面构造，跳过。
_NEGATION_RE = re.compile(r"(?:不|不要|别|禁止|不得|不应|不可|不再|无需|不需|不能|不许)$")

_TEST_RUNNER = (
    r"(?:python(?:3(?:\.\d+)?)?\s+-m\s+(?:pytest|unittest)|"
    r"pytest|py\.test|"
    r"npm\s+(?:run\s+)?test|pnpm\s+(?:run\s+)?test|yarn\s+test|"
    r"go\s+test|cargo\s+test|make\s+test|tox|nox|scripts/run_tests\.sh)"
)

# 2026-11-10 (⑤b, 小雷考题 02a18345 现场): 旧尾巴贪婪 `(?:\\s+[^\\n`'"。；;，,]+)?`
# 把 "pytest 全绿才算过关" 整句吞成一个"测试命令", 而小雷实际跑的 `bash check_0X.sh`
# 匹配不上这条带尾巴的"命令" → 误判 missing_tests。收紧: 尾巴只允许**测试目标 token**
# (路径/文件/选项/包名, 无空格分隔的短串), 遇中文/多词说明句立即停。
_TEST_TARGET_TOKEN = r"(?:\s+[\w.~/\\\-=]+)*"  # 目标 token: pytest tests/test_a.py / -k foo

# 2026-12-06 核心修复：常见工具名/命令候选集。当任务文本中出现这些词时，
# 不要把它们当成 file path 提取。这解决了 Category 1 问题：spec_reconcile,
# validate_configs, npm, build, run_tests, pytest, unittest, make, tox, nx 等工具名
# 被错误提取为“必需文件”。
_TOOL_NAME_CANDIDATES: set = {
    "spec_reconcile", "validate_configs", "npm", "build", "run_tests",
    "pytest", "unittest", "make", "tox", "nox",
}

AGENT_SERVICE_PREFIX = "agent-service/"

_TEST_CMD_RE = re.compile(
    r"(?<![\w.])(" + _TEST_RUNNER + _TEST_TARGET_TOKEN + r")"
    r"(?=[\s`'\"。；;，,]|$)",
    re.IGNORECASE | re.ASCII,  # ⑤b: \w 限 ASCII, 尾巴遇中文(全绿才算过关)立即停
)

_OPTIONAL_HINT_RE = re.compile(
    r"(?:可尝试|可以尝试|可选用|可选|建议|如需|如果需要|如果需要的话|"
    r"if\s+needed|optional|optionally)",
    re.IGNORECASE,
)

# 自测脚本命令（2026-11-03 run 1793667199 现场）。
# 任务原文「包含 __main__ 自测入口，运行 python postfix_orch2_sort.py 时自动执行测试」，
# `_TEST_RUNNER` 只认 pytest/unittest/npm test 这类框架命令 → 匹配不上 → 落到通用
# 兜底正则，被「执行测试」四个字命中 → 硬塞一个任务压根没要求的 `pytest`，节点
# 明明跑了脚本自测（输出「全部 9 组自测用例通过」退出码 0）却被判
# 「尚未运行任务要求的测试: pytest」→ DAG 假失败。
# 修法：先把「运行/执行/跑 python xxx.py」这类**具体脚本命令**提取出来，
# 提取到具体命令就不落通用 pytest（通用兜底只在 `if not cmds` 里）。
_SELFTEST_INTENT_RE = re.compile(
    r"(?:自测|自检|self[-\s]?tests?|单元测试|测试用例|验收|验证)",
    re.IGNORECASE,
)

_PY_RUN_VERB_RE = re.compile(
    r"(?:运行|执行|跑|直接运行)\s*(?:`)?\s*"
    r"(?:[\w./~\-]*python(?:3(?:\.\d+)?)?\s+)?"
    r"((?:~|\./|/)?[\w\u4e00-\u9fff.\-/]*\.py)\b",
    re.IGNORECASE,
)

# 命令行里被执行的 .py（`python3 ./a.py` / `/usr/bin/python a.py`）。
_PY_SCRIPT_RE = re.compile(
    r"(?<![\w./\-])(?:[\w./~\-]*python(?:3(?:\.\d+)?)?)\s+([^\s;&|()<>`'\"]+\.py)",
    re.IGNORECASE,
)


def _py_script_path(cmd: str) -> str:
    """命令里的 .py 脚本路径（`python3 ./a.py` → `./a.py`；裸 `a.py` 原样返回）。"""
    s = str(cmd or "")
    m = _PY_SCRIPT_RE.search(s)
    if m:
        return m.group(1)
    stripped = s.strip().strip("`'\"")
    if re.fullmatch(r"[^\s;&|()<>]+\.py", stripped):
        return stripped
    return ""


def _extract_selftest_script_commands(text: str) -> List[str]:
    """任务里点名的「运行 python xxx.py」自测命令。

    保守口径（宁可漏，不误伤普通脚本任务）：
      1. 必须出现 运行/执行/跑/run 这类祈使动词 + 一个 .py 目标；或反引号里
         直接是 `python3 xxx.py` 形式的命令；
      2. 命令前后 60 字窗口内必须有 自测/自检/self-test/测试/验收/验证 语义
         （`运行 python app.py 启动服务` 不算）；
      3. 可选语句（如需/可尝试）与过去时上报（已运行）不算。
    """
    out: List[str] = []

    def _keep(script: str, pos: int, end: int) -> None:
        script = str(script or "").strip().strip("`'\"")
        if not script or script in out:
            return
        if _near_optional_hint(text, pos) or _is_past_reference(text, pos):
            return
        window = text[max(0, pos - 60):min(len(text), end + 60)]
        if not _SELFTEST_INTENT_RE.search(window):
            return
        out.append(script)

    for m in _PY_RUN_VERB_RE.finditer(text):
        _keep(m.group(1), m.start(), m.end())

    # 反引号里的命令：`python3 parse.py`（没有运行动词也能认，只要有测试语义）
    for m in re.finditer(r"`([^`\n]+)`", text):
        span = m.group(1)
        sm = _PY_SCRIPT_RE.search(span)
        if sm:
            _keep(sm.group(1), m.start(), m.end())
    return out


# `-c` 续接会把上次会话的真实对话回放拼进任务串 (`<上次会话记录 ...>`)。
# 里面有"下一步：加 1 写到 choice-test.md"这类**当时的过程描述**，把它当成本次
# 任务的"必须写出 choice-test.md"（相对路径 → 当前目录没有）会造出假缺口，
# 完成门于是误判未完成（2026-10-26 端到端实测）。
# 契约只认本次任务陈述：提取前先摘掉回放块；`<任务接续>` 指针块保留 ——
# 它内含原任务全文，是"必需文件"的权威来源。
_TRANSCRIPT_BLOCK_RE = re.compile(
    r"<上次会话记录\b[^>]*>.*?</上次会话记录>", re.S)


def strip_replayed_transcript(text: str) -> str:
    """摘掉 `<上次会话记录 ...>` 回放块（历史对话不是本次任务要求）。"""
    return _TRANSCRIPT_BLOCK_RE.sub("", str(text or ""))


# 续接块里的"元数据行": 会话指针 / 运行痕迹目录。它们是我们的脚手架（模型导航用），
# 不是用户要求写的文件。**只摘这两行** —— `原任务:` / `已产出文件:` 必须保留，
# 那是必需文件的权威来源（见 test_regress_contract_ignores_replayed_transcript）。
_CONTINUATION_META_RE = re.compile(r"^[ \t]*(?:会话 id|工作目录)[:：].*$", re.M)


def strip_continuation_meta(text: str) -> str:
    """摘掉续接块的元数据行（会话 id / 工作目录）。

    为什么需要 (2026-10-27 真机): 会话 id 可能是"时间_中文任务_片段"格式
    （`2026-10-27_074715_去_GitHub_找流行的_AI_agent_框架_生成_M`），
    紧跟着 `（全文: ~/.xiaolei/sessions/<id>.json）`。于是"生成" + 后面的
    `.json` 路径被"写入意图 + 路径"规则判成**必需交付物** → 完成门假失败
    （`completion_contract_unmet`），而真正的报告早已写成功。
    """
    return _CONTINUATION_META_RE.sub("", str(text or ""))


def _near_optional_hint(text: str, start: int, window: int = 40) -> bool:
    return bool(_OPTIONAL_HINT_RE.search(
        text[max(0, start - window):min(len(text), start + window)]))


# 2026-10-28 CLI 逐 pattern 真机: js_workflow._handle_ipc 会把"全局任务 / 当前阶段 /
# 前序阶段结果 / Agent 角色"包进 `<workflow_context>` 注入每个子 agent 的 prompt。
# 那是**编排脚手架**，不是本节点的交付要求 —— 但契约解析整段 prompt，于是
# 全局任务里的 `在 /tmp/pat4/ 下创建 a.txt b.txt c.txt` 让每个 review 节点都要求
# 交出 a.txt（run 1793163902：4 个节点全判 `缺少必需文件: a.txt`）。
_ORCHESTRATION_CTX_RE = re.compile(
    r"<workflow_context\b[^>]*>.*?</workflow_context>", re.S)

# 过去时上报（"已写入/已经生成/已成功保存到"）是**陈述事实**，不是祈使指令。
# run 1793168767 的 result 节点 prompt 里内插了上游回答
# "…已按要求将原始数据保存至 …json，并生成对应的 Markdown 摘要 search_a_invalid.md"
# → 被当成 result 节点的必需文件 → 判死。
_PAST_REFERENCE_RE = re.compile(
    r"(?:已|已经|已成功|已按要求|此前|刚才|刚刚)[^，。；;、\n]{0,10}$")


def _is_past_reference(text: str, start: int) -> bool:
    return bool(_PAST_REFERENCE_RE.search(str(text)[max(0, start - 16):start]))


def strip_orchestration_context(text: str) -> str:
    """摘掉编排注入的 `<workflow_context>` 块（不是本节点的任务要求）。"""
    return _ORCHESTRATION_CTX_RE.sub("", str(text or ""))


# SharedBus 工作记忆注入（2026-11-03 现场，run 1793680085 的 sortpy_code 节点）。
# `work_agent.execute` 会给 desc 追加：
#     📋 其他 Agent 已有成果:
#       └─ <别的 agent 的 summary，200 字以内>

# 外层循环阶段回填块（2026-12-13 现场 dd4371a3）：
# LoopManager._build_stage_context_block 生成：
#   【阶段上下文（系统提示词回填）】
#   当前阶段：3 / 3
#   已完成阶段：1, 2
#   上一阶段（第 2 阶段）产出：
#     写入文件：...
#     上一阶段最终答复（仅供参考，非你的任务）：...
#     各任务结果（简览）：...
# 这些是**上一阶段的背景信息**，不是本阶段的任务要求。
# 契约/自测门解析整段 prompt 时会误提取"运行验收脚本"等文本判成测试要求。
# 注：标题里的括号可能是全角（中文环境）或半角，兼容两种。
_STAGE_CONTEXT_BLOCK_RE = re.compile(
    r"【阶段上下文[（(]系统提示词回填[）)]】.*?(?=【|$)", re.S)


def strip_stage_context_block(text: str) -> str:
    """摘掉外层循环注入的阶段回填块（上一阶段背景，非本阶段任务要求）。"""
    return _STAGE_CONTEXT_BLOCK_RE.sub("", str(text or ""))

# 那是**别人的成果通报**，不是本节点的交付要求 —— 但它会被契约/自测门当成任务正文：
# 上一个 notes 节点的 summary 写着「使用说明（运行 `postfix_orch3_sort.py`）…交付物已
# 通过系统验证」，于是排序节点明明写的是 sortpy_code.py、也真跑了它，却被判
# 「尚未运行任务要求的测试: postfix_orch3_sort.py」→ 节点 failed、整条 DAG false。
# 块无闭合标记（永远追加在末尾），所以从标记行切到文末。
_SHARED_BUS_BLOCK_RE = re.compile(r"\n*📋[ \t]*其他\s*Agent\s*已有成果[:：].*\Z", re.S)


def strip_shared_bus_summary(text: str) -> str:
    """摘掉末尾的「📋 其他 Agent 已有成果」注入块（别人的成果不是本节点要求）。"""
    return _SHARED_BUS_BLOCK_RE.sub("", str(text or ""))


# B3 开局花名册（2026-11-05, TECH_SPEC 板块 T3）:
#     <协作花名册>
#     - 你: code (coder) [当前节点]
#     直接上游（输入契约源）:
#       - design (architect) (你的输入来源, 产出将喂给你)
#     通信方式:
#     - query_peers(agent_id=..., node_label=..., op=...): 查…写了哪些文件…
#     </协作花名册>
# 同样是**脚手架**: 「写了哪些文件」是通信说明, 不是本节点要产出的文件;
# 节点 label 里若带扩展名（如 render.js）更会被误当必需文件。**有闭合标记**,
# 整块精确剥离（对比 SharedBus 块只能切到文末）。
_ROSTER_BLOCK_RE = re.compile(r"[ \t]*<协作花名册>.*?</协作花名册>[ \t]*\n?", re.S)


def strip_roster_block(text: str) -> str:
    """摘掉 B3 花名册注入块（通信说明不是任务要求）。"""
    return _ROSTER_BLOCK_RE.sub("", str(text or ""))


# B4 逐步通信指令切片（2026-11-05, TECH_SPEC 板块 T4）:
#     <协作通信>
#     - engine (role=coder)：账本里 engine 写了 engine.js（暴露: GameEngine）
#     </协作通信>
# 块里全是**别的节点**写的文件路径 / 接口名 —— 若被契约当成本节点要求，
# 会把 peer 的产物误判成必需交付物（与 SharedBus 成果块 2026-11-02 事故同源）。
# 有闭合标记 → 整块精确剥离。
_COMM_BLOCK_RE = re.compile(r"[ \t]*<协作通信>.*?</协作通信>[ \t]*\n?", re.S)


def strip_comm_block(text: str) -> str:
    """摘掉 B4 通信切片块（peer 的账本条目不是本节点要求）。"""
    return _COMM_BLOCK_RE.sub("", str(text or ""))


# REPL 切会话/追问时 chat_handler._task_description_with_prior 把「旧会话历史 + 旧工具
# 流水」拼进任务包, 只**给模型做指代** —— 它们不是本次任务的要求。
#   <之前的对话> … </之前的对话>         (旧 user/assistant 人话)
#   <上次已经做过的探查> … </上次已经做过的探查>  (旧工具流水: bash …/verify.sh 等)
#   <当前任务> … </当前任务>              (用户本次真实请求, 末尾还跟一段人话提示)
# 若契约/自测门连这些旧块一起抽「必需文件/必需测试」, 会把**上一轮烂尾任务**的要求
# 误判成本次必须交付 (2026-11-20 现场: 切进旧会话问「一加一等于几」, 契约却要求旧任务
# 的 /tmp/real_fail_demo/verify.sh → 3 次催改用尽 → 用户点「继续」把旧任务续跑)。
# 判定只用本次真实请求; 与 goal_store._strip_scaffold_blocks 同口径。
_CURRENT_TASK_OPEN = "<当前任务>"
_CURRENT_TASK_CLOSE = "</当前任务>"
# 2026-12-05 session 51849de0 现场: system 注入的标签带了括号后缀
# `<之前的对话（已折叠，旧任务降级为事实描述）>`，精确标签正则匹配数=0 →
# 整段折叠块没剥掉 → 里面 turn_summary 的「已改文件/未完成 todo」被当成
# 本次必需文件，提取出 6 个假缺口（含不存在的 router_cases.js）→
# 完成契约 3 次催改 + 续接重开，死循环。标签名后允许任意非 '>' 后缀。
# 同批还有 `<摘要点之后的新消息>`（turn_summary.py:435 生成）也是旧人话块，
# 一并纳入剥离，避免续接无 <当前任务> 时它里面的路径泄漏。
_PRIOR_CONVERSATION_BLOCK_RE = re.compile(
    r"<之前的对话[^>]*>.*?</之前的对话[^>]*>|"
    r"<上次已经做过的探查[^>]*>.*?</上次已经做过的探查[^>]*>|"
    r"<摘要点之后的新消息[^>]*>.*?</摘要点之后的新消息[^>]*>", re.S)


def _unwrap_current_task(t: str) -> Optional[str]:
    """取**最后一个「开标签后仍有对应闭标签」的 `<当前任务>`** 块内内容。

    compound 里旧块的**尾部人话**会字面引用 `<当前任务>`（「以消息末尾的 <当前任务>
    为准」「以上 <当前任务> 才是本次要执行的事」）。裸 `<当前任务>(.*?)</当前任务>`
    非贪婪匹配会命中**最早**的那个字面引用 → 把后面的旧探查块也圈进来（泄漏根源）。
    只有从后往前找到「后面还留着 </当前任务>」的那个开标签才是真正的块，取它内容。
    """
    i = t.rfind(_CURRENT_TASK_OPEN)
    while i != -1:
        j = t.find(_CURRENT_TASK_CLOSE, i + len(_CURRENT_TASK_OPEN))
        if j != -1:
            return t[i + len(_CURRENT_TASK_OPEN):j].strip()
        i = t.rfind(_CURRENT_TASK_OPEN, 0, i)
    return None


def strip_prior_conversation_block(text: str) -> str:
    """剥掉切会话/追问注入的旧任务脚手架块, 判定只用本次真实请求。

    - 有 `<当前任务>` 块: 只取其内容 (旧历史块 + 尾部提示全丢) — 本次要求以它为唯一来源;
    - 无 `<当前任务>` 块 (纯文本 / 子代理 / argv / `-c` 续接): 剥掉 `<之前的对话>`
      / `<上次已经做过的探查>` 两块, 保留其余正文 (含 `<任务接续>` 原任务权威源)。
    """
    t = str(text or "")
    unwrapped = _unwrap_current_task(t)
    if unwrapped is not None:
        return unwrapped
    return _PRIOR_CONVERSATION_BLOCK_RE.sub("", t)


def strip_agent_scaffold(text: str) -> str:
    """任务文本 → 只留**本节点真正的要求**（剥掉全部脚手架注入）。

    契约/自测门判定必须走这里：回放块、续接元数据、`<workflow_context>`、
    SharedBus 成果通报、B3 协作花名册、B4 通信切片、阶段回填块都不是任务要求。
    新增注入源时记得在这加一条。
    """
    return strip_prior_conversation_block(
        strip_comm_block(
            strip_roster_block(
                strip_shared_bus_summary(
                    strip_orchestration_context(
                        strip_continuation_meta(
                            strip_replayed_transcript(
                                strip_stage_context_block(text)
                            )
                        )
                    )
                )
            )
        )
    )



def _is_tool_name_candidate(raw: str) -> bool:
    """判断提取的文本是否为工具名/命令而非文件路径。

    精确匹配 _TOOL_NAME_CANDIDATES 集合，以及常见命令模式（如 npm run build、
    pytest tests/... 这种形式）。只要匹配到，返回 True，表示应该跳过这条
    提取，避免 Category 1 问题：把工具名/JSON 输出误判为 file path。
    """
    s = str(raw or "").strip().strip("`'\"")
    # 精确匹配工具名集合
    if s in _TOOL_NAME_CANDIDATES:
        return True
    # 检查常见命令模式：npm run <something>、pytest <something> 等
    # 只要文本以常见工具名开头且后面跟路径/参数，也视为工具命令
    lower = s.lower()
    for cand in _TOOL_NAME_CANDIDATES:
        if lower.startswith(cand.lower()):
            # 确保不是路径名本身（如 make 是路径片段的一部分）
            # 如果后面跟 / 或 空格 或结尾，视为命令
            rest = lower[len(cand):]
            if rest.startswith("/") or rest.startswith(" ") or not rest:
                return True
    return False


def _clean_path(raw: str) -> str:
    p = str(raw or "").strip().strip("`'\"")
    p = p.rstrip("。；;，,.)]}")
    return os.path.expanduser(p)


def extract_expected_write_paths(task_text: str) -> List[str]:
    """从任务文本提取“明确要求写出的文件路径”（去重保序）。"""
    text = strip_agent_scaffold(task_text)
    paths: List[str] = []

    def _add(raw: str) -> None:
        # Category 1: 排除工具名/命令（如 spec_reconcile, npm run build, pytest 等）
        # 避免把工具名/JSON输出误判为 file path
        if _is_tool_name_candidate(raw):
            return
        p = _clean_path(raw)
        if not p or p in paths:
            return
        # 排除 题目.md / 题目*.md（输入/说明文件，不是交付物）
        basename = os.path.basename(p)
        if basename == "题目.md" or (basename.startswith("题目") and basename.endswith(".md")):
            return
        # 纯扩展名 / 明显不是路径的碎片不要
        if p.startswith(".") and "/" not in p:
            return
        if len(p) < 4:
            return
        paths.append(p)

    # 1) 显式 write_file(path="...") / path: "..."
    for m in re.finditer(
        r"write_file[^。\n]{0,100}?path\s*[=:]\s*['\"`](" + _PATH + r")['\"`]",
        text,
        re.IGNORECASE,
    ):
        if not _near_optional_hint(text, m.start()):
            _add(m.group(1))

    # 2) “写入/创建/生成/输出到/写 <path>” — 同句、最多 80 字（同行）
    for m in re.finditer(
        _WRITE_INTENT + r"[^。\n]{0,80}?(`?" + _PATH + r"`?)",
        text,
        re.IGNORECASE,
    ):
        # "不要写 index.html" → "写"后面的路径不是必需交付物
        if _NEGATION_RE.search(text[max(0, m.start() - 6):m.start()]):
            continue
        # "只写这一个文件，不要碰 index.html" → 否定词在写意图与路径之间，
        # 路径被否定，不得列为必需交付物（2026-11-22 qa_mario 现场：旧检查只
        # 看写意图前 6 字，漏掉“只写…不要碰 index.html”这类中间夹否定的构造）。
        _path_raw = m.group(1).strip("'`\"")
        _path_span = text[m.start():m.end(1)]
        if re.search(
            r"(?:不|不要|别|禁止|不得|不应|不可|不再|无需|不需|不能|不许)"
            r"[^。\n]{0,30}?" + re.escape(os.path.basename(_path_raw)),
            _path_span,
        ):
            continue
        if _near_optional_hint(text, m.start()):
            continue
        if _is_past_reference(text, m.start()):
            continue
        _add(m.group(1))

    # 2c) 同一句内的列表项路径（"- path / * path / • path" 各占一行）：
    #     写意图在首行，后续各行独立路径。跨行但只认列表标记，避免把
    #     "已产出文件: x.md" 这类陈述误判成必需交付物（2026-11-22 qa_mario 现场）。
    _LIST_PATH_RE = re.compile(
        r"^\s*[-*•]\s*(`?" + _PATH + r"`?)",
        re.M,
    )
    for m in re.finditer(_WRITE_INTENT, text, re.IGNORECASE):
        # "不要写 ..." 中的写意图不是真实要求，后续列表路径也跳过
        if _NEGATION_RE.search(text[max(0, m.start() - 6):m.start()]):
            continue
        if _near_optional_hint(text, m.start()):
            continue
        if _is_past_reference(text, m.start()):
            continue
        sentence_end = text.find("。", m.start())
        if sentence_end == -1:
            sentence_end = len(text)
        for m2 in _LIST_PATH_RE.finditer(text[m.start():sentence_end]):
            _add(m2.group(1))

    # 2026-11-15 小雷考题 02_assign-seats 现场: 题目正文常见「Write your final answer to
    # '/app/results.txt'」这类英文写交付物指令。旧中文写意图正则完全漏掉，导致 02 写完
    # results.txt 后完成门没有必需文件契约；后续 01 续接又把 02 的回放摘要当成 01 任务，
    # 造成「缺少必需文件 results.txt」误报。只补写/保存/输出语义，不扩大 read/view 误杀。
    _EN_WRITE_INTENT = (
        r"(?:write(?:n|ing)?\s+(?:to|into|out\s+to)\s*|"
        r"save\s+(?:to|as)\s*|"
        r"output\s+(?:to|into)\s*|"
        r"put\s+(?:in|into|to)\s*)"
    )
    for m in re.finditer(
        _EN_WRITE_INTENT + r"[^。]{0,120}?(`?" + _PATH + r"`?)",
        text,
        re.IGNORECASE,
    ):
        if _near_optional_hint(text, m.start()):
            continue
        if _is_past_reference(text, m.start()):
            continue
        _add(m.group(1))

    # 2b) 「请在 <path> 创建/写入/生成 …」——写意图在路径**之后**
    # 2026-11-03 现场（run 1793680849 的 notes_md 节点）：任务写
    # 「请在文件 ~/Desktop/postfix_orch4/postfix_orch4_notes.md 创建 Markdown 笔记」，
    # 旧规则只认「写意图 + 路径」的顺序 → 必需文件为空 → 笔记被写进仓库根目录也照样
    # done（DAG success=True，而目标目录里只有 .py）。连接词只放行 路径下/路径/文件/
    # 目录下/处 —— `读取 /tmp/in.md 并生成摘要` 这类输入文件不误判（「并」不在白名单）。
    _AFTER_CONNECTOR = r"(?:路径下|路径|文件|目录下|处)"
    for m in re.finditer(
        r"(`?" + _PATH + r"`?)\s*" + _AFTER_CONNECTOR + r"?\s*" + _WRITE_INTENT,
        text,
        re.IGNORECASE,
    ):
        if _near_optional_hint(text, m.start()) or _is_past_reference(text, m.start()):
            continue
        _add(m.group(1))

    # 3) “在 <dir> 创建/写入 <file>” — 目录前缀与裸文件名关联
    for m in re.finditer(
        r"在\s+([\w~./\-]+(?:/[\w~.\-]+)*)\s+(?:创建|新建|写入|生成|保存)\s+"
        r"(`?[\w.\-]+\.(?:md|markdown|html?|py|json|txt|js|mjs|ts|tsx|css|ya?ml|toml|sh|csv)`?)",
        text,
        re.IGNORECASE,
    ):
        if not _near_optional_hint(text, m.start()):
            _add(m.group(1).rstrip("/") + "/" + m.group(2))

    # 4) 反引号路径 + 附近有写意图（覆盖“把结果放到 `reports/x.md`”）
    # 2026-12-20 oil-pipe 会话 b0f4a8a1 假阳性根因: 计划条目
    #   「3. **`…/application.yml`** - 核对 auth 是否已具备 Redis 依赖与
    #   `spring.redis` 配置（登录写 Redis 的前提）。」
    #   「登录写 Redis」的“写”语义对象是 Redis（登录把 token 写入 Redis），不是
    #   「写这个文件」；旧 ±50 字窗口在 goal store 落盘把换行压平后跨行拉进那个
    #   “写” → 「缺少必需文件」误报（同段文本磁盘版因缩进差 2 字符又不出窗，
    #   布局翻转判定）。现按方向拆分:
    #   · 路径**前**写意图: 保持 50 字窗（主模式「把结果放到 `x`」，X 是宾语）
    #   · 路径**后**写意图: 只认「紧邻路径的动补/动宾形」—— ≤12 字、且不含裸
    #     “写”（写入/写到/写完/落盘… 等复词才认），写* 族再过宾语守卫
    #     （`_after_intent_ok`）: 动词后是裸名词（如「写入 Redis」）不算写文件。
    _AFTER_WRITE_INTENTS = (
        r"(?:写入|写到|写为|写成|写完|写好|写下|写清|保存到|保存为|"
        r"落盘|落地|另存为)"
    )
    _AFTER_INTENT_WINDOW = 12
    for m in re.finditer(r"`(" + _PATH + r")`", text):
        start, end = m.span()
        if _near_optional_hint(text, start) or _is_past_reference(text, start):
            continue
        before = text[max(0, start - 50):start]
        after = text[end:min(len(text), end + _AFTER_INTENT_WINDOW)]
        hit = bool(re.search(_WRITE_INTENT, before, re.IGNORECASE))
        if not hit:
            _am = re.search(_AFTER_WRITE_INTENTS, after, re.IGNORECASE)
            if _am:
                hit = _after_intent_ok(text, end + _am.end())
        if hit:
            _add(m.group(1))

    return paths


def _after_intent_ok(text: str, pos: int) -> bool:
    """路径后紧邻写动词的宾语守卫 (2026-12-20 oil-pipe 假阳性)。

    「`a.yml` 写入 Redis 的前提」——「写入」的对象是 Redis（裸名词），不是写
    这个文件 → 不认。放行对象: 路径开头（反引号/~/.//）、中文词（「写入文件」）、
    带交付物扩展名的 ASCII 路径（`a.md` / README.md）、句末标点。
    """
    tail = text[pos:pos + 24].lstrip()
    if not tail:
        return True
    c = tail[0]
    if c in "`~./～" or "\u4e00" <= c <= "\u9fff":
        return True
    m = re.match(r"[A-Za-z0-9._\-]+", tail)
    if m:
        # ASCII 词: 只有长得像带扩展名的交付物路径才放行（「Redis」/「DB」不放行）
        return bool(re.search(
            r"\.(?:md|markdown|html?|py|json|txt|js|mjs|ts|tsx|css|ya?ml|toml|sh|csv)$",
            m.group(0), re.IGNORECASE))
    return True


def _clean_command(raw: str) -> str:
    cmd = str(raw or "").strip().strip("`'\"")
    cmd = re.split(r"[。；;\n]", cmd, maxsplit=1)[0]
    return cmd.strip().rstrip("，,.)]}")


def extract_required_test_commands(task_text: str) -> List[str]:
    """从任务文本提取明确要求的测试命令（去重保序）。

    若只写了“运行/执行/跑测试”但没给具体命令，返回通用 `pytest`。
    """
    text = strip_agent_scaffold(task_text)
    cmds: List[str] = []

    def _add(raw: str) -> None:
        cmd = _clean_command(raw)
        if cmd and cmd.lower() not in {c.lower() for c in cmds}:
            cmds.append(cmd)

    for m in _TEST_CMD_RE.finditer(text):
        if _near_optional_hint(text, m.start()) or _is_past_reference(text, m.start()):
            continue
        _add(m.group(1))
    for m in re.finditer(r"`([^`\n]+)`", text):
        span = m.group(1)
        if _near_optional_hint(text, m.start()) or _is_past_reference(text, m.start()):
            continue
        if re.search(_TEST_RUNNER, span, re.IGNORECASE):
            _add(span)

    # 2.5) 任务点名的自测脚本（`运行 python xxx.py`）——比通用 pytest 精确，
    # 提取到就不落下面的兜底（2026-11-03 run 1793667199 现场：明明跑了脚本自测，
    # 却被兜底正则塞成「必须跑 pytest」判死）。
    for _script in _extract_selftest_script_commands(text):
        _add(_script)

    # 2026-11-15: “bash 批改.sh / sh check_01.sh / 跑 verify.sh” 本身就是验收命令。
    # 只认带验收语义的脚本名，避免把 `bash build.sh` 误塞进 required tests。
    _ACCEPT_SH_RE = re.compile(
        r"(?:bash|sh|zsh)\s+[\w./-]*\b(?:批改|check|verify|test|run_?tests?)[\w.-]*\.sh\b",
        re.I)
    for m in _ACCEPT_SH_RE.finditer(text):
        if _near_optional_hint(text, m.start()) or _is_past_reference(text, m.start()):
            continue
        # 前置步骤语境："做完运行/完成后 ... bash xx.sh" 中的脚本是先做的步骤，
        # 不是本节点的测试要求（如 "做完运行 bash 批改.sh，pytest 全绿才算过关"）。
        _before = text[max(0, m.start() - 12):m.start()]
        if re.search(r"(?:做完|完成后)[^，。；;、\n]{0,8}\s*$", _before):
            continue
        _add(m.group(0))

    if not cmds:
        # 2026-11-23: JS/HTML 项目不应被要求跑 pytest —— JS 项目用 node --check /
        # 浏览器自测，pytest 不存在于 JS 生态。若任务文本或写入路径涉及 JS/HTML，
        # 跳过通用 pytest 兜底。
        _is_js_project = bool(re.search(
            r"\.js\b|\.mjs\b|\.html?\b|浏览器|双击|Canvas|HTML5|JavaScript|JS 模块|node\s+--check",
            text,
            re.IGNORECASE,
        ))
        if not _is_js_project:
            # 通用兜底只认**祈使的运行动词**紧邻“测试”。2026-10-28 真机 (run 1793164919):
            # 旧版把 `验证` 也算运行动词、允许 20 字间隔，于是 eval 节点 prompt 里内插的
            # 上游回答 "模型声称已验证/测试通过" 被判成"要求跑 pytest"，而任务根本没提
            # 测试 → 节点 completion_contract_unmet 判死。"验证/测试通过" 是**描述结论**，
            # 不是指令；真正的指令是 运行/执行/跑/run。
            _generic = re.search(
                r"(?:运行|执行|跑|run)[^。\n]{0,6}(?:测试|tests?)",
                text,
                re.IGNORECASE,
            )
            if (
                _generic
                and not _near_optional_hint(text, _generic.start())
                and not _is_past_reference(text, _generic.start())
            ):
                _add("pytest")
    return cmds


def _args_of(result: Dict[str, Any]) -> Dict[str, Any]:
    tc = (result or {}).get("tool_call") or {}
    args = tc.get("arguments") or {}
    if isinstance(args, str):
        try:
            import json
            args = json.loads(args)
        except Exception:
            args = {}
    return args if isinstance(args, dict) else {}


def _command_text(result: Dict[str, Any]) -> str:
    args = _args_of(result)
    return str(args.get("command") or args.get("code") or "")


def _test_output_ok(result: Dict[str, Any], command: str, required: str) -> bool:
    """测试命令是否真的跑过且没有失败。"""
    if not (result or {}).get("success"):
        return False
    # 2026-11-09 事实回执: 优先看结构化退出码。
    # 旧口径靠工具层 success + 文本里抠 "N failed"，但 pytest 跑挂时 execute_shell
    # 工具层往往仍 success=True（退出码只进文本，而本地模式文案未必含 "failed" 字样）
    # → 跑红被当成跑绿。did_pass=False（有回执且退出码非 0 / 工具层失败）直接判红；
    # 无回执（老快照/未知）退回纯文本口径，行为不变。
    try:
        from core.multi_agent_v2.tools.fact_receipt import did_pass as _fact_did_pass
        if _fact_did_pass(result) is False:
            return False
    except Exception:
        pass
    cmd_l = command.lower()
    req_l = required.lower()
    if "--collect-only" in cmd_l and "--collect-only" not in req_l:
        return False
    text = str((result or {}).get("result") or "").lower()
    # pytest / unittest 汇总：N failed / N errors > 0 即失败
    for m in re.finditer(r"\b(\d+)\s+(failed|errors?)\b", text):
        try:
            if int(m.group(1)) > 0:
                return False
        except ValueError:
            pass
    if "failed" in text and "0 failed" not in text:
        return False
    if "traceback (most recent call last)" in text:
        return False
    if "no tests ran" in text or "collected 0 items" in text:
        return False
    return True


# ⑤b 补: `pytest` 必须出现在**命令词位置**, 不能出现在路径片段里。
# 旧口径 `"pytest" in c` 是裸子串 —— 在名为 `pytest-of-x/` 的目录里跑任何脚本
# (`bash /…/pytest-3/build.sh`) 都会被认成"跑了 pytest", 等于把验证器证据门
# 开成"路径里带 pytest 就算验证过"。词边界 + 前面不能是 `/`/`. `/-`/词字符。
_PYTEST_WORD_RE = re.compile(r"(?:^|[^\w/.\-])(?:pytest|py\.test)\b", re.I)


def _test_family(cmd: str) -> str:
    c = cmd.lower()
    if _PYTEST_WORD_RE.search(c):
        return "pytest"
    if "unittest" in c:
        return "unittest"
    # 直接跑交付物本身当自测（`python3 sort.py`）—— 单独一族，按 basename 比对，
    # 任务写 `~/Desktop/x/a.py`、实际跑 `/Users/Admin/Desktop/x/a.py` 要认同一份。
    if _py_script_path(c):
        return "py-script"
    if "npm" in c or "pnpm" in c or "yarn" in c:
        return "node"
    if "go test" in c:
        return "go"
    if "cargo test" in c:
        return "cargo"
    if "tox" in c:
        return "tox"
    if "nox" in c:
        return "nox"
    if "run_tests.sh" in c:
        return "script"
    # ⑤b 封装 .sh 脚本 (bash check_0X.sh / bash 批改.sh / bash verify.sh):
    # 小雷考题这类"批改脚本内部跑 pytest"的场景, 外层命令本身不含 pytest 关键字,
    # 旧口径归到裸命令串 c → 与 required="pytest" 判不同族 → missing_tests。
    # 识别"bash/sh 执行 .sh 脚本" → 归 shell-script 族, 由 _command_matches_required
    # 决定 (脚本名是测试入口时) 是否与 pytest 族等价。
    if re.search(_SH_SCRIPT_RUN_RE, c):
        return "shell-script"
    return c


# 任务点名的测试目标 token（2026-11-09 任务↔事实绑定精确匹配）：
#   ① testXxx 开头的目录（tests/ test_dir/）——允许以 `/` 结尾
#   ② test_xxx / xxx_test 文件（pytest 命名约定，.py/.js/.ts 等）
#   ③ TestXxx / XxxTest 类名
# 只从命令串尾部提取（排除 `pytest` 后剩余部分），避免把 `python3 -m pytest`
# 这类解释器路径误当测试目标。
_TEST_TARGET_TOKEN_RE = re.compile(
    r"(?:test(?:s|_dir)?/[\w.\-]*"
    r"|\btest[_\w]*\.(?:py|js|mjs|ts|tsx|go|rs)"
    r"|\b(?:Test[\w]+|[\w]+Test)\b)"
)

# ⑤b 封装 .sh 脚本识别 (2026-11-10 小雷考题 02a18345 现场)
# `bash check_0X.sh` / `bash 批改.sh` / `bash verify.sh` — 外层命令不含 pytest 关键字,
# 脚本**内部**才真正调 pytest。旧口径把外层当裸命令 → 与 required="pytest" 判不同族
# → missing_tests, 最正常的"跑批改脚本"完成路径反被判死。
# 修法: 外层跑 .sh 脚本归 "shell-script" 族; 匹配时若脚本名/正文是测试入口
# (check_*/verify*/批改/test_* + 正文含 pytest/test runner), 与 pytest 族等价。
_SH_SCRIPT_RUN_RE = re.compile(r"\b(?:bash|sh|zsh)\s+[^\n;&|]*\.sh\b")
# 2026-11-15 小雷考题 02_assign-seats 现场: 题目只说「运行 bash 批改.sh / 跑 check.sh」，
# 没显式写 pytest 命令时，旧 extract_required_test_commands 会返回空；但后续完成门仍需要
# 把这类批改脚本归到 test runner。下面补一条“bash/sh 执行批改/check/verify 脚本”的测试要求。
_SH_TEST_ENTRY_NAME_RE = re.compile(
    r"(?:check|verify|批改|grade|test|run_?tests?)[\w./\-]*\.sh\b", re.I)
_SH_TEST_ENTRY_BODY_RE = re.compile(
    r"pytest|py\.test|python\w*\s+-m\s+(?:pytest|unittest)"
    r"|verify\.sh|run_?tests?\.sh|npm\s+(?:run\s+)?test|make\s+test|go\s+test", re.I)


def _script_is_test_entry(command: str) -> bool:
    """`bash x.sh` 封装的脚本是不是"测试入口"。

    判定 (任一命中):
      ① 脚本名带测试入口语义 (check_*.sh / 批改.sh / verify.sh / test_*.sh / run_tests.sh)
      ② 脚本正文 (前 4KB) 含 pytest/test runner 调用
    脚本读不到时只走 ①, 不臆测。
    """
    c = str(command or "")
    m = re.search(r"\b(?:bash|sh|zsh)\s+(?:-\S+\s+)*([^\n;&|]+?\.sh)", c)
    script = (m.group(1) if m else "").strip("'\"")
    if not script:
        return False
    # ① 只看**脚本 basename** 的名字语义 (路径里的父目录名如 pytest 临时目录的
    #    test_xxx 不能干扰判定 — 2026-11-10 02a18345 守卫 tmp_path 现场)。
    if _SH_TEST_ENTRY_NAME_RE.search(os.path.basename(script)):
        return True
    # ② 读脚本正文 (前 4KB), 含 pytest/test runner 调用
    try:
        p = os.path.expanduser(script)
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                if _SH_TEST_ENTRY_BODY_RE.search(fh.read(4000)):
                    return True
    except Exception:
        pass
    return False


def _command_targets(command: str) -> List[str]:
    """命令实际跑的测试目标 token（pytest tests/test_a.py → tests/test_a.py）。"""
    c = str(command or "")
    # 剥掉解释器/框架前缀，从第一个路径/目标样 token 开始
    m = re.search(
        r"(?:pytest|py\.test|unittest|npm\s+(?:run\s+)?|go\s+test|cargo\s+test)\s*(.*)",
        c, re.I)
    body = m.group(1) if m else c
    return [t.lower() for t in _TEST_TARGET_TOKEN_RE.findall(body)]


def _command_matches_required(command: str, required: str) -> bool:
    """任务要求的测试命令 vs 实际跑的命令，是否"同一件事"。

    2026-11-09 精确匹配（任务↔事实绑定）：任务点名了测试目标
    （tests/test_a.py / TestFoo 等）时，实际命令也必须覆盖**同名目标**
    （子串 / 目录包含），否则跑 `pytest` 全量、`python app.py` 冒烟
    都算"跑的不是任务点名的那个" → 契约门判 missing_tests。
    任务没点名目标（裸 `pytest` / `npm test`）→ 同族命令即算，不误杀。
    """
    cmd_l = command.lower()
    req_l = required.lower()
    if _test_family(required) == "py-script":
        # 同一份脚本不管写法（相对名 / 绝对路径 / ./ 前缀）都算跑过。
        req_p = os.path.basename(os.path.expanduser(_py_script_path(required)))
        cmd_p = _py_script_path(command)
        if not req_p or not cmd_p:
            return False
        return os.path.basename(os.path.expanduser(cmd_p)) == req_p
    # ⑤b 封装 .sh 脚本 (bash check_0X.sh / bash 批改.sh) 内部跑 pytest:
    # 脚本名/正文是测试入口时, 视为与 pytest 族等价 — 小雷考题的"批改脚本"
    # 是最正常的完成路径, 不能判 missing_tests。仅当 required 本身就是 pytest/
    # unittest/shell-script 族时才放行, 避免 `bash build.sh` 顶替 npm test 等误杀。
    if _test_family(command) == "shell-script":
        if _test_family(required) in ("pytest", "unittest", "shell-script"):
            if _script_is_test_entry(command):
                return True
        return False
    if _test_family(required) == "pytest" and _test_family(command) != "pytest":
        return False
    if _test_family(required) != "pytest" and _test_family(command) != _test_family(required):
        return False
    # 任务点名了测试目标 → 命令也必须点名**同名目标**才算"跑了任务要的那次"。
    # 跑 `pytest` 全量（没点名目标）不能顶替 `pytest tests/test_a.py` 的要求 ——
    # 这正是"任务↔事实"要绑死的缝（2026-11-09 demo5：跑的不是任务点名的那个）。
    req_tokens = _command_targets(required)
    if not req_tokens:
        return True  # 任务没点名目标（裸 pytest / npm test）→ 同族即可
    cmd_tokens = _command_targets(command)
    cmd_dirs = [t for t in cmd_tokens if t.endswith("/")]
    for rt in req_tokens:
        base = rt.rstrip("/")
        # ① 命令目标里直接包含同名目标（全量 vs 点名同一文件/类）
        covered = any(rt in ct or base in ct for ct in cmd_tokens)
        # ② 命令跑的是目录（pytest tests/）→ 覆盖其下同名文件目标
        covered = covered or any(
            ct.rstrip("/") and rt.startswith(ct.rstrip("/"))
            for ct in cmd_dirs
        )
        if not covered:
            return False
    return True


# 裸文件名的落点猜测。任务写"在桌面创建文件 writer_verify.txt"时, 提取器只能
# 拿到裸文件名 (没有目录), 旧判定直接用 cwd 拼路径 → 桌面上的真文件被判缺失。
_COMMON_OUTPUT_DIRS = ("~/Desktop", "~/Downloads", "~/Documents")

# execute_shell 命令里的重定向写目标（2026-11-22 F3b：`echo > file` 也是真
# 写盘，旧写证据面只认 write_file/edit_file 参数 → 完成契约驳回真交付）。
# 过滤与外层 /goal 证据面（cli/handlers/loop_handler.py 同名逻辑）同口径：
# - `>`/`>>` 数字 fd 前缀（2>/dev/null）用 lookbehind 拦掉；
# - /dev 设备、变量（$）、通配（*? 使目标不完整）不算文件写（宁缺勿假）；
# - 引号内容先剥掉，防 `echo "a > b"` 的引号内 `>` 产生假目标。
_SHELL_REDIRECT_RE = re.compile(r"(?<!\d)(>>?)\s*([A-Za-z0-9._~/\-]+)")
_SHELL_TEE_RE = re.compile(r"\btee(?:\s+-a)?\s+([A-Za-z0-9._~/\-]+)")
_SHELL_QUOTE_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
_SHELL_DEV_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}


def _shell_redirect_targets(command: str) -> List[str]:
    """从 shell 命令里提取「可能真写盘」的重定向目标（`>`/`>>`/`tee`）。"""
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


def _written_paths(results: Iterable[Dict[str, Any]]) -> List[str]:
    """本次 run 里真正写成功的文件路径。

    两类证据（2026-11-22 F3b 起）：
    - write_file / edit_file 的 path 参数（旧口径）；
    - execute_shell **成功**条目的重定向写目标（`echo > x` 也是交付；
      失败命令没写成功，不是证据）。
    """
    out: List[str] = []
    for r in results:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call") or {}
        args = _args_of(r)
        if tc.get("name") in ("write_file", "edit_file"):
            for key in ("path", "file_path", "filename", "target"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    out.append(_normalize_written_path(val.strip()))
                    break
        elif tc.get("name") == "execute_shell":
            cmd = args.get("command") or args.get("cmd")
            if isinstance(cmd, str):
                for t in _shell_redirect_targets(cmd):
                    if t not in out:
                        out.append(_normalize_written_path(t))
    return out


def _required_file_present(
    path: str, written: List[str], hint_dirs: Iterable[str] = (),
    required_siblings: Iterable[str] = (),
) -> bool:
    """必需文件是否存在 (2026-10-27 端到端真机)。

    现场: 任务"在桌面创建文件 writer_verify.txt" → 契约只提到裸文件名
    `writer_verify.txt` → `os.path.exists("writer_verify.txt")` 按 cwd 判 → 缺
    → 节点 completion_contract_unmet 判死, 而文件老老实实躺在
    `/Users/Admin/Desktop/writer_verify.txt`。

    **目录是我们猜的, 文件是它真写的** —— 所以裸文件名不能只认 cwd:
      1. cwd / 原样路径存在 → 满足
      2. 本次 run 里成功写过同 basename 的文件 → 满足 (写哪儿都算交付)
      3. 常见用户目录 (~/Desktop ~/Downloads ~/Documents) 下有同 basename → 满足
      4. 任务文本里点到的目录下有同 basename → 满足 (上游 agent 已产出)
    明确给了目录的路径 (含 `/`) 仍严格按该路径判定 —— 不放过"写错地方"。
    唯一豁免 (2026-12-20 oil-pipe 会话 b0f4a8a1): 任务文本**自己点名的目录**
    (hint_dirs) 下按同一子路径原样物理存在 → 视为 present —— cwd ≠ 任务所在
    目录时, 这是路径解析口径问题, 不是"写错地方" (见下方实现处注释)。

    2026-11-22 F3b 补 4b: 提取器双发（同任务同出裸名 + 拼接路径，如
    "在 /tmp/x 创建 demo.txt" → ['demo.txt', '/tmp/x/demo.txt']）里，
    共提取的 sibling 显式路径真在盘上时，裸名条目不再单独卡门 ——
    同一份交付意图的去重，显式条目仍走上面严格判定，不放宽"写错地方"。
    """
    p = os.path.expanduser(str(path or "").strip())
    if not p:
        return False
    # Category 2: 同时检查 agent-service/ 前缀变体
    # 仅对相对路径应用：如果是相对路径且不带前缀，尝试加上 agent-service/；
    # 如果是相对路径且带前缀，尝试去掉前缀；绝对路径保持原样检查
    p_variants = [p]
    rel_prefix = AGENT_SERVICE_PREFIX
    if not os.path.isabs(p):  # 相对路径才做前缀转换
        if not p.startswith(rel_prefix):
            p_variants.append(rel_prefix + p)
        else:
            p_variants.append(p[len(rel_prefix):])
    # 同时也检查去掉前缀后的相对路径（兼容已带前缀的情况）
    for variant in p_variants:
        if os.path.exists(variant):
            return True
    base = os.path.basename(p.rstrip("/"))
    if not base:
        return False
    written_norm = [os.path.expanduser(str(w).strip()) for w in written if str(w or "").strip()]
    # 精确路径命中 → 满足。2026-11-02: task 文本写 `~/a/b/x.md`, agent 提交给
    # write_file 的 path 参数也可能原样是 `~/a/b/x.md`, 契约提取时 required 已经
    # expanduser 成绝对路径, 两边不做同样归一就永远对不上(误判缺少)。
    if p in written_norm:
        return True
    # 2026-12-05 worktree/主仓落点豁免（session 51849de0 根因①）:
    # 必需文件在预期路径不存在，但在会话本次真写过的某个根目录下按同一子路径
    # 真在盘上 → 豁免（位置写错不应判缺，只要文件物理存在于会话用过的某个根）。
    # 置于 is_bare 早返回之前，使含 "/" 的必需路径（如 wt_root/src/feature.py）
    # 也能走备选根豁免。
    _alt_roots = _alternative_roots_from_written(written)
    if _alt_roots and _exists_in_alternative_root(p, _alt_roots):
        return True
    is_bare = "/" not in p and os.sep not in p
    if not is_bare:
        # 含 / 的相对路径: 原样按 cwd 判, 外加任务文本点名的目录 (hint_dirs) 下
        # 按同一相对子路径物理存在也算交付 (2026-12-20 oil-pipe 会话: 任务点名
        # /Users/Admin/Desktop/oil-pipe, 交付物写 pipeline-auth/src/…/application.yml,
        # cwd 却是别处 → 原样 cwd 判不存在, 但任务点名目录下的子路径物理存在)。
        if hint_dirs:
            for _hint in hint_dirs:
                _hint_exp = os.path.expanduser(str(_hint or "").strip())
                if _hint_exp and os.path.exists(os.path.join(_hint_exp, p)):
                    return True
        return False
    # 若已有可用根但均未命中该文件，不再按 basename 兜底——避免把非根目录
    # 写进的同名文件（如 scratch 而非主仓）误判为交付。
    if _alt_roots:
        return False
    if any(os.path.basename(w.rstrip("/")) == base for w in written_norm):
        return True
    # 4b (2026-11-22): sibling 显式路径同 basename 且真在盘上 → 裸名视为已交付
    for s in required_siblings:
        s = os.path.expanduser(str(s or "").strip())
        if s and s != p and os.path.basename(s.rstrip("/")) == base and os.path.exists(s):
            return True
    # 2026-11-20 真机: _COMMON_OUTPUT_DIRS 默认是 ("~/Desktop", ...) 带波浪号,
    # 这里若只 expanduser(hint_dirs) 而不展开默认值, os.path.exists("~/Desktop/x")
    # 不认 ~ → 裸文件名写到桌面仍判缺失, 外层 /goal 空转到 max_iterations。
    # 统一对所有候选目录 expanduser。
    dirs = [os.path.expanduser(str(d)) for d in _COMMON_OUTPUT_DIRS] + [
        os.path.expanduser(str(d)) for d in hint_dirs if str(d).strip()
    ]
    return any(os.path.exists(os.path.join(d, base)) for d in dirs)


# ═══════════════════════════════════════════════════════════════════════════
# worktree / 主仓 落点豁免（2026-12-05, session 51849de0 P1-3 现场）
#
# 现场: 计划 §1 要求 agent 在 git worktree（vtr-class-activity-p13, baseline
# 6047e25）里干活，agent 实际把功能代码写进了主仓 /Users/Admin/Desktop/vtr-class
# （漂移到分支 feature/activity-admin-discussion @ 9aadc87）。完成契约按
# **worktree 基线**前缀解析必需文件 → 报「位置写错了 / 缺少必需文件」，
# 而每个必需文件在主仓里都物理存在。
#
# 设计选择（单一来源，别复制第二份）: 备选根**只从本次 run 的写证据面推导**
# （`_written_paths` 的父目录）——不硬编码 Desktop / 任何仓路径。判据:
# 必需文件在预期路径（含 basename 兜底）不存在、但在「会话本次真写过的某个
# 根目录」下按同一相对子路径真在盘上（**存在即豁免**，不要求写证据里有同名
# 文件——plan §1 那种"在 worktree 改代码"的写点往往根本没出现在工具流水里）。
# 宁放勿误杀的边界: 只有 ≥2 个写证据都落在同一个根才认可该根（单次写到
# /tmp/scratch/ 不算会话的真实工作根）。真写错地方且哪儿都没有 → 不豁免，
# 照旧硬拦（门不是 no-op）。
# ═══════════════════════════════════════════════════════════════════════════

# 根目录候选的绝对深度下限：worktree/主仓/克隆目录通常在盘上 4 层深
# （/Users/<u>/Desktop/<repo>、/Users/<u>/.claude/worktrees/x、
# /Volumes/<v>/<repo>），而 /tmp/<x> 这类 scratch 只有 3 层，一律不认。
_ALT_ROOT_MIN_DEPTH = 4


def _alternative_write_roots(written: List[str]) -> List[str]:
    """从本次 run 的写证据里推「会话真用过的根目录」。

    根 = 写证据路径里出现 ≥2 次的父目录、绝对路径、深度 ≥3 且不重复。
    （worktree/主仓/克隆目录的写点都在 3 层及以下；tmp scratch 深度 2 不入。）
    """
    counts: Counter = Counter()
    seen: List[str] = []
    for w in written or []:
        w = os.path.expanduser(str(w or "").strip())
        if not w or not os.path.isabs(w):
            continue
        d = os.path.dirname(w)
        if d not in seen:
            seen.append(d)
        counts[d] += 1
    out: List[str] = []
    for d in seen:
        if counts[d] >= 2 and d.count(os.sep) >= _ALT_ROOT_MIN_DEPTH:
            out.append(os.path.normpath(d))
    return out


def _subpath_of(p: str, root: str) -> Optional[str]:
    """p 相对 root 的子路径（normpath 后按 os.sep 边界比，防 /a/b 撞 /a/bc）。"""
    P = os.path.normpath(os.path.expanduser(p))
    R = os.path.normpath(os.path.expanduser(root))
    if P == R:
        return ""
    if P.startswith(R + os.sep):
        return P[len(R):].lstrip(os.sep)
    return None


def _exists_in_alternative_root(p: str, roots: List[str]) -> Optional[str]:
    """必需路径在任一备选根下按同一子路径真在盘上 → 返回该根，否则 None。

    p 是裸文件名（无 `/`）时：root 下直接有同名文件也算（与 `_required_file_present`
    的 basename 兜底同口径）。目录型必需路径（以 / 结尾）：root 下同名子目录存在即可。
    p 在备选根之外（如 worktree 路径，不在任何备选根下）时：尝试 p 的子路径后缀
    （≥2 个路径分量）在各备选根下是否存在，避免 /a/b 误撞 /a/bc。
    """
    base = os.path.basename(p.rstrip("/"))
    if not base:
        return None
    P = os.path.normpath(os.path.expanduser(p))
    is_bare = "/" not in p and os.sep not in p
    # 把 P 拆成分量，用于子路径后缀匹配（如 /a/b/wt-root/src/feature.py → src/feature.py）
    parts: List[str] = []
    _tmp = P
    while True:
        _head, _tail = os.path.split(_tmp)
        if _tail:
            parts.append(_tail)
        if not _head or _head == _tmp:
            break
        _tmp = _head
    parts.reverse()
    for r in roots:
        if not os.path.isdir(r):
            continue
        R = os.path.normpath(os.path.expanduser(r))
        # Case 1: p 直接在该根下
        sub = _subpath_of(p, r)
        if sub is not None:
            cand = os.path.join(R, sub) if sub else R
            if os.path.exists(cand):
                return r
        # Case 2: p 是裸文件名 → 根/文件名
        elif is_bare:
            if os.path.isfile(os.path.join(R, base)):
                return r
        # Case 3: p 在别的根下（非裸）→ 试 p 的子路径后缀（≥2 分量）在各备选根下
        else:
            for i in range(len(parts) - 2, -1, -1):
                sub = os.sep.join(parts[i:])
                cand = os.path.join(R, sub)
                if os.path.exists(cand):
                    return r
    return None


def _alternative_roots_from_written(written: List[str]) -> List[str]:
    """写证据面 → 备选根目录（供 `evaluate_completion_contract` 单一来源用）。

    2026-12-05 session 51849de0：会话真用过的主仓/worktree 根才入候选；
    单个写点（如一次写进 /tmp/scratch）不构成根。
    """
    return _alternative_write_roots(written)


# 任务文本里出现的目录（以 / 结尾的路径 token）。用于裸文件名兜底：
# run 1793168767 的 result 节点被判 `缺少必需文件: search_a_invalid.md`（裸名），
# 而文件就在同一段 prompt 反复提到的 /tmp/pat9/ 下。
_DIR_TOKEN_RE = re.compile(r"(?:~|/)[^\s`'\"（）()，。；;、<>|]*/")


def _dirs_mentioned_in(text: str) -> List[str]:
    out: List[str] = []
    for d in _DIR_TOKEN_RE.findall(str(text or "")):
        if d not in out:
            out.append(d)
    return out[:24]


def _owned_by_this_node(paths: List[str], required_files: List[str], written: List[str]) -> bool:
    """脚本是不是**本节点**的交付物（按 basename 比对，容忍相对/绝对写法差异）。"""
    bases = set()
    for p in list(required_files) + list(written):
        b = os.path.basename(os.path.expanduser(str(p or "")).rstrip("/"))
        if b:
            bases.add(b)
    for raw in paths:
        b = os.path.basename(os.path.expanduser(str(raw or "")).rstrip("/"))
        if b and b in bases:
            return True
    return False


def _drop_unowned_script_tests(
    tests: List[str], required_files: List[str], written: List[str]
) -> List[str]:
    """`py-script` 族的测试命令只在「本节点要交出这个脚本」时才强制。

    2026-11-05 现场（run 1793846293 斐波那契三件套）：`readme_doc` / `index_summary`
    两个**文档节点**的任务里写着「运行方式：`cd … && python3 fib.py`」+「自测说明」，
    于是 `fib.py` 被提成本节点的测试要求 → `尚未运行任务要求的测试: fib.py` → 各触发
    一次 failover 重派（每个白烧 ≈30s）。

    同一段 prompt 里「描述别人的脚本怎么跑」和「要求自己跑」字面无法区分，只能看
    **归属**：脚本是本节点的写入交付物（写入意图 / 本 run 真 write_file 过）→ 强制；
    否则（上游产物、预存脚本、文档里的用法示例）→ 不强制（宁缺勿误杀）。
    """
    kept: List[str] = []
    for t in tests:
        if _test_family(t) != "py-script":
            kept.append(t)
            continue
        script = _py_script_path(t)
        if not script or _owned_by_this_node([script], required_files, written):
            kept.append(t)
    return kept


def evaluate_completion_contract(
    task_text: str,
    tool_results: Iterable[Dict[str, Any]] | None,
    *,
    can_write: bool = True,
    node_task: str = "",
) -> Dict[str, Any]:
    """评估任务契约。返回 dict（ok / missing_files / missing_tests / failed_tests / detail）。

    2026-10-29 参数 `node_task`: 子代理节点自己的**原始任务**（非组合体）。
    若传入则"必需文件/测试命令"只从它提取 —— 组合任务（task_text）里夹带的
    上游 agent 回答路径、脚本模板变量实参一律不算本节点要求。

    根因: ⑦/⑩/⑧ 真机反复出现"节点没写文件 A 却报缺少必需文件 A"，
    因为 LLM 生成的 workflow 脚本用模板变量 `const path="/tmp/x.md"` +
    反引号串拼 prompt，js_workflow 又注入"全局任务 + 上游回答"，组合文本里
    同时出现设计节点的 A 和审查节点的 B → 全被提成本节点必需文件。
    `node_task` 让提取只看节点自己的任务（`_goal_anchor` 剥过的原任务）。

    2026-11-05 追加：`py-script` 族测试命令还要过**归属**过滤
    （`_drop_unowned_script_tests`）—— 文档节点写「运行方式：python3 fib.py」
    不等于它要跑 fib.py。
    """
    results = list(tool_results or [])
    _src = node_task.strip() or task_text
    required_files = extract_expected_write_paths(_src) if can_write else []
    required_tests = extract_required_test_commands(_src) if can_write else []
    written = _written_paths(results)
    hint_dirs = _dirs_mentioned_in(_src)
    if required_tests:
        required_tests = _drop_unowned_script_tests(required_tests, required_files, written)

    missing_files = [
        p for p in required_files
        if not _required_file_present(
            p, written, hint_dirs,
            # 2026-11-22 F3b: 双发提取（裸名 + 拼接路径）的去重兜底
            required_siblings=[q for q in required_files if q != p],
        )
    ]

    # 2026-12-05 session 51849de0 (P1-3): worktree/主仓 落点豁免。
    # 计划 §1 要求在 worktree 基线里干活，agent 实际写进了主仓（或相反）→
    # 契约按 worktree 前缀查 → 全判「缺少/位置写错」。只要必需文件在**会话
    # 本次真写过的根目录**（_alternative_roots_from_written）下按同一子路径
    # 物理存在，就视为 PRESENT（落点足以交付）：从 missing_files 摘掉，
    # 硬拒降级放行。备选根全部没有 → 照旧硬拦，门不是 no-op。
    alt_roots = _alternative_roots_from_written(written)
    if alt_roots and missing_files:
        for p in list(missing_files):
            if _exists_in_alternative_root(p, alt_roots):
                missing_files.remove(p)

    missing_tests: List[str] = []
    failed_tests: List[str] = []
    if required_tests:
        test_runs: List[Tuple[str, Dict[str, Any]]] = []
        for r in results:
            tc = (r or {}).get("tool_call") or {}
            if tc.get("name") not in ("execute_shell", "execute_python"):
                continue
            test_runs.append((_command_text(r), r))
        for req in required_tests:
            matched = [
                (cmd, r) for cmd, r in test_runs
                if _command_matches_required(cmd, req)
            ]
            if not matched:
                missing_tests.append(req)
                continue
            if not any(_test_output_ok(r, cmd, req) for cmd, r in matched):
                failed_tests.append(req)

    detail_parts: List[str] = []
    if missing_files:
        detail_parts.append("缺少必需文件: " + ", ".join(missing_files[:5]))
    # 2026-11-03 现场（run 1793680849）: 任务要求
    # `~/Desktop/postfix_orch4/postfix_orch4_notes.md`，模型写成
    # `<仓库根>/postfix_orch4_notes.md`（`~/Desktop/<目录>/` 整段丢了）。
    # 只报「缺少必需文件: X」模型不知道「X 其实写了、只是放错地方」，
    # 容易重写一份或干脆放弃 —— 把「你写到了哪儿」直接说出来。
    # 2026-12-05: 只对**仍然缺失**的文件报「位置写错了」（被豁免的已不在
    # missing_files 里，天然不产生硬拒文案）。
    wrong_locations: Dict[str, str] = {}
    for p in missing_files:
        base = os.path.basename(p.rstrip("/"))
        if not base:
            continue
        for w in reversed(written):
            if os.path.basename(w.rstrip("/")) == base and w != p:
                wrong_locations[p] = w
                break
    if wrong_locations:
        detail_parts.append(
            "位置写错了: "
            + "；".join(
                f"{os.path.basename(p)} 写到了 {w}，任务要求 {p}"
                for p, w in list(wrong_locations.items())[:3]
            )
            + "（把内容写到要求的完整路径，不要只落一个文件名）"
        )
    if missing_tests:
        detail_parts.append("尚未运行任务要求的测试: " + "；".join(missing_tests[:3]))
    if failed_tests:
        detail_parts.append("测试未通过: " + "；".join(failed_tests[:3]))
    detail = "；".join(detail_parts)
    ok = not (missing_files or missing_tests or failed_tests)
    return {
        "ok": ok,
        "required_files": required_files,
        "missing_files": missing_files,
        "wrong_locations": wrong_locations,
        "required_tests": required_tests,
        "missing_tests": missing_tests,
        "failed_tests": failed_tests,
        "detail": detail,
    }


def contract_progress_block(
    verdict: Optional[Dict[str, Any]],
    tool_results: Iterable[Dict[str, Any]] | None,
) -> Dict[str, Any]:
    """收尾弹窗「任务进度核对」数据块 (2026-12-20 oil-pipe 会话现场)。

    用户原话：「他没说我哪些完成了，也没说哪些没完成，他就说一个任务完没
    完成，我哪知道他完成到哪了？」旧弹窗只问「继续 / 收手」，不列进度 →
    用户无法判断该点哪个。

    core 零 UI 红线不变：只产**纯数据**（CLI 侧渲染成 ✅已完成 / ❌未完成 /
    ▶下一步 三行）。数据面:
      written    — 本次 run 真写过的文件 (basename, 去重, 截 5)
      tools_ok / tools_fail — 工具流水成功 / 失败计数
      open_items — 未满足契约项 (缺文件 / 未跑测试 / 测试未过, 截 5)
      next_step  — 「下一步做什么」一句话
    verdict 为 None 时（调用方未算）返回空进度块，不阻断。
    """
    _v = verdict or {}
    results = list(tool_results or [])
    _written = _written_paths(results)
    seen: List[str] = []
    for _w in _written:
        _b = os.path.basename(str(_w).rstrip("/"))
        if _b and _b not in seen:
            seen.append(_b)
    _written5 = seen[:5]
    _ok = sum(1 for r in results if (r or {}).get("success"))
    _fail = len(results) - _ok
    open_items: List[str] = []
    for _f in list(_v.get("missing_files") or [])[:5]:
        open_items.append("缺少必需文件: " + str(_f))
    for _t in list(_v.get("missing_tests") or [])[:5]:
        open_items.append("尚未运行: " + str(_t))
    for _t in list(_v.get("failed_tests") or [])[:5]:
        open_items.append("测试未通过: " + str(_t))
    open_items = open_items[:5]
    next_step = (
        "补齐上述缺项 → 重跑验证器 → 贴出通过输出再收尾"
        if open_items else "契约已满足，可直接收尾"
    )
    return {
        "written": _written5,
        "tools_ok": _ok,
        "tools_fail": _fail,
        "open_items": open_items,
        "next_step": next_step,
    }
