# 小雷版 AI Agent

> 本地优先的多 Agent 编程/工作流 Agent：ReAct 主循环 + 13 层中间件 + 深度「防假完成」证据门
> + 多 Agent 协作（子代理 / DAG 编排 / 群聊 swarm）+ 可插拔 LLM 与 MCP 工具。
> 三端一体：**终端全屏 TUI · 桌面 Electron 壳 · 网页壳**，同一套 `~/.xiaolei` 数据。
>
> 本文 2026-12-16 更新：特性与架构描述对齐 `Hermes执行记录/`（10-01 ~ 12-16）里的实证改动；
> 代码文件/行号引用为参考，具体行号随 commit 漂移，以仓库为准。冲突时**以代码 + 最新执行记录为准**。
>
> **亮点速览**：防假完成证据门（改完≠完成，验证器改动后通过才算） · 13 层中间件 · 全屏 TUI
> 活块看子代理 · 子代理/DAG 编排/BOT 群 swarm 多 agent · 可插拔 LLM+MCP · 三端一体（终端/桌面/网页）
> · **Checkpoint 无正则自动续跑**（说「继续」即回滚到检查点接着干，不从头重做）。
> 下面是「它到底强在哪」的完整展开。
>
> **能力实证（2026-11 真实测试）**：7 道多步骤真实项目题 **6/7 全绿（86%）**（pytest 全通过）；
> CLI 参数边界（float/int/+号/空格）历史顽疾**首次完全克服**；子代理循环检测 bug
> （`middleware_kill_plan` 硬杀）**已彻底修复**；Terminal-Bench hard 级
> （`llm-inference-batching-scheduler` 6/6 官方测试全过）**首次通过 CLI.py 真跑**。

---

## 一、这是什么

一句话：**跑在本地的多 Agent 编程/工作流 Agent，能真干活、能组队、不嘴硬、能接管、三端一体。**
下面是它「强在哪」的六条（展开细节见 §三 特色与亮点）：

- **会动手**：读/写/改文件、跑 shell、联网搜索/抓取、生成**能直接跑起来的** HTML/JS 游戏与网页应用、
  爬取、GUI 自动化（macOS）——产物过「可运行入口一致性守卫」才算交活。
- **能组队**：一条 `task()` 派子代理（带认知交接块，主代理拿到残片也能接）；`/orchestrate` 让 LLM
  写 JS DAG 并行编排；BOT 群（多 bot 建群 / @路由 / swarm 命题-并行-验证-综合）是应用层多 agent 形态。
- **不嘴硬（核心卖点）**：完成判定**不**看 LLM 自报，看「验证器证据门」——改完不算完成，
  验证器在改动**之后**通过、且 `N/M` 全数才算；`9/10`、假退出码 0 都照拦。
- **可接管**：任务中途 Ctrl-C / 崩了 / 限流，`-c` 从会话快照接着干，**不从头重做**（硬约束）。
- **三端一体**：终端全屏 TUI（常驻 + 活块看子代理 + 弹窗）/ 桌面 Electron 壳（可拉起 Python 服务）/
  网页壳（vite，8 视图），同一套 `~/.xiaolei` 数据。
- **可插拔**：LLM 提供商、MCP 服务器、工具、skill、CLI 命令、记忆后端 **6 个槽位**全可插拔
  （`core/plugin_registry.py` 单一系统，21 内置 + 4 外部 MCP，热加载免重启）。

### 一句话定位

> 对标 Claude Code / OpenCode 体验（弹窗、命令面板、TUI、桌面壳），但引擎是 Python ReAct +
> 证据门 + 可回滚门控的确定性调度器，事故驱动修复的痕迹全留在 `Hermes执行记录/`。

---

## 二、30 秒启动

```bash
git clone … && cd 小雷版agent
pip install -r requirements.txt
cp .env.example .env       # 填入任意一家 LLM API Key（可多配，路由自动故障转移）

# 启动 Web API
python main.py             # → http://localhost:8001

# 启动交互式 CLI（全屏 TUI；XIAOLEI_TUI=0 回退老的内联输入）
python cli.py
xiaolei                    # 等价: 已封装的 bin 命令 (pip install -e . 后可用)

# 一次性直传
python cli.py "分析这个项目结构"
xiaolei /run "爬取微博热搜并生成报告"
xiaolei /smart "从五个维度并行分析项目"
xiaolei /orchestrate "开发一个网页版国际象棋"   # LLM 写 JS DAG，多 agent 并行
xiaolei -c list                  # 列出可续接的未完成任务
xiaolei -c                       # 接着上次中断的任务继续干

# ── 桌面端（Electron 壳，根目录 启动.sh）──────────────────────
./启动.sh                   # 起 Electron 桌面壳
                              #   自动复用 8001 健康的 Python 服务；没起则 spawn
                              #   .venv/bin/python main.py，同源网关 + 系统托盘

# ── 网页端（vite 壳，ui/omb）──────────────────────────────────
cd ui/omb && npx vite      # dev → http://127.0.0.1:5199/index-xlb.html
XLB_API_TARGET=http://127.0.0.1:8001 npx vite   # 后端不在 8000 时直连 8001

# bin 命令安装 (一次性)
pip install -e .           # 生成 xiaolei / xiaolei-agent 到 venv/bin
```

---

## 三、特色与亮点（为什么不一样）

> 这一节是 2026-10 ~ 11 期间从真实事故/用户现场修出来的能力，全部有回归守卫，
> 执行细节见 `Hermes执行记录/`（路径在文末「溯源」节）。

### 1. 防假完成纵深体系（最值得看的一块）

LLM agent 最危险的毛病是「说完成了但其实没完成 / 没验证」。小雷版用**多层证据门**互锁，
每一层都是被真实事故喂出来的（注释里带事故日期）：

| 门 | 拦什么 | 位置 |
|---|---|---|
| **验证器证据门** | 「验证通过」的声称必须在**改动之后**有通过记录，否则驳回 `update_goal(complete)`；`9/10` 不算 10/10；`bash verify.sh; echo done` 的假退出码 0 也照拦 | `core/multi_agent_v2/agents/verify_claim.py`（单源） |
| **可运行 HTML 入口一致性守卫**（类 6） | 「写出来但跑不起来」的网页交付物：HTML 探测的全局名与被引用 JS 暴露的全局名交集为空 / `getElementById` 拿不到节点 → 完成门判死 | `verify_claim.html_runnability_issue` |
| **数据接地门** | 实抓到具体数据条目但交付物零引用 → 拒收（`exit_reason=data_reference_missing`，快照可 `-c` 续接） | `react_core._data_reference_gate` |
| **交付物回读** | `write_file` 成功自动 observe 回读 + 骨架分段引导，不信任「写了就算数」 | `react_core` 工具后处理 |
| **完成类 3 条 system 路径** | `deliverable_complete` / `plan_completed` / `idle_round_limit`——完成判定不依赖 LLM 自报 | `react_core` 收尾 |

**验证器证据门的三层豁免（都是误判修复，安全红线不放宽）**：
1. 权限/ShellGuard 阻断的命令（命令**根本没执行**）→ 归 `None` 不算 failed（12-15 b96676a9 根因 C）；
2. 段级剥离后只读段的副产品退出码（如 `ps…|grep` 无匹配的返回码 1）→ 归 `None` 不算 failed
   （12-15 Docker 验证门死循环修复，详见对应执行记录）；
3. 真跑挂的验证器（退出码 1 / Traceback）**照旧判 fail**——这条是红线，不放宽。

### 2. 循环检测哲学：盯世界变没变，不盯次数

- 同一**调用**（工具名 + 参数）重复且**结果一模一样**才判死循环；30 条各不相同的合法命令不误杀；
- 分段读大文件 = 进展（同文件不同段），不是重复；分段指纹表每文件最近 200 段有界；
- 工具超时只算**机器时间**，等人点权限弹窗的时间不计入工具预算（会话分桶记账，机器预算单调扣减）；
- Doom Loop 收口有 Layer1/2/3 分级 + 失控兜底（`25×3`），口径与负向对照表全在 §六。

### 3. 高级弹窗体验（2026-11 补齐）

改前：遇到决策点 LLM 闷头硬试或自决执行，用户只见到「允许/不允许」。
改后（`DecisionPointMiddleware` + 澄清链路 + 工具预检，全走 `select_option` radiolist）：

1. **工具连续失败 ≥2** → 注入「1. 换个方法 / 2. 降级 / 3. 跳过」编号方案指令 → LLM 产出编号行 →
   `ClarificationMiddleware` 解析 → 弹**方案选择**弹窗，用户挑一个重跑；
2. **同参数重复调用 / 回复含犹豫词**（"或者/也可以/不确定"）→ 同款注入（防刷屏：每工具每 run 一次）；
3. **决策性方案词**（"我打算采用方案A/方案B"）→ `on_plan_check` 更早介入，LLM 停下给 ≥2 条可执行路径让用户挑；
4. **权限三态弹窗**：允许 / 本次会话允许 / 拒绝，header 说明「选 session 后同类操作本会话不再问」；
5. **工具全挂预检**：`run_react` 入口查注册表，真全空时 `FallbackHandler` 弹「给我几个出路」
   （代码解决 / AI 直答 / 你提供信息 / 稍后再试），选了直接早退；非 TTY / 取消不拦。

红线：**core 层零 UI**——中间件只写 `ctx.warnings`/`ctx.forced_instructions` 纯文本，
弹窗一律走 CLI 注入的回调（`cli/popups.py` / `enhanced_cli._fallback_ask_cb`），可回滚
（`XIAOLEI_TOOL_PREFLIGHT=0`、`XIAOLEI_HANDOFF_MODE=off` 等 env 开关）。

**2026-12-08 弹窗体验复盘（两个真问题 + 已修）**：
1. **续接确认弹窗标签显示系统脚手架/半截话**：任务收尾「是否继续执行 <task>?」的 label
   取自 `ctx.task_description`，把 `turn_summary.py` 注入的 `**开工前强制: 先看本会话的历史记录…**`
   便签当成任务名，再硬截 40 字 → 显示成半截话。已修 `_continuation_task_label`：剥脚手架、
   去 markdown、超长加省略号（见 `2026-12-08-续接确认弹窗标签显示系统脚手架修复.md`）。
2. **方案选择弹窗"显示乱 + 选不了"**：方案弹窗传 `multi=True` → 走老条状渲染（无分隔线、
   末尾残留开发噪音「选中值回给调用方」），且数字直选 binding 带 `not _pick_multi` → 按 1/2/3
   无效、打字只进「✎ 其他」。已按用户拍板的**方案一**止血：删噪音尾行 + 三处 hint 说人话
   （有方框/没方框两种条状形态一并覆盖，纯文案、不动键位）。深度分析与 5 档可视化方案见
   `2026-12-08-弹窗格式乱与无法选择方案深度分析.md` + `demo_popup_options_layouts.html`
   （方案 3/4/5 根治布局未实施）。
3. **CLI 启动大 logo 消失**：`print_welcome()` 的 ASCII 大 logo + 命令提示被 `84699d84`
   默认关掉（`XIAOLEI_SHOW_SPLASH` 未设置即跳过）。已恢复默认显示；要关闭用
   `XIAOLEI_SHOW_SPLASH=0`（见 `2026-12-08-CLI启动大logo消失根因.md`）。
4. **选项渲染出来但输入卡死（2026-12-16）**：`select_option()` 内 10 处同步 `input()` +
   调用方 7 处全部包 `await maybe_offload(...)`，杜绝在 TUI 事件循环线程上阻塞（详见
   `2026-12-16-TUI输入阻塞修复.md`）。

### 4. 全屏 TUI：常驻界面，执行期随时看子代理

- 常驻 alt-screen 应用（`cli/pt_app.py`）：日志区在上、**输入框钉底**、两行状态栏（模型 / Ctx /
  git 分支 / 改动数 / 运行态 / 键位提示，`cli/tui_chrome.py` 0.5s 后台快照刷新——渲染路径只读内存，
  绝不跑 subprocess / 读盘）。
- **子代理活块**：子代理起跑在主时间线长成 4 行圆角块，块内活动行（`读 x.py · 2/15 · 31s`）
  原地刷新；`ctrl+f` 开智能体面板（主代理/子代理/DAG 三区），⏎ / 鼠标点块进**聚焦窗口**看它实时执行；
  「看」（纯显示层，执行期随时可用）与「切」（`/agent enter` 排队）是两条路。
- **常驻会话左栏**（`/switch panel`，2026-11-19 Phase 1 骨架）：对标 Claude Code 侧栏「不消失」，
  头锚定最新会话在上、当前会话 accent 高亮、点行切会话走命令层排队（执行期不阻塞渲染）；
  窄终端 <100 列拒开，回落既有 picker；与 btw 侧栏可三列共存。
- spinner 不画原始 `\r` 帧（糊不掉输入框）：状态改走底栏「⏳ Thinking 4.2s · 工具5次」；
  滚轮不翻历史输入（鼠标上报 + SGR 接管 + 老终端 `\x1b[62~` 兜底）；多选弹窗 / async handler
  全部 `maybe_offload` 丢 worker 线程，UI 不冻。
- **输入框拖选复制 + backspace 删选区**（`cli/pt_app.py`，12-01）：拖选松手（MOUSE_UP）把选区写入系统剪贴板（`pbcopy`，保留选区以便随后 Delete 删掉）；`\x7f`/backspace 有选区时走 `cut_selection()`，无选区时正常退格。解决全屏 TUI 下「拖选了却复制不出来 / Delete 删不掉选中」的两个现场问题。
- 回退：`XIAOLEI_TUI=0`（关全屏）、`XIAOLEI_TUI_MOUSE=0`（关鼠标换取拖选文本）、`XIAOLEI_SPINNER=0`（关动画）。

### 5. 多 Agent：子代理 / JS DAG 编排 / 群聊 swarm 三条腿

- **子代理**（`task()` 工具 + `/task /explore /analyze /build` 4 角色）：
  - **认知交接块**：`task()` 返回结构化 `state/session_id/did_read/did_write/handoff`
    （`{known 已确认 / open 未竟 / next 建议}`），主代理拿残片也能接着干，**禁止从头重读、禁止原样重派**；
  - **切入子会话**：子会话是 sessions 表的普通节点（`parent_id`），`/agent enter` / `/switch <子代理id>`
    直接切进去看它 72 条流水，续跑反馈走主代理同一条 ReAct 链路；
  - **响应式超时**：1 分钟无响应才判 idle（不是 300s 总墙砍活着的任务），idle/硬超时都带 `partial` 半程成果；
  - 失败不丢：`state=error` 的 partial 透传，主代理可基于断点接盘。
- **JS DAG 编排**（`/orchestrate`，LLM 写 JS、Node↔Python IPC 执行）：
  - **stallMs 看门狗**（对齐 Claude Code workflow）：agent 持续产出就续命，连续 15min 无产出才判挂死，
    绝对上限 1h 硬顶；429 冷却窗口内不盲目重派；failover 默认 3 次撞墙 ×2 递增（`XIAOLEI_AGENT_*` env 全可回滚）；
  - **确定性 DAG 状态机**（`orchestration/state_machine.py`，纯内存零 LLM）：checker 失败**定点回炉当事节点**
    （rework 预算 1 + 挂单可查），预算用尽才 FAILED + 下游级联 SKIPPED，不再整条重派；门控默认关
    （`XIAOLEI_DAG_STATE_MACHINE`），关时老路径一行不变；
  - **独立 DAG 监控网页**（`ui/omb/dag-monitor.html`，2026-11-19）：自包含 HTML + 原生 JS WebSocket，
    SVG 拓扑自动布局 + 节点状态着色（进行中/完成/失败/等待/重做）+ 历史运行选择器；
    状态机快照默认落盘（`workflow_runs/*/dag_sm.json`），`/orchestrate` 结束后终端直接打印
    `http://127.0.0.1:8001/dag-monitor.html?runId=<id>`；Electron 监控窗口同走此页；
  - **节点不死 standby**（`XIAOLEI_AGENT_STANDBY`）：成功节点 agent 不 reset、带 TTL 进 standby 架，
    消息可唤醒同一实例续跑（`followup_task` → `claim_standby`）。
- **BOT 群**（`core/group/`，对标 Hermes 群能力）：
  - 建群 / @ 定向（纯函数 mention 边界解析：URL 里 `@ada` 不算、`@all` 扇出哨兵）/
    LLM 自动路由 decider（1.5s 超时 + 0.6 置信门槛，失败静默回退 lead）；
  - **swarm 阶段化编排**（`core/group/swarm.py`）：命题 → 并行 worker → verifier gate（证据足够才 pass，
    缺啥写缺啥）→ synthesizer；黑板 JSONL 落盘 + `idempotency_key` 崩溃恢复，跑过的节点不重做；
  - 群域与编排域**不混**（设计红线），群消息/黑板各有独立存储与守卫。

### 6. 任务接续：会话即状态

- Ctrl-C / 进程崩了 / 验证门拒收，任务都会留下三样：JSONL 账本（**单一真相源**，全量不截断）、
  进度笔记（`~/.xiaolei/runs/<sid>/`）、执行流程快照（`execution_flow` 条目）；`-c list` 列得出来，`-c` 接着干；
- **`/switch` 历史压缩升级为 OpenCode 式 checkpoint 分节**（`cli/handlers/session_handler.py`，12-01）：被丢弃的人话历史不再进模型，改回灌「目标 / 工作进度 / 下一步 / 重要上下文」四节；可选 LLM 级浓缩（`_llm_checkpoint_summary`，`temperature=0`、`max_tokens=500`、输入截 8000 字、20s 硬顶），过防劫持红线（逐字回带被丢弃历史 ≥50 字段落 → 回落确定性版）后注入；回滚门 `XIAOLEI_SWITCH_COMPRESS_LLM`（auto 默认 / off 纯确定性）。双闸门槛（总长 ≥400 字 且 条数 >3）与「旧任务全文绝不进模型」红线不变；演示页 `switch-compress-diff.html` §4–§6 已同步两级口径。
- **记忆收敛 C1–C12（2026-11-18，分支 `refactor/memory-jsonl-restore`）**：JSONL 账本是唯一真相源，
  SQLite 降为派生缓存（`messages`/`sessions` 停写，web 桥保留读面）；五个读口（CLI `/switch` /
  ReAct 调用口 / `-c` 续接 / 每轮记忆注入 / LLM 提示词）全翻 JSONL-first；
  新增 `kind="execution_flow"` 条目把完整执行流程（task_name/thinking/saved_result/tasks 等结构化字段）
  在任务完成点直接持久化，`/switch` 检测到后直接按字段渲染完整页面，无需从碎片工具条目重组；
- 续接块带硬约束：「先 read_file 核对权威状态、只补缺的、不从头重做」；
- 旧「快照前 80 字符匹配」已废弃，`goal_store` 降级为指向会话的指针；
- 网页端同 UI 会话跨轮不再「劫持」：上一轮 `【系统观察】任务已完成` 不会拖住新任务。
- **Checkpoint 统一封装（2026-12-15，分支 `feat/checkpoint-rollback-resume`）**：基于现有 5 层状态
  （任务规划 / 对话历史 / 文件系统 / 进程状态 / 环境配置），统一封装成 `CompactionCheckpoint`
  数据结构 + `CompactionManager`（`core/memory/compaction_checkpoint.py`，对标 OpenCode
  `compaction.ts` 分节 checkpoint + shadow git 回滚语义）。
  - **5 层覆盖**：① `state.active_todos` + `turn_summary.tasks`（已有）② `ledger_offset` 指针（新增）
    ③ `file_snapshots` 改动前快照（新增，支撑回滚）④ `process_refs` 预留（本轮不填）⑤ `env_snapshot`
    模型档案+系统提示 hash（新增）。
  - **三条正交恢复语义**（不混）：记录（只读，append-only）/ 回滚（只还原文件系统 ③）/ 断点重跑
    （还原 ①③⑤，对话历史 ② 靠指针定位）。回滚 ≠ 断点重跑，两者可叠加。
  - **命令面**：`/checkpoints`（列）· `/resume <cp_id>`（可寻址断点续做，比 `-c` 强：指定任意
    checkpoint + 当前段硬保护原文不压）· `/rollback <cp_id> [--dry-run]`（文件系统还原）·
    `/restore <cp_id>`（完整复现，含对话历史重放，P2）。
  - **自动回滚走方案弹窗**（非权限弹窗）：验证门判定「执行偏离」且当前段 ≥2 文件改动时，弹
    「1 回滚续做 / 2 仅提示 / 3 保留现场」，**必须用户确认**，选 1 后注入三条行为规范
    （不重做 / 重读正常 / 不提压缩）。
  - **`-c` 保留不动**（已验证可用），`/resume` 是增强路径，两者并行。
  - 落地方案 + 现状盘点：`Hermes执行记录/2026-12-15-Checkpoint统一封装分层恢复方案.md`；
    核心数据结构 + 24 例回归已 commit（`caefd58c`）。
- **无正则自动续跑（2026-12-16，`feat/checkpoint-rollback-resume` → main）**：任务失败后无条件
  best-effort 落检查点（稳定 sid 以 cwd 为锚 `ckpt_<sha256[:16]>`，跨 CLI 启动可见）；用户说
  「继续 / 接着完成 / 结合上面的分析」时，用 **LLM 语义识别意图（绝不用正则）** → 自动
  `checkpoints.restore` 恢复文件 → 拼 `<任务接续>` 续跑，无需输入 `/resume <cp_id>`。
  验证门拦截弹窗追加「回滚续做」选项：从「在脏状态抢修」变为「回已知良好检查点重来」。
  E2E 前半段（找检查点→识别意图→恢复文件→开跑）已真机验证通过；完整闭环因当时 LLM 后端不可用
  未完成。详见 `2026-12-16-自动断点续跑无正则LLM意图识别.md`（95 例回归全绿）。

### 7. 记忆与上下文工程

- **7 层压缩管线**（`core/memory/context_compactor.py`）：L0 工具结果溢出落盘 → L1 清旧 thinking →
  L2 缓存断点 → L3 LLM 9-section 摘要 → L4 重建 + 附件；**85% 滑窗触发**（白嫖丢旧工具结果优先，
  不花 LLM），413 反应式压缩 + 熔断器（连续 3 次失败跳过）；
- **上下文窗口按模型档案动态算**（`model_windows.py`，USABLE 80%、封顶 400k），
  各模型预算表可查（agnes 400k / deepseek 102k / claude 160k …）；
- **JSONL 单一真相源（C1–C12，2026-11-18）**：
  - 写侧：`react_core._sqlite_log_message` 成唯一 JSONL 写缝（全量不截断，`full` 路径
    user/assistant 不截断、tool 封顶 8000）；SQLite `messages`/`sessions` 停写（降为派生缓存，
    web 桥保留读面）；sessions-JSON 壳/bootstrap/backfill 全退役；
  - 读侧：五个读口全翻 JSONL-first（`/switch` / ReAct 调用口 / `-c` 续接 / 每轮记忆注入 / LLM 提示词），
    零账本条目才落 SQLite 兜底（老会话行为不变）；
  - `execution_flow` 条目：任务完成点在 JSONL 里落一条完整执行流程快照（结构化字段），
    `/switch` 渲染直接按字段走，历史数据无此条目时回落碎片重组；
  - 子代理工具行：`_emit_tool_row` 统一入口，主/子代理都写账本（full 路径），
    SQLite 按角色分写（主普通 / 子代理 `require_subagent`）；
- 429 惊群治理：全局限流器 + 被拒全组冷却 + provider 心跳请求队列，免费档「每分钟 20 个」不打架；
  provider 欠费（402）落盘拉黑，不再反复撞。

### 8. 工具面亮点

- **MCP 热加载**：插件/MCP 配置变更免重启（影子工具 + 表格注册 + 对账 + `mcp_rescue`），
  同名 server 先拆旧连接再写新配置；
- **`read_file` 视觉与二进制诊断**：按魔数/扩展名分流——图片走 `_apply_vision_parts`
  （PIL 降采样 ≤1568px，视觉模型注入 `image_url` part，非视觉模型文字降级说明）；
  PDF/zip/docx 返回结构化「怎么读它」指引（`pdftotext` / `unzip -l` …）；
- **shell_guard 安全边界**：高危命令/敏感路径（`~/.xiaolei` 生产目录、mv/cp 目标）拦截，测试写保护；
- **权限门分级**（`permission_gate.py`）：`banned`（curl/wget/nc/ssh 等外泄出口硬拒）> `priv`（sudo，
  弹窗+密码）> `ask`（未知命令，弹窗）> `safe`（只读白名单）。12-16 把 **curl 从 banned 降为
  DESTRUCTIVE/ask**——有用户在场可弹窗确认（外联由人决定），无人值守按 `unaskable_policy` 拒绝，
  安全红线不降（详见 `2026-12-16-permission-gate-curl-ask-tier.md`，92 例权限回归全绿）。
- **fetch_url JSON 投影**：GitHub search 等数组响应自动 top-N × 紧凑字段（可选 `fields`/`per_page`），
  防 4k 截断残片；
- **搜索工具**：内置 web 搜索 + Sourcegraph 代码搜索（sourcegraph 收尾、守卫提示词）。

### 9. 可插拔插件系统（单一系统）

`core/plugin_registry.py` 的**唯一插件来源**是 `~/.xiaolei/plugins/`（含 skill / mcp / 模型提供商
/ tool / memory / cli），共 6 个可插拔面：tool / mcp / skill / llm / memory / cli。
仓库内 `plugins/` 已退役（2026-11-10）—— bundled 通道代码仍在，目录不存在即自动跳过。

- 内置能力已插件化（MCP、349+ 专家、video_generation 等），用户写一个 `register(ctx)` 就能扩展；
- llm 面桥接：插件提供商档案自动注册进 `provider_registry`（同名拒绝覆盖 + WARNING）；
- MCP 单源 = 插件收敛：`/mcp` 列表里每台 server 标「← 哪个插件」，插件面板反标能力
  （`MCP×1 (filesystem) · 工具×2`）——信息双向流动。

### 10. 工程质量纪律（这套项目的「人设」）

- **修一个 bug 必须同 commit 交 1 个最小回归测试**（`tests/regress/`，TDD 先红后绿，永不删守卫）；
- `scripts/run_tests.sh`：`env -i` 封闭宇宙 + 逐文件 subprocess + 300s 单文件超时 + 失败自动重试 1 次
  （flaky 会 LOUD 报 `FLAKY` 而不是假装绿）；**改代码前必须有绿基线**；
- 测试封闭宇宙：凭据清空 / 生产目录写保护 / 非 localhost 外网阻断（`tests/conftest.py`），
  真 LLM 测试 opt-in（`XIAOLEI_REAL_LLM=1`）；
- 每次事故复盘落 `Hermes执行记录/YYYY-MM-DD-主题.md`（做了什么 / 根因 / 改了哪些文件 / 验证 / 遗留），
  日期即最后修改日——`ls -lt` 直接看出真新旧。这套记录本身就是项目的活文档。

### 11. 三端一体：终端 / 桌面 / 网页（同一套数据）

小雷版不是「一个 CLI + 一个网页」，而是**三端共用同一套 `~/.xiaolei` 数据**（sessions / ledger /
goals / vector / subagent_sessions / runs / ui_groups …），同一套 FastAPI(8001) 核心：

| 端 | 入口 | 形态 | 说明 |
|---|---|---|---|
| **终端** | `xiaolei` / `python cli.py` | 全屏 TUI（常驻） | 主力，见 §三·4 |
| **桌面** | `./启动.sh`（Electron） | `ui/omb/electron-xlb` | 拉起/复用 Python 服务 + 同源网关 + 系统托盘；electron-builder 三平台 |
| **网页** | `ui/omb` vite（5199） | React + TS（xlb 壳 `index-xlb.html`） | 8 个视图：群 / DAG / Wf / 广场 / 工具 / Provider / MCP / Pulse |

**桌面壳（Electron）三件事**（`ui/omb/electron-xlb/main.mjs`，取壳取件、不搬 OMB server）：
1. **服务生命周期**：`8001 /api/health` 健康就复用（external，退出不杀）；没起就 spawn
   `.venv/bin/python main.py`，轮询到就绪（`service.mjs`，纯逻辑可单测）。
2. **同源网关**：`static-server.mjs` 在 `127.0.0.1:<gw>` 上挂 `dist/` 静态 + `/api/*` 反代到 8001，
   窗口加载 `index-xlb.html`——聊天/审批/SSE 全走 HTTP 同源，preload 只暴露最小面（不碰 IPC）。
3. **系统托盘**：显示窗口 / 重启服务 / 停止服务 / 退出；服务在跑蓝点、无灰点。
   打包走 `electron-builder.yml`（macOS zip / Windows NSIS / Linux，GitHub 公开发布 + 自动更新）。

**网页壳（vite）**：`ui/omb` 双入口 build（`index.html` = OMB 原壳留 sanity，`index-xlb.html` = 小雷 M0），
`XlbShell` 8 视图 + 侧栏会话/群双区 + 顶栏 LLM 健康灯 + 皮肤切换；`/api` 代理默认 8000，
后端不在时 `XLB_API_TARGET=http://127.0.0.1:8001` 直连核心。

**为什么要三端**：终端是干活主力（深度交互 / 看子代理 / 跑编排）；桌面/网页是**观察 + 轻交互**——
群聊（BOT 群 UI）、DAG/Wf 进度、工具/Provider/MCP 面板、审批卡，浏览器开一个就能看，
且和终端操作的是**同一份会话与数据**（`session_standard.db` + 账本），互不冲突。

> 桌面/浏览器自动化四端体现（12-01 深度分析）：内置 MCP `computer` 14 坐标工具、CLI `orca computer` + `ego-browser`、网页 LiveView 实时画面（CDP screencast + 双向接管）、Electron 同源网关 + 启动身份；**唯一真闸门 `human_lock`**（锁定期 `browser_*/computer_*/gui_*` 全 DENY、不排队）。六条自动化路线并存、两套 MCP 注册来源（`.mcp.json` vs `~/.xiaolei/plugins/`）→「在册≠已连接≠插件勾选」是已知混乱点；详见 `demo-desktop-browser-automation.html` 与 `Hermes执行记录/2026-12-01-桌面与浏览器自动化深度分析-四端体现与问题.md`。

### 12. Agent 独立屏工作区（2026-12-02）

让 agent 在**一块专属 display** 上干活，你的主屏完全不受影响，你在网页看板实时看它。**不装任何东西**——用系统已有的第二块屏即可；装了 BetterDisplay 后可升级为纯软件虚拟屏。

**怎么用**：网页端「实时画面」→ 切到 **Agent Display** tab → 选一块显示器（默认自动选非主屏那块）。后端 `display_stream` 后台 1.5fps 抓这块屏推到 `agent-display` 频道，看板实时渲染。

**agent 怎么操作这块屏**：坐标是 **Quartz 全局坐标**（不再是 pyautogui 的锁主屏坐标系）——

- `computer_list_displays` 查所有屏的坐标范围（主屏 `0..2056`，副屏通常负 x 如 `-2560..0`）
- `computer_click/drag/scroll/move_cursor` 用 `CGEventPost(kCGHIDEventTap)`，**能点到副屏负坐标**（pyautogui 实测 `moveTo(-100,400)` 无效）
- **跨屏打字前必须先 `computer_launch_app` 激活目标应用**：Quartz 点击能把鼠标移到副屏，但 macOS 不会自动把键盘焦点给副屏窗口；焦点没过去 `type_text` 会打到主屏

**升级为虚拟屏（可选）**：BetterDisplay 的「Virtual Screen」就是一块普通 display——建好后 `display_stream` 自动选中它（非主屏），或在 Agent Display 下拉里选、设 `XIAOLEI_AGENT_DISPLAY_ID=<id>` 固定，代码无需改。

装法（实测无需系统扩展，CLI 直接创建）：
```bash
# 装 app（brew cask 可能卡在 API 下载，可手动下 GitHub release dmg 拖进 /Applications）
brew install --cask betterdisplay  # 或手动：下载 dmg → 挂载 → cp BetterDisplay.app /Applications/
# 创建 + 连接虚拟屏（一行搞定，无需 GUI 点、无需系统扩展授权）
/Applications/BetterDisplay.app/Contents/MacOS/BetterDisplay create -type=VirtualScreen
/Applications/BetterDisplay.app/Contents/MacOS/BetterDisplay set -type=VirtualScreen -connected=on
```
建好后重启后端（让 `display_stream` 重新枚举显示器）即可。验证：`curl localhost:8801/api/live/display/status` 看 `display_id` 是否为新虚拟屏。

**抓屏回退**：`CGDisplayCreateImage` 需要屏幕录制权限；无权限时 `display_stream` 自动回退到 `screencapture -D <index>`（系统工具自带权限，绕开 Python 的 TCC 限制），虚拟屏/物理屏都能抓。

**配置**：`XIAOLEI_DISPLAY_STREAM=0` 关抓流；`XIAOLEI_AGENT_DISPLAY_ID=<id>` 指定屏；REST `GET/POST /api/live/display/status|config` 运行时选屏与 fps。

**能力边界**：只对 display 级捕获与全局坐标操作成立；macOS 不给空 Space 捕获、不给跳指定编号的 Space、不给后台静默操作不暴露 a11y 的原生窗口（备忘录/微信这类）。详见 `Hermes执行记录/2026-12-02-Agent独立屏工作区落地.md`。

> 注：`ui/omb/electron/`（OMB 上游壳，242 文件）是 vendor 的 Apache-2.0 资产；小雷实际用
> `ui/omb/electron-xlb/`（取壳取件的最小桌面壳）。分发页面/桌面二进制需一并携带 OMB 的
> `LICENSE` + `NOTICE`（合规项）。

---

## 三·补充、能力实证（2026-11 真实测试成绩单）

> 数据来源：`Hermes执行记录/2026-11-18-小雷agent完整测试汇总最终版.md` 及同日弱点分析、
> `2026-11-19-子代理专项回归测试结果.md`、`2026-11-17-Terminal-Bench-小雷agent-CLI运行全部考题深度分析.md`。
> 口径：通过 `python cli.py` 真实运行，非 Claude Code 手动解题。

### 多步骤真实项目题（7 题，pytest 全量）

| # | 任务 | pytest | 耗时 | 独立度 | 核心能力验证 |
|---|------|--------|------|--------|-------------|
| 1 | Budget Tracker | 9/9 ✅ | ~13min | **100%** | TDD 迭代、bug 修复、CLI 实现 |
| 2 | Sales Pipeline | 9/9 ✅ | ~10min | **95%** | 自修正测试期望值（27→25） |
| 3 | NotifyHub | 13/13 ✅ | ~12min | **80%** | 自建 YAML 解析器、6 模块联动 |
| 4 | Q05 tree-parser | 8/8 ✅ | ~5min | **100%** | 特殊字符处理、diff 验证闭环 |
| 5 | Event Sourcing | 11/11 ✅ | ~10min | **85%** | 架构设计、命令/事件分离 |
| 6 | Q04 regex-log | ⚠️ PARTIAL | ~5min | **40%** | 正则精简（6086→455），但语义不足 |
| 7 | 库存管理系统 | 9/9 ✅ | **~3min** | **100%** | CLI 参数边界（float/int/+号/空格）全部正确 |

**通过率：6/7（86%）**，最新两题（Q05 + 库存管理）均 **100% 零人工独立交付**。

### 相比早期测试的三个突出进步

1. **CLI 参数边界从最高频失败点降级为中低危**
   早期：`--desc "hello world"` 含空格即崩（三轮都出问题）；float 传错 timestamp 导致 AttributeError。
   11-19 库存管理题：float/int/+号/空格**全部正确处理**，历史顽疾首次完全克服。

2. **子代理循环检测虚高硬杀 bug 确认修复**
   Oct 16 发现 `middleware_kill_plan` 在子代理读 1 次文件后误杀（"相同工具调用重复 5 次"）。
   11-19 专项回归：零次触发；修复细节——`read_file` 硬限 5→999、"双计修复"（pending 阶段先 +1、
   结果落账时退回再判定）、哈希 key 改为"工具名+参数"（不同参数的 read_file 不算重复）。
   子代理可完整并行执行（orchestrate success=True，159.4s，2/2 任务完成）。

3. **hard 级 Terminal-Bench 首次通过 CLI.py 真跑**
   `llm-inference-batching-scheduler`（hard）：6/6 官方测试全过，是 CLI.py 单命令模式
   真跑并通过的第一个 hard 级题目。此前宣传的"19 题全绿"均为 Claude Code 手动解题，
   本场口径已修正并记录。

### 已验证的强项

- TDD 迭代工作流（改一段测一段，循环收敛全绿）
- 多文件协作（5-7 个模块联动修改无依赖混乱）
- 模块化设计（自动拆分 reporter / config_loader / event_processor）
- 自我修正（发现测试期望错误后主动修正）
- 特殊字符安全处理（`& % $ ` < > ~ *` 等 18 种字符原样传递）

### 持续弱点（诚实记录）

| 弱点 | 现象 | 数据 |
|---|---|---|
| 工具调用规范理解 | `execute_shell` timeout 参数偶有遗漏；重复工具调用浪费轮次 | Event Sourcing：56 次调用 7 失败 27 重复 |
| 死胡同时机判断 | 遇到工具规范问题不会主动换路径，会重试直到 timeout 触发 | Q04 regex 写了 6086 字符后继续钻牛角尖 |
| 单 regex 复杂语义 | "最后日期"+"IP 存在性"两个语义组合表达困难 | Q04：6086 字符（全错）→ 455 字符（通过但只命中 2/9） |
| dataclass 缩进 | 内嵌方法/if 块内函数定义缩进偶发错位 | NotifyHub：models.py 缩进坏掉需人工重写 |

---

## 四、架构总览

```
┌─────────────────────────────────────────────────────────────┐
│ 用户交互层                                                  │
│  ┌──────────────────────┐ ┌──────────────────────┐ ┌──────────────────────┐ │
│  │ CLI / 全屏 TUI        │ │ 桌面壳 Electron       │ │ 网页壳 vite (ui/omb)│ │
│  │ cli.py → EnhancedCLI │ │ ui/omb/electron-xlb  │ │ 5199 index-xlb.html │ │
│  │ PTInputSession 常驻  │ │  同源网关+托盘+拉起  │ │  XlbShell 8 视图    │ │
│  │ 命令面板 ctrl+k ·弹窗 │ │  服务生命周期        │ │  /api 代理→8001    │ │
│  └────────┬──────────────┘ └──────────┬───────────┘ └──────────┬───────────┘ │
│           └─────────────────── 三端共用同一套 ~/.xiaolei 数据 ─┘            │
└─────────────────────────────────────────────────────────────┘
            │  (三端都经 /api/… 打到同一个 Python 核心 8001)  │
            ▼
┌─────────────────────────────────────────────────────────────┐
│ 核心引擎层 core/multi_agent_v2/                             │
│  run_unified() → ReActCore.run_react()                      │
│    ├─ 13 层 MiddlewareChain（含 DecisionPoint 决策点信号）  │
│    ├─ 完成判定: 验证器证据门 + 数据接地门 + 交付物回读     │
│    ├─ TaskProgress(能力追踪) + GoalStore(跨会话指针)        │
│    ├─ 工具面: ToolRegistry(内置 12 + 插件/MCP 热展开)      │
│    │         + ShellGuard 安全边界 + 工具全挂预检          │
│    ├─ 子代理: spawn.task / followup / mailbox(对等消息)     │
│    │         + 认知交接块 + SQLite 会话树(parent_id)        │
│    ├─ 编排: AgentPool(standby 架) + DAGStateMachine(门控)  │
│    │         + JS Workflow(bridge.mjs IPC, stallMs 看门狗) │
│    └─ 记忆: 7 层 ContextCompactor(85% 滑窗) + LLM 长摘要    │
│                     + SQLite 会话/账本(标准表 + 全量 JSONL) │
└─────────────────────────────────────────────────────────────┘
            │
            ▼
┌─────────────────────────────────────────────────────────────┐
│ 插件/工具层                                                 │
│  PluginManager(6 面) · MCP Client(21 内置 + 4 外部, 热加载) │
│  LLM Router: 多 provider 故障转移 + 429 全局冷却 + 心跳队列 │
│  群聊: core/group(mentions/routing/store/delivery/swarm)    │
└─────────────────────────────────────────────────────────────┘
```

### 核心数据流（一次 `/run`）

```
用户输入 → CLI/Web → ChatHandler → run_unified()
  │
  ▼ run_react():
  0. 工具全挂预检（注册表空 → FallbackHandler 弹方案，选了早退）
  1. Skill 三层匹配 + 任务类型 8-flag 判定（LLM 输出，非关键词）
  2. 主循环（while depth<10 { while steps<15 { LLM → tools → 门 } }）：
     ├─ LLM 调用（provider 故障转移 + 429 退避 + TTFT 心跳保活）
     ├─ 工具并行执行（洋葱式 Permission + ShellGuard + 同参去重 + 缓存）
     ├─ 门: 循环检测 / 数据接地 / 压缩 85% 滑窗 / 决策点注入
     └─ 收尾: 验证器证据门(类1-6) → exit_reason 如实落账
  3. 未完成 → GoalStore 指针 + runs/ 进度笔记 → `-c` 可续接
```

---

## 五、CLI 指令系统（摘要）

| 命令 | 用途 |
|------|------|
| `/run` | 单 Agent 智能工作流 |
| `/smart` `/orchestrate` `/agents` | 多 Agent（自动拆维 / LLM 写 JS DAG）|
| `/task` `/explore` `/analyze` `/build` | 4 角色子代理（explore 只读 / build 可写 …）|
| `/agent list` `/agent enter <sid>` `/agent exit` | 子代理挑选器（↑↓ 选中看流水）/ 切入子会话 / 退回 |
| `/switch` | 会话切换（含子代理最近会话，终态铺流水快照）|
| `/switch panel` | 常驻会话左栏（2026-11-19 Phase 1，窄终端 <100 列拒开回落 picker）|
| `/chat` | 聊天模式（TUI 下不冻界面）|
| `/plugin` `/mcp` | 插件多选面板 / MCP 两级面板（TUI 全支持）|
| `/model` | 模型选择器（provider 分组 + 搜索 + 连接提供商）|
| `/automate` | GUI 自动化（macOS）|
| `/scrape` `/review` `/workflows` `/tools` | 爬取 / 代码审查 / 工作流进度 / 工具列表 |
| `/debug` `/think` | 切换模式 |
| `/confirm` | 确认档位（T0 规划 / T1 调试 / T2 自动，仅会话内有效）|
| `/qa` | **质检门运行时开关**（2026-12-08）：`/qa` 状态 · `off/on` 关开 · `old/new` 切实现 · `skip` 下一轮跳过。改 `os.environ` 立即生效，不重启不 export |
| `/mw` | **中间件/钩子开关面板**（2026-12-10 新增）：中间件 on/off 与钩子级开关，space 切换，enter 展开钩子子列表；`/qa` 与中间件配置双向同步。设计详见 `Hermes执行记录/2026-12-10-命令面板中间件钩子开关化设计方案.md` |
| `/reset` `/status` `/clear` `/title` | 会话控制 |
| `-c list` / `-c` | 续接未完成任务 |

键盘（全屏 TUI）：`ctrl+f` 智能体面板 · `tab/←→` 切区 · `⏎/点击活块` 看子代理窗口 ·
`esc` 两段式退出 · `ctrl+k` 命令面板 · `PgUp/PgDn` 滚日志 · `ctrl+c` 中断执行。

### 三档模式（规划 / 调试 / 自动）

`Shift+Tab` 循环切档，底栏实时显示当前档位：**规划模式 → 调试模式 → 自动模式 → 规划模式**。
也可用 `/confirm 0|1|2` 直接指定（`/confirm` 查看当前档位）。

| 档位 | 发任务 | 工具调用 | 危险命令（sudo/rm -rf/敏感路径写） |
|---|---|---|---|
| **T0 规划** | 先写计划并弹窗问你「执行 / 不执行 / 补充」 | 挨个弹确认 | 弹 |
| **T1 调试** | 直接干活 | 普通工具免确认 | **仍弹** |
| **T2 自动** | 直接干活 | 全免确认 | **也免** |

**规划 → 执行的流转**：在规划模式发任务 → AI 只写计划（不执行）→ 弹窗选「✅ 执行计划」→
档位自动切到 **T1 调试模式**，底栏立刻显示「调试模式」（2026-12-02 修复：之前档位切了但
底栏还显示规划模式），并用已批准的计划文本重跑一个**全新的执行轮**——不是半规划半执行。

**执行中切档即时生效**：任务正在跑时按 `Shift+Tab` 切到自动模式，**当前这个任务后续的工具
调用立刻按自动模式走**（权限门每次调用都重新读档位，不是任务开始时定死的）。唯一例外：
若此刻正好有确认卡在等你点，`Shift+Tab` 会被确认框吃掉（防止误切），处理完确认再按即生效。

> 档位只影响当前会话（纯内存，不落盘，重启回 T0）。`/plan` 命令可独立于档位开关规划模式。

---

## 六、ReAct 主循环与中间件（机制速查）

### 循环常量（`react_core.py` 头部）

`_MAX_ROUNDS=10`（全局轮次，部分任务型提 15）· `_MAX_STEPS_PER_ROUND=15` ·
`react_depth` **只在步骤循环结束后 +1**（历史上 0d9af24 引入过循环内递增 bug，已修 + 守卫）。
**方案 A（2026-11-18）取消 15 步硬上限**：`RunContext.max_iterations` 默认 10→50，
`_MAX_SUBAGENT_ROUNDS` 15→50；goal-round 续轮有界（`_GOAL_ROUND_MAX_EXTENSION=10`），
产出型任务未完成时续轮最多延 10 轮，总上限 60 轮 LLM 往返。

### 12 层中间件（`build_configured_chain`，顺序即契约）

```
 ① TodoMiddleware          防过早退出
 ② MemoryMiddleware        记忆/上下文注入
 ③ CompactionMiddleware    85% 滑窗 + L3 LLM 摘要（事实锚保护）
 ④ LoopDetectionMiddleware 循环检测（世界变没变口径）
 ⑤ ClarificationMiddleware 拦截反问 → 编号方案解析 → 弹窗
 ⑥ ReasoningMiddleware     推理优化
 ⑦ PermissionMiddleware    洋葱式权限 + ShellGuard（三态: 允许/会话允许/拒绝）
 ⑧ HookMiddleware          失败重试决策
 ⑨ ReActDepthMiddleware    深度守卫 + consecutive_failures 记账
 ⑩ KEPAMiddleware          知识沉淀 + SharedBus（操作账本 query_ledger）
 ⑪ ReflectionMiddleware    定期反思
 ⑫ DecisionPointMiddleware 决策点信号（工具连败≥2 / 同参重复 / 犹豫词 / 方案词）
```

洋葱式工具执行：`Permission → ToolCache → 参数校验 → handler → bound_result 截断 → 失败记账`。
控制面工具 `update_goal` / `write_todos` 在 `_NO_DEGRADE_TOOLS` 里——它们的失败是**系统拒绝**
而非工具故障，不降级成 execute_python（绕过证据门的旧坑）。

### 循环检测判定哲学（盯世界变没变，不盯次数）

| 旧口径（已废） | 现口径 |
|---|---|
| 同一工具名重复 5 次硬杀 | 同一**调用**（名+参数）重复且**结果一模一样**才硬杀 |
| 同一文件读过就拦 | 同一文件**版本 + 行区间**重复读才拦；不同段 = 进展 |
| 工具超时 = 墙钟 60s | 只算**机器时间**，等人点权限的时间不计（会话分桶 / 单调扣减）|
| 模式重复看工具名序列 | 看**调用身份**（名 + 规范化参数）；Layer2 按身份 25 次收口 + `×3` 失控兜底 |

实测负向对照（`tests/regress/test_regress_loop_guard_negative_controls.py`）：
`date` 型第 5 次拦、`ps` 型第 31 次拦、30 条各不相同的合法命令**不拦**。

### 完成判定：验证器说过了才算

「改完了」不算完成，「验证器在改动**之后**通过」才算（详见 §三·1 表格）。
`waiting_for_user` 是非终态：完成门不拦截、不清空 `final_answer="需要您的确认：…"`（`_is_waiting_state()` 保护，`waiting_source` 记录等待来源；`-c` 可续接）。
`verify.sh` / `pytest` / `npm test` … 输出里的 `can't open file` / `Traceback` **压过退出码 0**；
`N/M checks passed` 必须 `N==M`；`unknown` 不拦（宁缺勿误杀）。

---

### 中间件/钩子可组装开关化（2026-12-10 新增）

把 12 层中间件与每个生命周期钩子都做成**可自由开关的关节**：

| 功能 | 说明 | 入口 |
|------|------|------|
| 中间件整体开/关 | 关闭某个中间件后，它不再参与 ReAct 主循环的任何钩子分发 | `cli/pt_app.py` 命令面板 `ctrl+k` → `/mw` |
| 钩子级独立开/关 | 中间件整体开 + 某个钩子单独关（如只关 KEPAMiddleware 的 `on_finish`）| 同 `/mw` 面板，回车展开钩子子列表 |
| 运行时立即生效 | 改开关即改 `MiddlewareConfigRegistry` 单例，对当前 `ctx._chain` 及后续 `run_react` 均生效，不重启 | `core/multi_agent_v2/agents/middleware_config.py`（新建） |
| 用户自定义中间件 | 继承 `BaseMiddleware`，声明 `HOOKS`，实现钩子方法，`chain.add()` 注册后即出现在命令面板 | 可自主拆装，见详细方案 |

`/qa` 质检门被保留，定位为命令面板中的 QAGate 中间件条目，与中间件配置双向同步（`/qa off|on` ↔ 面板开关）。

详细设计见：`Hermes执行记录/2026-12-10-命令面板中间件钩子开关化设计方案.md`


## 七~九、工具 / 记忆 / 多 Agent 的实现细节见 §三

> **去重说明**：这三块已在 §三·5（多 Agent）、§三·6（任务接续）、§三·7（记忆与上下文）、
> §三·8（工具面）、§三·9（插件系统）完整展开。下面只补 §三 未覆盖的**实现层细节**，不重复叙述。

**工具注册模型补充**（`tool_registry.py`）：内置 12 工具 + 插件工具 + MCP 热展开（同名 `{server}_`
前缀消歧）；插件撞**内置**工具名 → 拒绝覆盖 + WARNING；撞其它插件 → later-wins + WARNING。
MCP `discover_all()` 并行 5s/server、12s 总超时；配置热加载 + 对账（`mcp_rescue`），
同名 server 先拆旧连接（stdio/http）再写新配置。（`read_file` 增强 / shell_guard / fetch_url 投影见 §三·8）

**记忆系统补充**：会话内状态 = `ctx.tool_results` / `_conversation_history` / `forced_instructions`（每轮增量）；
7 层压缩失败时降级链 = 模板 → `session_mem`；SQLite `session_standard.db` 仅 web 桥保留读面，
子代理热路径 `require_subagent` 分写；群域记忆走 `core/group/store.py`（消息流 JSONL + swarm 黑板），
与编排域隔离。（7 层管线 / 85% 滑窗 / JSONL 单一真相源 / 跨会话 GoalStore 见 §三·7，429 治理见 §三·8）

**多 Agent 实现层补充**：
- 子代理工具面 = `task()` / `followup_task` / `list_agents` / `wait_agent` / `interrupt_agent`；
  JSONL 会话树由 C7「子代理工具行进账本」支撑（交接块/partial/idle 超时见 §三·5）。
- DAG IPC 细节：`bridge.mjs` 用 `__IPC__:` 行协议、`_ipc_semaphore=16`；原语
  `agent/parallel/pipeline/$dag/workflow/phase/budget`；状态机快照落 `workflow_runs/*/dag_sm.json`。
  > JS 桥在复杂并行场景仍可能有超时/状态不同步问题（历史不稳定声明），关键任务建议
  > 先看 DAG 监控网页与 `runs/` 快照再决定续跑。
- 群聊应用端走 Web 群 UI（`core/group/` 的路由/swarm/relay 见 §三·5）。

---

## 十、技术栈

| 类别 | 技术 |
|------|------|
| Web 核心 | FastAPI + Uvicorn + WebSocket（8001；SSE 流式会话）|
| 桌面端 | Electron（`ui/omb/electron-xlb`：服务生命周期 + 同源网关 + 系统托盘 + electron-builder 三平台）|
| 网页端 | Vite + React + TypeScript（`ui/omb` 双壳 OMB + xlb；`index-xlb.html` 小雷壳）|
| 数据库 | SQLite（`~/.xiaolei/` 的 session_standard.db + sessions.db）|
| LLM | OpenAI · Anthropic · DeepSeek · OpenRouter · 智谱 GLM · Agnes（插件）+ 本地（LM Studio 等）|
| TUI | prompt_toolkit 3.x（全屏 Application）+ Rich（降级路径）|
| 搜索 | duckduckgo + BeautifulSoup + Sourcegraph + RAG |
| 浏览器 | Playwright（MCP 外部）|
| GUI (macOS) | PyObjC + PyAutoGUI + pyperclip |
| 编排 | Node.js bridge.mjs + IPC + DAG 状态机 |
| 测试 | pytest + pytest-asyncio + `scripts/run_tests.sh`（封闭宇宙 runner）|

---

## 十一、项目结构（关键目录）

```
小雷版agent/
├── main.py / cli.py / bin/          入口（Web 8001 / CLI REPL / xiaolei 命令）
├── core/
│   ├── multi_agent_v2/              V2 主路径
│   │   ├── agents/                  react_core(主循环+证据门) · middlewares(13 层) ·
│   │   │                             verify_claim(证据门单源) · subagent/(spawn/mailbox/phase_machine)
│   │   ├── tools/                   tool_registry · shell_guard · mcp client/热加载
│   │   ├── orchestration/          orchestrator(AgentPool/standby) · state_machine(DAG 门控)
│   │   ├── workflow/               js_workflow(bridge) · workflow_contract(产物命名硬门禁)
│   │   └── prompts/                34+ 个 .txt（角色/工具/块 全部外置，改提示词不动代码）
│   ├── memory/                     context_compactor(7 层) · conversation_ledger · task_continuation
│   ├── group/                      BOT 群：mentions/routing/store/delivery/swarm
│   ├── plugin_registry.py          单一插件系统（6 面 + 三通道 + llm 桥接）
│   └── engine/                     llm_backend(路由/限流/429) · provider_registry · model_windows
├── cli/                              TUI/弹窗/面板（pt_app · tui_bridge · tui_chrome · popups ·
│                                     focus_view · fleet_* · plugin_picker · mcp_picker · handlers/）
├── ui/omb/                           网页/桌面壳（vite 5199，xlb 皮 + 群 UI + bot 面板）
│   ├── electron/                     OMB 上游 Electron 壳（vendor，Apache-2.0）
│   └── electron-xlb/                 ★ 小雷桌面壳：service(服务生命周期) + static-server(同源网关) + main(tray)
├── plugins/                          （已退役 2026-11-10）插件来源统一到 ~/.xiaolei/plugins/
├── mcp/                              21 个内置 MCP 服务
├── tests/                            regress/(回归守卫, 400+ 文件) · v2/ · perf_guards/ · conftest(封闭宇宙)
├── scripts/run_tests.sh              标准测试 runner（env -i + 逐文件 + 300s 超时 + 1 次重试）
└── docs/                             TECH_SPEC（sharedbus_comm 等）+ 历史方案
```

---

## 十二、测试与基线（当前口径）

```bash
scripts/run_tests.sh                  # 全套（改代码前必跑，必须绿）
scripts/run_tests.sh tests/v2/        # 单目录
XIAOLEI_REAL_LLM=1 python -m pytest tests/v2/test_comprehensive_real.py   # 真 LLM opt-in
```

- **回归守卫纪律**：修一个 bug → 同 commit 交 1 个 `tests/regress/test_regress_<行为>.py`，
  先红后绿；守卫永不删除（语义变更时迁移并注明）。
- **runner 口径**：按**文件**计；失败自动重试 1 次，仍红才 fail（flaky 会 LOUD 标 FLAKY）。
  全绿 ≠ 批量 `pytest tests/regress/` 全绿（逐文件隔离与批量共享环境口径不同）。
- **基线**：2026-11-20 全量门 ~723 文件，常态 **711-723 绿**；
  已知预存红（并行工作线，勿归因自己）：
  `tests/regress/test_regress_dag_dom_e2e.py`（依赖桌面 HTML 文件，untracked）
  与 `tests/regress/test_regress_dag_sm_arbitration.py`（dag 线 flip#2 WIP）——
  跑前看 `Hermes执行记录/` 当天记录里的红名单。
- **已知 flaky**：`tests/perf_guards/test_scale_shape.py`（脚本自动重试即过）；
  `tests/regress/test_regress_contract_ignores_replayed_transcript.py`（偶发红，重试即过）；
  `tests/regress/test_regress_switch_lists_real_sessions.py`（DB 单例跨文件串扰，单跑全绿）。
- **真 LLM 测试默认全跳过**：无 `XIAOLEI_REAL_LLM=1` 的「调真 LLM」测试曾把套件挂死过，禁止新增。

---

## 十三、配置（摘要）

```bash
# LLM（任选一组，可多配 → 路由自动故障转移 + 429 全局冷却 + 欠费拉黑）
OPENAI_API_KEY=…  ANTHROPIC_API_KEY=…  DEEPSEEK_API_KEY=…
# 默认模型：deepseek-v4-flash（12-01 由 deepseek-chat 切过；model_picker 按提供商把 deepseek-* 归到同一组）
ZHIPUAI_API_KEY=… OPENROUTER_API_KEY=…

# 服务
AGENT_PORT=8001   LOG_LEVEL=info   DEV_MODE=false

# 常用门控 env（默认值即安全态，<=0 多为回滚旧行为）
XIAOLEI_TUI=1|0            # 全屏 TUI（0=老内联输入）
XIAOLEI_TUI_MOUSE=1|0      # 鼠标滚轮/点击（0=换取拖选文本）
XIAOLEI_SPINNER=0          # 关 spinner 动画
XIAOLEI_HANDOFF_MODE=auto # 认知交接块（off=回滚老行为）
XIAOLEI_SWITCH_COMPRESS_LLM=auto|off  # /switch 历史压缩：auto=LLM 主+确定性兜底；off=纯确定性
XIAOLEI_TOOL_PREFLIGHT=1  # 工具全挂预检（0=关）
XIAOLEI_AGENT_STALL_MS=900        # stall 看门狗（<=0 回退固定墙）
XIAOLEI_AGENT_STALL_MS_CAP=3600    # 绝对上限
XIAOLEI_AGENT_FAILOVER_MAX=3      # 编排 failover 次数
XIAOLEI_AGENT_429_PAUSE_CAP=90    # failover 前等 429 冷却
XIAOLEI_DAG_STATE_MACHINE=0|1     # 确定性 DAG 状态机（默认关）
XIAOLEI_AGENT_STANDBY=auto|on    # 节点不死 standby（默认 auto=关）
XIAOLEI_GROUP_SWARM=1|0         # 群 swarm 编排（默认关）
XIAOLEI_QUALITY_GATE=0|1        # 质检门总开关（0=关，1=开；未设置=默认关，要开就 /qa on 或 1）
XIAOLEI_INDEPENDENT_QA=0|1      # 质检实现（0=旧单次 LLM 审叙述，1=新独立 ReAct 查现场；默认开）
XIAOLEI_QA_SKIP_ONCE=1          # /qa skip 写的一次性跳过标记（run_react 入口消费后复位）
XIAOLEI_SHOW_SPLASH=0           # 关 CLI 启动大 logo 欢迎屏（2026-12-08 起默认显示）
XIAOLEI_DISPLAY_STREAM=1|0      # agent 独立屏抓流（默认开；0=关）
XIAOLEI_AGENT_DISPLAY_ID=<id>   # 指定 agent 专属屏（默认非主屏；BetterDisplay 虚拟屏建好后设这里）
```

### 项目级 `.xiaolei/`（2026-12-20）

在**目标项目目录**放 `.xiaolei/config.json`，即可覆盖全局 `config/app_config.json`
（深合并，只覆盖出现的键，其余继承；写操作仍写回全局）：

```json
{ "llm": { "default_model": "deepseek-chat", "rate_limit_rpm": 7 } }
```

配套能力：

- **共有开发经验文件**：自动读项目根 + 子目录的 `AGENTS.md` / `CLAUDE.md` /
  `.cursorrules` / `GEMINI.md`（`XIAOLEI_AGENTS_FILES` 逗号分隔可改）。
- **会话/记忆按项目隔离**：新会话带 `project_id`，`/sessions` `/switch` 默认只看本项目
  (`--all` 看全部)，`-c` 优先本项目断点；项目记忆镜像在 `.xiaolei/memory/`。
- 门控：`XIAOLEI_PROJECT_CONFIG=0` 关配置覆盖，`XIAOLEI_SESSION_PROJECT_SCOPE=0` 关会话过滤。

MCP 配 `.mcp.json`（21 内置 + 4 外部：codegraph / playwright / context7 / deepwiki）。

**MCP server 全量（2026-11-25 实测 27 个已注册）**：

| 类别 | server 名 | 说明 |
|---|---|---|
| 浏览器 | `ego_lite` | ego lite.app（CitrLabs Chromium fork）的 stdio MCP 封装，4 工具：`ego_skill` / `ego_run_js`（agent 写多步 JS，主入口）/ `ego_task_space`（list/new/claim/handoff/takeover/finish）/ `ego_browse`（单步糖）。TaskSpace 模型：space → Pages（p1/p2 标签），`page.snapshot()` 拿 a11y 树 refs（`@N` + `loc=role:`/`loc=css:` 定位器），`page.screenshot()`，`page.click/fill/goto/evaluate/waitForTimeout`，`task.finish({keep})` 纪律。状态持久在 ego lite.app 内（TaskSpace/登录）跨调用，无 daemon。 |
| 桌面 CUA | `agent_desktop` | Vercel Labs agent-desktop CLI（v1.2.0）的 stdio MCP 封装。macOS 需 Accessibility + Screen Recording 权限（2026-11-25 实测 DENIED，需用户手动授权）。 |
| 浏览器自动化 | `gui-automation-mcp` / `webarena-browser-mcp` | 备用浏览器自动化 MCP。 |
| 代码检索 | `codegraph` | CodeGraph MCP（仓有 `.codegraph/` 时优先用，无则跳过）。 |
| 文档 | `deepwiki` / `context7` | 外部文档检索。 |
| 测试 | `playwright` | 端到端浏览器测试。 |
| 其他 | 余下 ~15 个 | 内置工具 + 插件注册的 MCP server（`plugin_registry.py` 管）。 |

**EGO-LITE 浏览器集成（2026-11-19 E2E 验证全链路通过）**：
- ego lite.app（Chromium fork，PID 常驻）+ ego-browser CLI（`/Users/Admin/.local/bin/ego-browser`）+ `ego_lite_mcp` 插件（`~/.xiaolei/plugins/ego_lite_mcp/`）。
- 脚本写法：`ego-browser nodejs -e 'script'`（top-level await OK，ESM imports OK，`require` 不允许）。
- 跨调用定位器：`loc=css:` / `loc=role:` / `loc=href`（`@N` refs 仅同调用内有效）。
- 详见执行记录 `2026-11-19-EGO-LITE浏览器集成E2E验证`。

**OMB 对照与补缺（2026-11-25 深度扫描）**：
- 详见执行记录 `2026-11-25-OpenMausBot全功能能力清单`（报告 A）+ `2026-11-25-小雷版网页应用版现状对照与补缺方案`（报告 B）+ `2026-11-25-修复报告-浏览器实操发现与修复`（报告 C）。
- 我方独有（OMB 没有）：验证器证据门 / 13 层 ReAct 中间件 / JSONL 单一真相源 / TUI 活块 + 聚焦窗口 / DAG 状态机 + 监控页 / 插件面板六 tab / /loop /goal 外层循环 + 质检回炉 / 429 退避 + 心跳队列 / 跨会话续接 / 上下文压缩 7 层编排器。
- OMB 独有（我方缺，补缺优先级）：P0 本地 CUA 实机（agent_desktop 授权即可）/ P1 实时画面（Browser Live + Screen Live）+ 定时任务 + 模型路由 + checkpoint 回滚 / P2 云 VM + ACP 多后端 + Skills + Composio / P3 研究目录 + TTS + CRM。

**实操发现（2026-11-25 ego lite 浏览器对 8801 + 5199 各跑一遍）**：
- 8801 会话搜索不匹配 bot 名（只匹配标题）→ P1 修复：后端搜索加 bot 名匹配。
- trivial prompt "你好，请只回复 OK" 跑了 17 次工具调用 → P0 修复：ReAct 加 trivial 短路。
- agent_desktop macOS 权限 DENIED → P0：用户手动授权（系统设置 → 隐私与安全 → 辅助功能 / 屏幕录制）。
- 详见报告 C。

---

## 十四、溯源：Hermes 执行记录（这 8 周的改进主线）

`/Volumes/应用及项目扩展/Hermes执行记录/` 是本项目所有项目级改动的**活文档**
（每回合必写：做了什么 / 根因 / 改了哪些文件 / 验证结果 / 遗留项；日期 = 最后修改日）。
按主题的「必读几篇」：

| 主题 | 代表记录 |
|---|---|
| 验证器证据门（假完成拦截）| `2026-10-24-验证器证据门-假完成拦截与满分对照` |
| 循环检测哲学 | `2026-10-24-重要-循环检测哲学-盯世界变没变不盯次数` |
| 429 惊群 + 85% 滑窗压缩 | `2026-10-05-LLM429惊群与85%滑窗压缩落地执行记录` |
| 子代理 partial 半程成果 | `2026-10-04-子代理失败partial验收M3M4M5` · `2026-10-05-子代理响应式超时改造执行报告` |
| 认知交接块 + 切入子会话 | `2026-10-29-子代理接入改造-认知交接块与切入子会话` |
| 全屏 TUI 固定输入框 / 底栏 | `2026-10-29-全屏TUI固定输入框落地` · `…底栏美化` · `…滚轮与弹窗修复` |
| spinner 不写屏 / 活块 / 点块进窗口 | `2026-10-30-TUI输入行里的思考行-spinner不写屏` · `…执行期看见子代理-落地实现` · `…子代理块鼠标点击进窗口` |
| 多选弹窗 + async 选择器 | `2026-11-02-TUI多选弹窗与async选择器` |
| JS 编排容错（stallMs/failover）| `2026-11-03-JS编排超时stallMs看门狗与429退避对齐` |
| BOT 群（路由/swarm/缺陷修复）| `2026-11-01-BOT大圈P0基础层落地` · `2026-11-01-T6群swarm阶段化编排分期1` · `2026-11-02-BOT群P1P2缺陷修复方案` |
| SharedBus 增厚 B1-B7（账本/花名册/通信/standby/主席/状态机）| `2026-11-05-SharedBus增厚四件套方案与ORCa派活` · `2026-11-06-SharedBus B1-B7 修改复核与验收` |
| 任务接续（Ctrl-C 可续）| `2026-10-27-环境即记忆-第一步执行报告` · `2026-10-26-任务接续重构计划` |
| 方案选择/权限三态弹窗 | `2026-11-07-高级弹窗补全-方案选择与权限三态` · `…方案选择弹窗完善分析报告` |
| read_file 视觉/二进制诊断 | `2026-11-07-read_file图片识别与二进制诊断修复` |
| 可运行 HTML 守卫 | `2026-11-06-可运行HTML入口一致性守卫` |
| 桌面/网页 壳（Electron + vite 8 视图）| `2026-10-26-xlb壳OMB视觉移植` · `2026-11-03-xlb后端开启与8000代理坏档` · `2026-11-01-群视图铺满主区GroupView充满屏幕` |
| **记忆收敛 JSONL 单一真相源 C1–C12**（SQLite 停写、五个读口翻 JSONL-first、execution_flow 快照）| `2026-11-18-记忆收敛JSONL单一真相源C1-C10` |
| **方案 A 取消 15 步硬上限**（max_iterations 10→50，goal-round 有界续轮）| `2026-11-18-方案A取消15步硬上限实施` |
| **独立 DAG 监控网页**（SVG 拓扑 + WebSocket + 状态机快照默认落盘 + /orchestrate 结束打印 URL）| `2026-11-19-DAG独立监控网页与状态机默认落盘` |
| **会话切换 UX 持久化左栏**（`/switch panel`，头锚定 + 点行排队 + 窄终端拒开）| `2026-11-19-会话切换UX持久化骨架` · `2026-11-19-C11会话切换偏移索引优化` |
| **C11 历史日志显示修复**（XML 标签清洗 + 换行拆分 + 身份前缀关闭）| `2026-11-19-C11历史日志显示修复` · `2026-11-20-实施快照存完整页面持久化到JSONL` |
| **EGO-LITE 浏览器集成 E2E**（citrolabs/ego-lite 加载 DAG 监控页验证全链路）| `2026-11-19-EGO-LITE浏览器集成E2E验证` |
| **能力实证（多步骤项目题 + 子代理回归 + Terminal-Bench 口径修正）**| `2026-11-18-小雷agent完整测试汇总最终版` · `2026-11-19-子代理专项回归测试结果` · `2026-11-17-Terminal-Bench-小雷agent-CLI运行全部考题深度分析` |
| **OMB 深度扫描 + 补缺方案 + 浏览器实操修复（三报告）**| `2026-11-25-OpenMausBot全功能能力清单` · `2026-11-25-小雷版网页应用版现状对照与补缺方案` · `2026-11-25-修复报告-浏览器实操发现与修复` |
| 桌面/浏览器自动化四端分析 | 人机互斥 `human_lock`（锁定期 `browser_*/computer_*/gui_*` DENY、不排队）+ 六条自动化路线并存 + frame_hub 帧总线；四端（内置 MCP/CLI/网页/Electron）体现与 11 项遗留 | `2026-12-01-桌面与浏览器自动化深度分析-四端体现与问题`（分析回合；产出 `demo-desktop-browser-automation.html`） |
| `/switch` 历史压缩 LLM 级 | OpenCode 式 checkpoint 分节：LLM 主 + 确定性兜底、逐字回带 ≥50 字防劫持红线、回滚门 | `2026-12-01-switch切会话压缩升级OpenCode式checkpoint.md` |
| TUI 输入框鼠标拖选复制 | MOUSE_UP 写系统剪贴板（pbcopy）+ 保留选区；backspace `\x7f` 删选区/退格 | `2026-12-01-TUI输入框鼠标拖选复制.md` |
| waiting_for_user 非终态 | 完成门不拦截/清空等待态；`_is_waiting_state` + `waiting_source` 来源标记 | `2026-11-30-waiting_for_user非终态修复.md` |
| 计划未执行根因（待办） | plan/todo “写完就死文档”：无执行期注入、0/6 不拦 complete、无偏离检测 | `2026-12-01-计划为何没被执行-根因分析.md` |
| 规划模式完成门白名单 | `plan_only_mode` 只查 plans 目录 `write_file` + `write_todos`；todo 缺失软提醒 | `2026-11-27-规划模式完成门白名单.md` |
| 编排自动打开 HTML 交付物 | `chat_handler` 结束后自动在浏览器打开交付物；`~/Desktop` 路径幻觉回落真实路径 | `2026-11-24-编排完成后自动打开交付物网页.md` · `2026-11-24-auto-open路径幻觉修复.md` |
| **续接确认弹窗标签修**（2026-12-08）| 剥「开工前强制」系统脚手架 + 去 markdown + 超长省略号，不再半截话 | `2026-12-08-续接确认弹窗标签显示系统脚手架修复.md` |
| **弹窗显示乱/选不了深度分析 + 方案一实施**（2026-12-08）| 方案弹窗 multi 条状/噪音尾行的根因 + 5 档可视化方案；已实施纯文案方案一 | `2026-12-08-弹窗格式乱与无法选择方案深度分析.md` · 样张 `demo_popup_options_layouts.html` |
| **CLI 大 logo 默认关→恢复**（2026-12-08）| `84699d84` 把欢迎屏 opt-in，改回默认显示 | `2026-12-08-CLI启动大logo消失根因.md` |
| **`/qa` 质检门运行时开关**（2026-12-08）| CLI 改 env 即时切质检门 on/off、新旧实现、下一轮跳过 | `2026-12-08-qa质检门运行时CLI开关.md` |
| **工具调用 XML 记号泄漏 / 假 verification_failed 三根因**（2026-12-15/16）| 工具调用变体回声检测器 + 段级剥离探测副产品退出码不算验证失败 + 子代理读取门误杀修复；真机探针 + observation 400 双回归修复 | `2026-12-16-b96676a9-三根因修复-工具调用XML泄漏与验证器假失败与子代理读取误杀.md` |
| **Checkpoint 统一封装 + 无正则自动续跑**（2026-12-15/16）| 5 层状态统一封装 + 三条正交恢复语义 + LLM 语义意图识别（绝不用正则）+ 回滚续做弹窗 | `2026-12-15-Checkpoint统一封装分层恢复方案.md` · `2026-12-16-自动断点续跑无正则LLM意图识别.md` |
| **断点续跑跨会话串台 / Docker 验证门死循环**（2026-12-15）| 跨会话回退根因分析 + 验证门把被剥离探测的副产品退出码误判失败的死循环修复 | `2026-12-15-断点续跑跨会话串台与Docker验证门死循环深度分析.md` |
| **curl 从 banned 降 ask**（2026-12-16）| 外联由人弹窗决定，无人值守 deny | `2026-12-16-permission-gate-curl-ask-tier.md` |
| **TUI 选项输入阻塞修复**（2026-12-16）| select_option 10+7 处 maybe_offload | `2026-12-16-TUI输入阻塞修复.md` |

> 注：目录内文件名的日期 = 该记录**最后被修改**的日期（追加过就改名到当天），
> 翻旧主题时按内容找，不必按文件名猜时间线。

### 当前未修/在飞清单（改代码前看一眼，别撞车）

- 工具调用链四问题（LLM 重试脏 JSON / 覆盖门旧报告误报 / 骨架驳回措辞 / shell grep 绕过 search_files）
  → `2026-11-07-工具调用链四问题未修记录`（用户拍板「之后考虑」，仅记录）；
- 停用插件不撤它的 MCP server（`deactivate` 写回条件反了，已实测复现）→ `2026-11-02-未解决-停用插件不撤MCP服务器`；
- 预存红测试（DAG 监控线）：`test_regress_dag_dom_e2e` / `test_regress_dag_sm_arbitration`
  属并行工作线，跑全量前看当天记录红名单；
- `refactor/memory-jsonl-restore` 分支（C1–C12）已合入主线，注意 SQLite `messages`/`sessions` 停写语义（JSONL 为真相源）。

---

## 十五、已知风险与生产建议

| 优先级 | 项 | 建议 |
|--------|-----|------|
| 🔴 P0 | CORS `allow_origins=["*"]` + credentials | 生产收敛白名单 |
| 🔴 P0 | 验证器证据门对**非命令型**验证（如 UI 手工验收）无感知 | 交付物模板里写清验收命令 |
| 🟡 P1 | `react_core.py` 单文件 7500+ 行，词表判定多处内联 | 拆模块 + 判定收单源 |
| 🟡 P1 | JS 编排在复杂并行下仍有超时/状态不同步史 | 关键任务走子代理 + 状态机门控 |
| 🟡 P1 | PyObjC 写在通用依赖（Linux 部署）| 移 optional-dependencies |
| 🟢 P2 | torch 全量引入镜像大 | CPU-only wheel / 按需 |
| 🟢 P2 | 缺 OpenTelemetry/Prometheus、bandit/pip-audit | 中间件管线加 span 即可 |
| 🟡 P1 | plan/todo “写完就死文档”：无执行期注入、todo 0/6 不拦 complete、无偏离检测 | 计划每轮注入；todo 完成与完成门挂钩；发现标准答案/直接抄答案时拦截并上报 → `2026-12-01-计划为何没被执行-根因分析.md` |

---

<div align="center">

**小雷版 AI Agent** · ReAct + 13 中间件 + 证据门防假完成 · 全屏 TUI + 常驻会话左栏 · 子代理/DAG/群 swarm · 可插拔 LLM+MCP · JSONL 单一真相源

*本文由 Hermes 执行记录（10-01 ~ 12-16）与代码实证合成；冲突时以仓库代码与最新执行记录为准。*

</div>
