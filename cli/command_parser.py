"""命令解析器模块 - Claude Code风格的命令前缀系统

支持的命令前缀:
    /help      - 显示帮助信息
    /run       - 执行工作流
    /analyze   - 数据分析
    /scrape    - 数据爬取
    /automate  - GUI自动化
    /chat      - 进入聊天模式
    /status    - 系统状态
    /quit      - 退出
    /exit      - 退出
    /clear     - 清屏
    /history   - 查看历史记录
    /debug     - 调试模式切换
    /think     - 思考模式切换

示例:
    /run "帮我爬取微博热搜"
    /analyze wordcloud --file data.csv
    /automate open_app --app Safari
    /chat deep
"""

import re
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class CommandType(Enum):
    """命令类型枚举"""

    HELP = "help"
    RUN = "run"
    ANALYZE = "analyze"
    SCRAPE = "scrape"
    AUTOMATE = "automate"
    CHAT = "chat"
    STATUS = "status"
    QUIT = "quit"
    EXIT = "exit"
    CLEAR = "clear"
    HISTORY = "history"
    DEBUG = "debug"
    THINK = "think"
    PLAN = "plan"
    MCP = "mcp"
    GAME = "game"
    FUN = "fun"
    ART = "art"
    AGENT = "agent"
    REVIEW = "review"
    CONFIG = "config"
    PLUGIN = "plugin"
    MODEL = "model"
    SMART = "smart"
    ORCHESTRATE = "orchestrate"
    TASK_AGENT = "task_agent"       # 用子代理执行 task
    EXPLORE_AGENT = "explore_agent" # 用子代理(explore角色)探索
    ANALYZE_AGENT = "analyze_agent" # 用子代理(analyze角色)分析
    BUILD_AGENT = "build_agent"     # 用子代理(build角色)构建
    RESET = "reset"
    TEST = "test"
    TOOLS = "tools"
    SHOW = "show"
    WORKFLOWS = "workflows"
    # 会话/上下文管理命令（对标 hermes CLI）
    SAVE = "save"
    COMPRESS = "compress"
    UNDO = "undo"
    TITLE = "title"
    # ponytail P2: BRANCH/FORK 已删除 (生成分支快照无下游消费方, 死功能)
    CMDS = "cmds"        # 弹出分组轮播命令面板
    # 记忆/系统机制命令（面板 Step 4: 补全记忆类入口）
    MEMORY = "memory"        # 查看/导出会话记忆
    LEDGER = "ledger"        # 对话流水检索 (append-only 账本)
    CONTINUE = "continue"    # 跨会话续接提示
    # 机制命令 (对齐 OpenCode ctrl+s 切会话 / /init 项目记忆): 系统已有机制的 CLI 暴露
    SESSIONS = "sessions"    # 历史会话列表 + 向量检索
    RECALL = "recall"        # 老会话语义检索 (翻之前做过什么)
    PROFILE = "profile"      # 用户画像 (facts/preferences)
    LIMITS = "limits"        # ReAct 轮次/步数上限 + 上下文用量
    SKILL = "skill"         # Skill 机制 (可插拔, SKILL.md 发现)
    MODE = "mode"           # 模式切换 (chat/think/debug) 可见入口
    SWITCH = "switch"       # 对话线切换 (跨 C 线对话, 对齐 OpenCode/Claude Code)
    CONFIRM = "confirm"     # 确认档位 (T0/T1/T2, 2026-11-10 Shift+Tab 同档)
    QA_GATE = "qa_gate"     # 质检门运行时开关 (2026-12-08 /qa: on/off/old/new/skip/status)
    COPY_ALL = "copy_all"   # 复制全部 TUI 日志到剪贴板 (仅全屏模式)
    BTW = "btw"            # 会话中插话侧栏 (对标 Claude Code/OpenCode /btw)
    # 外层循环 (Outer Loop): /goal 启动/查看/停止, /goal add 追加任务或条件
    # (命令名 /goal 对齐 Claude Code /goal 语义: 条件达成型, 非定时轮询型;
    #  2026-11-22 新增 /loop：事件/触发型循环（可续接+可触发，watch=True），
    #  两者共用 CommandType.LOOP 和 handle_loop，由 _is_loop_cmd 区分。)
    LOOP = "loop"
    # 定时调度 (XIAOLEI_SCHEDULER=1 开启后台派发，仅落盘时亦可增删改)
    SCHEDULE = "schedule"
    # 外部 Webhook 触发（FastAPI /webhook 端点，外部 HTTP 打进来派发 task）
    WEBHOOK = "webhook"
    # turn 级影子 git 快照/回滚（对标 OMB checkpoints.ts）
    CHECKPOINT = "checkpoint"
    # 断点续跑（回滚到检查点后继续执行，对标 checkpoint-rollback-resume P1）
    RESUME = "resume"
    ADD = "add"
    UNKNOWN = "unknown"


class ParsedCommand:
    """解析后的命令对象"""

    def __init__(self):
        self.command_type: CommandType = CommandType.UNKNOWN
        self.action: str = ""
        self.params: Dict[str, Any] = {}
        self.remaining: str = ""
        self.is_command: bool = False

    def __repr__(self):
        return f"<ParsedCommand type={self.command_type.value} action={self.action} params={self.params}>"


class CommandParser:
    """命令解析器 - 支持Claude Code风格的/xx+命令前缀"""

    # 命令映射表
    COMMAND_MAP = {
        "/help": CommandType.HELP,
        "/run": CommandType.RUN,
        "/analyze": CommandType.ANALYZE,
        "/scrape": CommandType.SCRAPE,
        "/automate": CommandType.AUTOMATE,
        "/chat": CommandType.CHAT,
        "/status": CommandType.STATUS,
        "/quit": CommandType.QUIT,
        "/exit": CommandType.EXIT,
        "/clear": CommandType.CLEAR,
        "/history": CommandType.HISTORY,
        "/debug": CommandType.DEBUG,
        "/think": CommandType.THINK,
        "/plan": CommandType.PLAN,
        "/mcp": CommandType.MCP,
        "/game": CommandType.GAME,
        "/fun": CommandType.FUN,
        "/art": CommandType.ART,
        "/agent": CommandType.AGENT,
        "/review": CommandType.REVIEW,
        "/test": CommandType.TEST,
        "/config": CommandType.CONFIG,
        "/plugin": CommandType.PLUGIN,
        "/model": CommandType.MODEL,
        "/smart": CommandType.SMART,
        "/orchestrate": CommandType.ORCHESTRATE,
        "/orchestra": CommandType.ORCHESTRATE,   # /orchestra 是 /orchestrate 的别名
        # ponytail P2: /agents 从 COMMAND_MAP 移除 (原为 ORCHESTRATE 别名, 无独立 handler,
        # Tab 补全候选与执行语义错位); /agents 输入经下方 fallback 回落到 /agent
        "/task": CommandType.TASK_AGENT,
        "/explore": CommandType.EXPLORE_AGENT,
        # ponytail P2: 删除 "/analyze" → ANALYZE_AGENT 二次映射 (dict 后者覆盖 :101,
        # /analyze 实际走子代理而非数据分析; 子代理版用 /agent analyze 走 AGENT 命令)
        "/build": CommandType.BUILD_AGENT,
        "/tools": CommandType.TOOLS,
        "/show": CommandType.SHOW,
        "/reset": CommandType.RESET,
        "/workflows": CommandType.WORKFLOWS,
        # 会话/上下文管理（对标 hermes CLI）
        "/save": CommandType.SAVE,
        "/compress": CommandType.COMPRESS,
        "/undo": CommandType.UNDO,
        "/title": CommandType.TITLE,
        # ponytail P2: /branch /fork 已删除 (生成分支快照无下游消费方, 死功能)
        "/cmds": CommandType.CMDS,
        # 记忆/系统机制命令（面板 Step 4: 补全记忆类入口）
        "/memory": CommandType.MEMORY,
        "/ledger": CommandType.LEDGER,
        "/continue": CommandType.CONTINUE,
        # 机制命令 (对齐 OpenCode ctrl+s 切会话 / /init 项目记忆): 系统已有机制的 CLI 暴露
        "/sessions": CommandType.SESSIONS,
        "/recall": CommandType.RECALL,
        "/profile": CommandType.PROFILE,
        "/limits": CommandType.LIMITS,
        # Skill 机制 + 模式切换可见入口 (可插拔热加载面)
        "/skill": CommandType.SKILL,
        "/mode": CommandType.MODE,
        # 对话线切换 (跨 C 线对话, 对齐 OpenCode ctrl+s / Claude Code switch conversation)
        "/switch": CommandType.SWITCH,
        # 确认档位 (2026-11-10: 查看/手切 T0/T1/T2, Shift+Tab 同档)
        "/confirm": CommandType.CONFIRM,
        # 质检门运行时开关 (2026-12-08: 不想每次 export 环境变量)
        "/qa": CommandType.QA_GATE,
        # 全屏 TUI: 复制全部日志到剪贴板
        "/copy-all": CommandType.COPY_ALL,
        # 会话中插话 (对标 Claude Code/OpenCode /btw): 执行期弹侧栏小窗问答, 不打断主任务
        "/btw": CommandType.BTW,
        # 外层循环 (Outer Loop): 验证条件为终止判据的多轮 ReAct 包裹; 用户面命令名 /goal
        # (顶层 /add 已退役: 追加走 /goal add, 由 handle_loop 路由进 handle_add)
        "/goal": CommandType.LOOP,
        "/loop": CommandType.LOOP,   # 事件/触发型循环（watch=True），同 handle_loop 路由
        "/schedule": CommandType.SCHEDULE,   # 定时调度 (XIAOLEI_SCHEDULER=1 开启后台派发)
        "/webhook": CommandType.WEBHOOK,   # 外部 Webhook 触发 (FastAPI /webhook 端点)
        "/checkpoint": CommandType.CHECKPOINT,   # turn 级影子 git 快照/回滚
        "/resume": CommandType.RESUME,           # 断点续跑：回滚到检查点并继续执行
    }

    # 命令帮助信息
    COMMAND_HELP = {
        "/help": "显示帮助信息",
        "/run": '执行智能工作流，如: /run "帮我爬取微博热搜"',
        "/analyze": "数据分析，如: /analyze wordcloud --file data.csv",
        "/scrape": "数据爬取，如: /scrape 微博 --action 热搜top10",
        "/automate": "GUI自动化，如: /automate open_app --app Safari",
        "/chat": "进入聊天模式，如: /chat 或 /chat deep",
        "/status": "查看系统状态",
        "/quit": "退出CLI",
        "/exit": "退出CLI",
        "/clear": "清屏",
        "/history": "查看历史记录",
        "/debug": "切换调试模式",
        "/think": "切换思考模式显示",
        "/plan": "切换规划模式（本轮只写计划不执行, 可只读探查+Skill/只读MCP）",
        "/mcp": "MCP工具调用，如: /mcp list, /mcp connect, /mcp register, /mcp call <tool>",
        "/game": "小游戏，如: /game guess, /game rps, /game dice",
        "/fun": "趣味工具，如: /fun joke, /fun fact, /fun fortune",
        "/art": "ASCII艺术，如: /art cat, /art dog, /art rocket",
        "/agent": "Agent管理，如: /agent list, /agent call Expert 分析问题",
        "/review": "代码审查，如: /review code main.py, /review security cmd",
        "/config": "配置管理，如: /config show, /config set key value",
        "/plugin": "插件工具（可插拔热加载），如: /plugin list, /plugin reload (热重载), /plugin create name, 或 /plugin (弹管理框)",
        "/smart": '智能多Agent协作，如: /smart "任务"。内部自动按复杂度选择单Agent/并行/流水线执行（编排引擎自动路由）',
        "/orchestrate": '多Agent JS 编排 (10 Pattern 可显式指定)。'
                         '用法: /orchestrate <任务> (自动匹配) 或 /orchestrate <1-10> <任务> (强制指定 Pattern)。'
                         'Pattern: 1并行汇总 2串行流水线 3复杂DAG 4动态批量 5CodeGraph分析 6迭代循环 7产出验证 8Tournament 9容错并行 10游戏开发。'
                         '如: /orchestrate 5 分析当前项目架构, /orchestrate help',
        "/orchestra": '/orchestrate 的别名，多Agent JS 编排（同 /orchestrate）。',
        "/task": '用子代理执行任务，如: /task "分析项目结构"',
        "/explore": '用 explore 子代理探索，如: /explore "分析src目录"',
        "/build": '用 build 子代理构建开发，如: /build "创建HTML游戏"',
        "/agents": '多Agent协作（/orchestrate 别名），如: /agents "写一个百度热搜报告在桌面"',
        "/reset": "重置会话，如: /reset (清空历史) 或 /reset all (清空历史和记忆)",
        "/tools": "查看所有可用工具及其状态（按类型分组）",
        "/show": "展开之前折叠的详细输出，如: /show <id>",
        "/workflows": "多Agent编排入口提示，如: /workflows（提示使用 /orchestrate 或 /smart）",
        # 会话/上下文管理
        "/save": "导出当前会话到 ~/Desktop，如: /save 或 /save <自定义目录>",
        "/compress": "手动压缩上下文，如: /compress (阈值触发) 或 /compress --force (强制全量L0-L4)",
        "/undo": "回退 N 轮会话历史，如: /undo (回退1轮) 或 /undo 3",
        "/title": "为当前会话设置标题，如: /title 小雷版agent 代码审查",
        # ponytail P2: /branch /fork 已删除
        "/cmds": "弹出可过滤命令菜单（打字过滤+↑↓选择），回车把命令回填到输入框再打参数",
        # 记忆/系统机制命令
        "/memory": "查看/导出会话记忆，如: /memory (摘要) /memory export (导出到桌面)",
        "/ledger": "检索对话流水账本，如: /ledger write (看之前写过什么) /ledger <关键词>",
        "/continue": "跨会话续接提示 — 显示上次未完成任务的接续上下文",
        # 机制命令 (系统已有机制的 CLI 暴露, 对齐 OpenCode ctrl+s 切会话 / /init 项目记忆)
        "/sessions": "历史会话列表，如: /sessions (最近10) /sessions <关键词> (语义检索)",
        "/recall": "老会话语义检索（翻之前做过什么），如: /recall 百度热搜",
        "/profile": "查看用户画像 (facts/preferences)，如: /profile /profile edit <标签> <内容>",
        "/limits": "ReAct 轮次/步数上限 + 当前上下文 token 用量",
        # Skill 机制 + 模式切换 (可插拔热加载面)
        "/skill": "Skill 机制（可插拔, SKILL.md 发现+注册），如: /skill list /skill <名> /skill reload (热重载)",
        "/mode": "模式切换可见入口，如: /mode chat /mode think /mode debug /mode default",
        # 对话线切换 (跨 C 线对话)
        "/switch": "对话线切换，如: /switch (交互式) /switch <id> /switch --new [名称] /switch --list /switch --delete <id>",
        # 确认档位 (2026-11-10: 查看/手切 T0/T1/T2, 仅会话内有效, 危险地板仍弹)
        "/confirm": "确认档位，如: /confirm (查看) /confirm 0 /confirm 1 /confirm 2 (或 strict/lite/auto)",
        # 质检门运行时开关 (2026-12-08)
        "/qa": "质检门运行时开关，如: /qa (状态) /qa off|on (关/开) /qa old|new (切实现) /qa skip (本轮跳过)",
        # 全屏 TUI: 复制全部日志到剪贴板
        "/copy-all": "复制全部日志到剪贴板（仅全屏 TUI 模式下有效），如: /copy-all",
        # 会话中插话侧栏 (对标 Claude Code/OpenCode /btw)
        "/btw": "会话中插话: 弹小窗快速问答, 不打断当前任务, 如: /btw 刚才改了什么 或 /btw (弹面板输入)",
        # 外层循环 (Outer Loop): 验证条件为终止判据的多轮 ReAct 包裹; 命令名 /goal
        "/goal": '目标循环（一次性自检）：/goal 「任务」「条件」启动；/goal status 查进度；/goal stop 强制终止；/goal add 「任务」/「条件」追加',
        "/loop": '触发循环（可续接+可触发）：/loop 「任务」「条件」启动；/loop status 查进度；/loop stop 终止。往 ~/.xiaolei/loop/trigger/<用户>/ 放 .txt 触发一轮',
        "/schedule": '定时调度：/schedule add <cron|interval|date> <表达式> <任务>（XIAOLEI_SCHEDULER=1 开启后台派发）；/schedule list /schedule remove <id> /schedule enable <id> on|off',
        "/webhook": '外部 Webhook 触发：/webhook add <任务>（新建，外部 HTTP POST /webhook/<id> 派发该任务）；/webhook list /webhook remove <id> /webhook enable <id> on|off',
        "/checkpoint": '影子 git 快照/回滚（不碰用户 .git）：/checkpoint save [标签] /checkpoint list /checkpoint diff <id> /checkpoint restore <id>（二次 --yes 确认）/checkpoint status。自动快照 XIAOLEI_CHECKPOINTS=1 开',
        "/resume": '断点续跑：回滚到检查点并继续执行。/resume 列出可用检查点；/resume <cp_id> 回滚到该检查点并续跑任务。',
    }

    def __init__(self):
        self.debug_mode: bool = False
        self.think_mode: bool = True
        self.plan_mode: bool = False   # /plan 开关: 本轮只写计划不执行 (ctx.plan_only_mode)
        self.command_history: List[str] = []

    # C0/C1 控制字符（保留 \n \t \r）— prompt_toolkit 面板/ESC 偶尔漏进
    # 命令行（真机: /agent list\x1b → 子命令全部落帮助页）。2026-10-28 加的
    # 单点兜底：不依赖输入层"恰好干净"，任何通道漏进来的控制字符都在这剥掉。
    # 剥 C0/C1 控制字符 + 完整 CSI/SS3 序列 + ESC 漏走后的残留 ASCII。
    # 2026-10-28 真机: prompt_toolkit 漏进命令行的 \x1b[D (方向键) 若只剥 \x1b,
    # 残留 [D 仍会污染 action。完整剥法:
    #   ① C0 + 其后紧跟的 ASCII 字母/括号/分号/数字 (反复剥, 直到没 C0)
    #   ② 其它 C0/C1 控制字符 (兜底)
    _CTRL_RE = re.compile(
        r"[\x00-\x1f][A-Za-z();,\[\]0-9#]*"
        r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"
    )

    def parse(self, input_text: str) -> ParsedCommand:
        """解析用户输入，提取命令和参数"""
        result = ParsedCommand()
        input_text = self._CTRL_RE.sub("", input_text).strip()

        if not input_text:
            return result

        # ponytail P2: /agents 原为 /orchestrate 别名但无 handler, 已移出 COMMAND_MAP;
        # 精确前缀 "/agents"(后接空格/结尾) 回落到 /agent (Agent管理), 其余原样
        if input_text == "/agents" or input_text.startswith("/agents "):
            rest = input_text[len("/agents"):].strip()
            return self.parse("/agent" + (" " + rest if rest else ""))

        # ponytail P2: 命令名补全 — 用户打 /ag <任务>, 匹配唯一前缀为 /agent 时自动补全
        # ("/agent analyze 代码库审查" 本意是 /agent 命令 + action "analyze ...")
        if input_text.startswith("/"):
            body = input_text[1:]
            # 找第一个空格切出可能的命令名
            tok_end = body.find(" ")
            token = body if tok_end < 0 else body[:tok_end]
            known_tokens = {k[1:] for k in self.COMMAND_MAP}
            if token and token not in known_tokens:
                # ponytail: token 不在已知命令 → 查唯一前缀
                candidates = [k for k in self.COMMAND_MAP if k.startswith("/" + token)]
                if len(candidates) == 1:
                    cmd = candidates[0]
                    rest = body[tok_end:].strip() if tok_end >= 0 else ""
                    return self.parse(cmd + (" " + rest if rest else ""))

        # 检查是否以命令前缀开头
        for prefix, cmd_type in self.COMMAND_MAP.items():
            # 支持两种格式: /chat 和 / chat（斜杠后有空格）
            matched = False
            remaining = ""

            if input_text.startswith(prefix):
                # ponytail: 精确匹配 — 前缀后必须是空格/结尾, 否则 "/agent" 会吃掉 "/agents"
                nxt = input_text[len(prefix):]
                if not nxt or nxt[0] == " ":
                    result.is_command = True
                    result.command_type = cmd_type
                    # /loop 与 /goal 共用 LOOP 类型；打标记让 handle_loop 区分
                    # 事件/触发型（watch=True）与一次性自检（watch=False）。
                    if prefix == "/loop":
                        try:
                            setattr(result, "_is_loop_cmd", True)
                        except Exception:
                            pass
                    remaining = nxt.strip()
                    matched = True
            elif len(prefix) > 1 and input_text.startswith(
                prefix[0] + " " + prefix[1:]
            ):
                # 支持 / chat 格式（斜杠后有空格）
                alt_prefix = prefix[0] + " " + prefix[1:]
                if input_text.startswith(alt_prefix):
                    result.is_command = True
                    result.command_type = cmd_type
                    remaining = input_text[len(alt_prefix) :].strip()
                    matched = True

            if matched:
                # 解析动作和参数
                # ponytail: 自然语言型命令(/run /task /explore /analyze /build /orchestrate
                # /agents /smart) 的 action 是"用户任务描述"——按空格分割会截断成"第一个词"
                # (真实测试: "/run 在桌面写 hello.txt" → action="在桌面", remaining="test-opt..."
                # → agent 只见"在桌面"跑偏)。此类命令全文作为 action, 仅提取 -- 参数。
                _nl_commands = {
                    CommandType.RUN, CommandType.ORCHESTRATE, CommandType.SMART,
                    CommandType.TASK_AGENT, CommandType.EXPLORE_AGENT,
                    CommandType.ANALYZE_AGENT, CommandType.BUILD_AGENT,
                    # ponytail P2: 数据分析/Agent管理 也按自然语言解析 — 参数含
                    # 空格/文件名/任务描述时不能截断成第一个词, 仅提取 --key value 参数
                    CommandType.ANALYZE, CommandType.AGENT,
                    # 会话/上下文管理: 参数可能含空格(标题/轮数/--force), 全文作 action
                    CommandType.SAVE, CommandType.COMPRESS, CommandType.UNDO,
                    CommandType.TITLE,
                    # 外层循环: 任务/条件描述含空格/标点, 全文作 action
                    CommandType.LOOP, CommandType.ADD,
                    # 定时调度: 任务描述含空格, 全文作 action
                    CommandType.SCHEDULE,
                    # 外部 Webhook: 任务描述含空格, 全文作 action
                    CommandType.WEBHOOK,
                    # 影子 git: 快照标签/路径含空格, 全文作 action
                    CommandType.CHECKPOINT,
                    # 会话中插话: 问题含空格/标点, 全文作 action (而非 remaining)
                    CommandType.BTW,
                }
                if cmd_type in _nl_commands:
                    action, params, remaining_text = self._parse_text_command(remaining)
                else:
                    action, params, remaining_text = self._parse_action_params(remaining)
                result.action = action
                result.params = params
                result.remaining = remaining_text

                # 记录历史
                if len(self.command_history) > 50:
                    self.command_history.pop(0)
                self.command_history.append(input_text)

                if self.debug_mode:
                    print(f"[DEBUG] 解析结果: {result}")

                return result

        # 不是命令，返回原始文本
        # ponytail P2: /agents 原为 /orchestrate 别名但无 handler, 补全与执行错位;
        # 用户输入 /agents 时回落到 /agent (Agent管理), 其余原样返回
        result.remaining = input_text
        return result

    def _parse_text_command(self, text: str) -> Tuple[str, Dict[str, Any], str]:
        """解析自然语言命令：全文作为 action，仅提取 --key value 参数"""
        params = {}
        # 提取 --key value 形式的参数（与 _parse_action_params 相同的参数模式）
        param_pattern = r'--(\w+)\s+(?!-)(\"[^\"]*\"|\'[^\']*\'|\S+)'
        matches = re.findall(param_pattern, text)
        for key, value in matches:
            params[key] = value.strip('"').strip("'")
            text = text.replace(f"--{key} {value}", "", 1) if " " in value else text.replace(f"--{key} {value}", "", 1)
        # 剩余全文作为 action (再剥一次控制字符, 防止入口剥完但参数提取后
        # 残留 \x1b 被 join 拼回)
        remaining = self._CTRL_RE.sub("", text).strip()
        # 参数提取后再次清理多余空格
        if params:
            remaining = " ".join(remaining.split())
        return remaining, params, ""

    def _parse_action_params(self, text: str) -> Tuple[str, Dict[str, Any], str]:
        """解析动作和参数"""
        action = ""
        params = {}
        remaining = text

        if not text:
            return action, params, remaining

        # 使用正则提取引号内的内容
        quoted_pattern = r'"([^"]*)"'
        single_quoted_pattern = r"'([^']*)'"

        # 先找到第一个空格或引号的位置
        first_space = text.find(" ")
        first_quote = text.find('"')
        first_single_quote = text.find("'")

        # 确定动作结束位置
        action_end = len(text)
        if first_space > 0:
            action_end = min(action_end, first_space)
        if first_quote > 0:
            action_end = min(action_end, first_quote)
        if first_single_quote > 0:
            action_end = min(action_end, first_single_quote)

        action = text[:action_end].strip()

        # 解析剩余部分的参数
        remaining = text[action_end:].strip()

        # 提取 --key value 形式的参数
        param_pattern = r'--(\w+)\s+(?!-)(\"[^\"]*\"|\'[^\']*\'|\S+)'
        matches = re.findall(param_pattern, remaining)

        for key, value in matches:
            # 移除引号
            if (value.startswith('"') and value.endswith('"')) or (
                value.startswith("'") and value.endswith("'")
            ):
                value = value[1:-1]
            params[key] = value

        return action, params, remaining

    def get_help_text(self) -> str:
        """获取帮助文本"""
        help_lines = ["\n可用命令:", "─" * 40]

        for cmd, help_text in self.COMMAND_HELP.items():
            help_lines.append(f"  {cmd:<12} {help_text}")

        help_lines.append("─" * 40)
        help_lines.append("\n如果不以 / 开头，将作为智能任务请求处理")

        return "\n".join(help_lines)

    def toggle_debug(self) -> bool:
        """切换调试模式"""
        self.debug_mode = not self.debug_mode
        return self.debug_mode

    def toggle_think(self) -> bool:
        """切换思考模式"""
        self.think_mode = not self.think_mode
        return self.think_mode

    def toggle_plan(self) -> bool:
        """切换规划模式 (只写计划不执行; 允许只读探查/Skill/只读MCP)"""
        self.plan_mode = not self.plan_mode
        return self.plan_mode

    @property
    def plan_mode_active(self) -> bool:
        """规划模式是否启用 (下一轮任务走 plan_only_mode)

        2026-11-22: 合并两个信号源 —
          ① /plan 命令的 plan_mode 标记位 (toggle 直接翻, 供底栏「规划模式」常显);
          ② confirm_tier T0 档位 (Shift+Tab 切到规划模式): 下一任务轮自动走 plan_only,
             与 /plan 同等效果 (只写计划到 ~/.xiaolei/plans/, 不执行不写 Desktop)。
        任一为 True 即启用。任务入口 (chat_handler) 读这个属性判断本轮是否 plan_only;
        任务轮结束后 confirm_tier.sync_parser_state 把 plan_mode 翻成「上一轮是否走
        plan_only」的标记位, 供 /plan 命令 toggle 和底栏 _mode() 显示。
        """
        if self.plan_mode:
            return True
        try:
            from core.services import confirm_tier
            return bool(confirm_tier.plan_only_active())
        except Exception:
            return False

    def get_history(self, limit: int = 10) -> List[str]:
        """获取历史记录"""
        return self.command_history[-limit:]

    def clear_history(self) -> None:
        """清空历史记录"""
        self.command_history = []


# 全局解析器实例
_global_parser = CommandParser()


def _sync_plan_flag_to_tier() -> None:
    """档位变更回调 (2026-12-02): 把 parser.plan_mode 标记位对齐到 confirm_tier 档位。

    T0 → True（规划模式），T1/T2 → False。根治「Shift+Tab 切到调试/自动后
    plan_mode 残留 True → 底栏仍显示规划模式 + 下一轮任务仍误走规划链路」。
    """
    try:
        from core.services import confirm_tier
        confirm_tier.sync_parser_state(_global_parser)
    except Exception:
        pass


def _register_tier_sync() -> None:
    try:
        from core.services import confirm_tier
        confirm_tier.register_sync_callback(_sync_plan_flag_to_tier)
    except Exception:
        pass


_register_tier_sync()


def get_command_parser() -> CommandParser:
    """获取全局命令解析器实例"""
    return _global_parser


def parse_command(input_text: str) -> ParsedCommand:
    """便捷函数：解析命令"""
    return _global_parser.parse(input_text)
