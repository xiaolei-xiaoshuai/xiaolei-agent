# 小雷版 Agent — 协作开发指南 (AGENTS.md)

> 本文件供所有 AI 会话/协作者在改代码前必读。硬性规则，非建议。

## Hermes 执行记录报告

每次计划或执行完成后，生成执行报告存到：
```
/Volumes/应用及项目扩展/Hermes执行记录/
```
命名格式：`YYYY-MM-DD-主题.md`。内容必含：做了什么、根因/理由、改了哪些文件、验证结果、遗留项。

**日期即最后修改日（硬规则）**：文件名里的 `YYYY-MM-DD` 必须是该记录**最后一次被改动**的日期。
每次向一份既有记录追加/修改内容（哪怕只改一行、哪怕主题是几天前开的），都必须把文件名重命名为当天的日期
（例如 `2026-10-28-cli子代理超时链路实测.md` 在 10-29 又追加了内容 → 改名为 `2026-10-29-cli子代理超时链路实测.md`），
并在文件内首行标题标注「截至 YYYY-MM-DD HH:MM」，让人一眼看出这文件是什么时候的状态。
**目的**：翻到旧文件改完，若日期不变，`ls -lt` 按时间排序就排不出真新旧，后续会话会误判"这是旧的没改过"。
**操作细则**：
- 改名用 `git mv` 或直接 `mv`（该目录不在 git 仓内，直接 `mv` 即可）；
- 文件内若有自引用（如"见 1.7 Run C"这类章节锚点），随改名一起校对一遍；
- 新建记录：当天日期 + 新主题，正常命名。

## 测试纪律（读改前必跑）

```bash
scripts/run_tests.sh                      # 全套 (308 文件, 必须 exit 0; flaky 文件自动重试 1 次)
scripts/run_tests.sh tests/v2/            # 单目录
XIAOLEI_REAL_LLM=1 python -m pytest tests/v2/test_comprehensive_real.py  # 真LLM opt-in
```

- **已知 flaky (预存, 非新引入; 红了先单独重跑再归因)**:
  1. `tests/perf_guards/test_scale_shape.py` — 偶发红, 脚本自动重试 1 次即过
  2. `tests/regress/test_regress_contract_ignores_replayed_transcript.py` — 2026-10-30 观测到偶发红, 重试即过
  3. `tests/regress/test_regress_session_sidebar_refresh.py::test_poll_count_upper_bound_within_interval` — 2026-11-21 A/B 实测(带改动 0/5 过, 干净 HEAD 3/5 过)确认预存 flaky: 挂钟上界测试(interval 0.05s × 0.25s 窗口断言 poll_count≥4), 线程被饿 5ms 即 3 次; 11-19 侧栏工作线(1390d0c1)提交的边界测试, 机器负载/热状态相关
  ~~test_vector_buffer_atexit_flush~~ 已根因修复 (VectorMemoryStore 单例毒丸: 半初始化对象被
  永久缓存 → _initialized 成功才置位 + 失败可重试, 批量 5 轮 240/240 绿)
- 注意: `run_tests.sh` 逐文件 subprocess + 重试, 全绿 ≠ 批量 `pytest tests/regress/` 全绿, 两边口径不同

- **基线 (2026-10-29)**: `scripts/run_tests.sh` **484 files** ALL PASSED / 0 failed
  （历史：398 files @ 2026-10-24；新增验证器证据门守卫后 397→398。2026-10-29 增
   `test_regress_subagent_handoff_v2.py` + `test_regress_agent_enter_subagent_session.py`）
  （2026-10-24 观测到 `tests/test_js_workflow_v2.py` 偶发红, 脚本自动重试 1 次即过）
  （runner 按文件计；旧的 "493 passed / 35 skipped" 是全量 pytest 口径，已过时）
- **2026-10-30 增至 488 files，2 个文件是并行工作线的预存红（非本轮引入，勿归因到当前改动）**：
  ① `tests/regress/test_regress_tui_scroll_mouse_fpsig.py` — `fleet_live._redraw()` 在 `mode=="chat"`（默认）
  时无条件走 `render_conversation`，测试里 `monkeypatch.setattr(fleet_view,"render",…)` 自然失效；
  ② `tests/v2/test_fleet_live_smoke.py::test_fleet_live_pty_smoke` — 同上一条链路。
  这两个文件属 `cli/fleet_live.py` / `fleet_view.py` / `fleet_state.py`（他人 dirty，+251 行），修它们会撞车。
- **2026-11-20 全套 740 files 跑出 13 个预存红（PLAN 模式轮次实测 + 15:33 全量实测，均非当日工作线引入，勿归因）**：
  ① `test_regress_codegraph_mcp_wrapper.py` — `.venv` 缺 `mcp` 包（ModuleNotFoundError at collection）；
  ② `test_regress_dag_dom_e2e.py` — 依赖 `~/Desktop/DAG协作状态机-动态演示v2.html`（ENOENT，桌面文件被移走）；
  ③ `test_regress_o1_o2_layering.py` — `core/.../orchestration/exec_context.py:303` 有 `from cli.colors import print_info`
     （他人 dirty 工作线引入的 core→cli 反向依赖，修它撞车）；
  ④ `test_regress_dag_sm_arbitration.py::test_unknown_node_no_throw` — DAG SM 新测试（untracked）对 `hook_arbitrated`
     未命中节点期望 False 实得 True（他人 DAG 状态机工作线）；
  ⑤ 8 个 switch/session/option 文件（`switch_shows_history` / `switch_shows_subagent_transcript` /
     `switch_tui_picker` / `switch_subcommand_args_via_real_parser` / `sessions_same_store_as_switch` /
     `iso_session_id_display` / `web_sessions_visible_in_cli` /
     `agent_options_other_and_multi::test_other_row_empty_enter_keeps_panel_open`）—
     conftest 生产目录写保护拦截 `~/.xiaolei/history/*.jsonl.idx`：
     会话索引（.idx）新特性在脏树上产生写生产目录行为，committed 测试未跟上 hermetic 改造（他人工作线）。
     **agent_options 隔离实验 (2026-11-20)**：把它 8 个 PLAN 改动文件 revert 到 HEAD 后该测试**仍然红**
     （状态栏快照缺「打字即其他」选项面板提示段，与 PLAN 无关）；基线 worktree（他人 dirty 文件 +
     无 PLAN 8 文件）跑 11 个红文件 = 17 失败，与主树完全同构 → 确认非 PLAN 引入。
  ⑥ `tests/v2/test_e2e_github_dataflow.py::test_c_continuation_session_completes` — 2026-11-20 15:33
     全量实测发现: 断言 `exit_reason` 期望 `data_reference_missing/middleware_kill_plan` 实得
     `missing_deliverable`（数据引用判定口径差异）。**在干净基线 worktree HEAD 7cfb3b49 上连续 3 次
     均失败 → 预存红，非任何当日工作线引入**；工作树单独跑反而通过 = 并行跑偶发。至此全量共
     13 个预存红（12 已知 + 此 1），交接的"继续执行弹窗+契约泄漏"工作线 5 `.py` + 2 守卫 0 命中、
     两守卫单独跑 18/18 全绿 → **无新增红，坐实**。
  跑全套前先用 `git status` 确认这些文件仍 dirty/untracked，避免把上述红算到自己头上。
- 改代码前先跑，必须有绿基线。跑不绿 → 先修环境，不要在红基线上叠加改动
- **真实 LLM 测试默认跳过**（`XIAOLEI_REAL_LLM=1` 才跑）— 无开关的"调真 LLM"测试曾导致套件挂死

## 回归守卫约定 (最重要的规则)

> 参考 hermes-agent：**修一个 bug 必须**同时在 `tests/regress/` 提交 1 个最小回归测试。
> 文件名：`test_regress_<来源编号或一句话>_<行为>.py`

- 修完 bug，测试**变绿**才允许 commit（TDD：先红后绿）
- commit 单一语义：`fix(x): <根因>` 与守卫测试同一 commit
- **永不删除回归测试**（代码语义变更时迁移并注明）
- 详细约定：`tests/regress/README.md`

示例（真实案例）:
```
2026-09-10 | shell_guard mv/cp 目标路径漏检 | tests/test_shell_guard_bounds.py::TestSensitivePaths
2026-09-10 | edit_file 精确匹配占位 | 不调 SmartEngine 9级匹配 | tests/test_edit_file.py
2026-09-10 | CircuitBreaker 缺 sync_* | context_compactor 调用崩溃 | tests/test_compaction_lifecycle.py
```

## 硬性约束

- **语法检查门禁**: 改 `.py` 后必须 `python -c "import ast; ast.parse(open(...).read())"`
- **不动 `.venv`/`data`**：清缓存只删 `__pycache__`/`.pyc`/`.pytest_cache`
- **绝对路径**: 用户态代码用 `os.path.expanduser("~/.xiaolei/...")`，测试必须用 `tmp_path` 或 `_hermetic_environment` 临时目录
- **禁止在测试中真实写生产目录** `~/.xiaolei/`（conftest 写保护会拦截）
- **禁止测试打非 localhost 外网**（conftest 网络守卫会拒绝，需 mock 或 `real_network` 标记）

## 小雷版 Agent 唯一正统网端（2026-11-24 用户拍板）

**唯一正统网页版：`http://127.0.0.1:8801/index-xlb.html`**（端口 8801，路径 `/index-xlb.html`）。

其他辅助页面（如 `http://127.0.0.1:8001/dag-monitor.html`）均**不认**，不是小雷版 Agent 的官方网页版。涉及"打开网页版/网端"时一律指此 URL。

## ReAct 核心机制备忘

- **轮次上限（2026-11-18 方案 A 后）**：由 `ctx.max_iterations` 驱动，**不是写死的 10**。
  - `RunContext.max_iterations` 默认 **50**（`middleware.py:44` 注释「10 → 50」）
  - project_analysis / report / code / game 任务再 `ctx.max_iterations = max(cur, 50)`（`react_core.py:4001/4007`）
  - **goal-round 续轮**：轮次耗尽时若续轮活着（产出型 + 无交付物 + 文本不算答案）继续跑，有界 `+ _GOAL_ROUND_MAX_EXTENSION(10)`（`react_core.py:153`，封顶防无限跑）
  - 唯一残留旧默认：`run_react` 快捷入口 `max_rounds=0` 回退 `_MAX_ROUNDS = 10`（`react_core.py:6653`）
  - 主循环条件（`react_core.py:7132`）：`ctx.react_depth < ctx.max_iterations or _goal_round_active(ctx)`
- **每轮步数上限：仍 15**。`max_steps = getattr(ctx, 'max_steps_per_round', _MAX_STEPS_PER_ROUND)`（`react_core.py:7134`），`max_steps_per_round` 钩子全仓无赋值点 → 恒 15。11-18「取消 15 步硬上限」= 宏观总预算 150 步 → 750 步放大，**单轮 15 步未动**。
- `react_depth` 只在**步骤循环结束后 +1**（不要在步骤循环内递增——0d9af24 引入过这个 bug）
- 每轮结构（现行）: `while (react_depth < ctx.max_iterations or goal_round_active) { while steps < 15 { LLM → tool → check } react_depth += 1 }`

## 关键架构入口

- `core/multi_agent_v2/agents/react_core.py` — ReAct 主循环
- `core/multi_agent_v2/tools/tool_registry.py` — 工具注册 + `_handle_edit_file`（**已是 SmartEditor 9级匹配**）
- `core/multi_agent_v2/tools/shell_guard.py` — shell 命令安全边界（请勿绕过）
- `core/multi_agent_v2/workflow/workflow_contract.py` — LLM 生成 workflow 的**唯一硬门禁**：产物文件名(.html/.md)必须含 agent label；结构/模板保持自由（2026-09-20 GitHub 任务事故后加的折中方案，勿改成强制模板）
- `core/memory/context_compactor.py` — 7 层压缩编排器（L0→L4 + 熔断）
- **刀5 哨兵已移除 (2026-11-13 用户拍板, 58ef4a58 现场)**：旧「探查无进展 → 强制收尾」
  （`_has_explore_no_progress` / `_force_write_if_explore_stalled`, ≥8 execute_shell 且
  0 写、全程累计）在**上下文压缩之后**误杀（agent 合法重查重读素材被连注 4 次强制
  收尾，把正在修题的 agent 按头停手）。压缩**不做成工具**（工具化「永远可能不
  触发」且破坏直接压缩的流畅），改为指令引导：`context_budget._set_replay_instructions`
  压缩后注入「压缩后行为规范」三条（不从头重做 / 重查重读素材是正常不是无进展 /
  无需向用户提及上下文被压缩过）— 对标 OpenCode 压缩后 checkpoint 引导（TS 版
  `packages/core/src/session/compaction.ts`: checkpoint 分节 + "Do not mention the
  summary process"）。tombstone 注释在 react_core 原刀5 位置，**旧的强制收尾措辞
  不许回来**；守卫 `tests/regress/test_regress_explore_no_progress_force_write.py`
  （已迁移为「刀5 移除 + 指令引导」4 例）。刀6（轮末有界 ≤2 次注入）保留未动。
- `core/memory/conversation_ledger.py` — 全量对话账本（append-only JSONL；**role=tool 行带 tool/tool_success/tool_args 元数据**，工具流水在此落账，翻"之前做了什么"靠它）
- `core/memory/task_continuation.py` — 跨会话续接数据层（`-c/--continue` + REPL 文本识别；**任一非完成类 exit_reason 都可续接**，完成类=plan_completed/completed_with_answer/deliverable_complete/agent_declared_complete；`<任务接续>` 块带"先 read_file / 只补抓缺的 / 不从头重做"硬约束）
- `core/multi_agent_v2/tools/tool_registry.py` 的 `_project_json_items` — fetch_url 对 JSON 数组响应（GitHub search 等）自动 top-N×紧凑字段投影，可选 `fields`/`per_page` 参数（2026-09-21 防 4k 截断残片）
- `core/multi_agent_v2/agents/react_core.py` 的 `_data_reference_gate` — 循环内数据 grounding 完成门：实抓到具体条目但交付物零引用 → 拒收 ✅（exit_reason=data_reference_missing，快照可 `-c` 续接）
- **验证器证据门（2026-10-24 基准实跑，`verify_claim.py` 单源）** — 判定只看本会话工具账本里的**验证器运行事实**（`verify.sh` / `pytest` / `npm test` / `make test` / `run_tests.sh` …）。① 最后一次验证器失败且失败后没改文件 → `update_goal(complete)` 直接驳回，完成门拦 2 次后 `exit_reason=verification_failed`；② 失败后又改了文件 → 只催一次重跑（`verification_stale`）；③ 交付物/答复声称“验证通过/测试通过/checks passed”但没有**改动之后**的通过记录、也没贴输出 → 收尾答复里的声称（hard）催 2 次后 `verification_claim_unbacked`；只有交付物正文这么写（soft，可能是转述需求）只轻推 1 次，再不改放行并打 `_verification_unverified_claim` 标记。输出里 `can't open file`/`pipeline crashed`/`Traceback` 等硬失败**压过退出码 0**（常见写法 `bash verify.sh; echo done` 退出码是 echo 的）；`N/M checks passed` 必须 `N==M`；`unknown` 不拦（宁缺勿误杀）。**验收口径：验证器通过且晚于最后一次写文件**，否则就是假完成。控制面工具 `update_goal`/`write_todos` **豁免 tool_executor 的连续失败降级**（`_NO_DEGRADE_TOOLS`）——它们的失败是系统拒绝而不是工具坏了，降成 execute_python 会把模型推去直接收尾、绕过本门。守卫 `tests/regress/test_regress_verifier_failed_blocks_complete.py`（25 例，含真实会话输出回放、“读 verify.sh 不算跑”的负向对照、控制面工具不降级）。
  - 背景：session 05127a28 跑 `verify.sh` 得到 `python3: can't open file '/app/pipeline.py'`，随后声明“验证通过”；复跑真实验证器 9/10。旧门只问“交付物读过/跑过吗”，跑过 `python3 pipeline.py` 就算验证过 → 验证器失败无人消费。
  - 满分对照样本：`/Users/Admin/Desktop/agent-benchmark-pipeline-repair/verify/reference/`（9/10 vs 10/10 + diff + 验证器输出）。
- `tests/conftest.py` — 测试封闭宇宙（凭据清空/生产目录写保护/外网阻断）

### 折叠器按任务边界分段 + 被拒验证动作豁免（2026-11-13 八数码/围棋现场）

> 用户拍板：会话 896351f8 同会话串了 01题(失败) → 八数码(成功) → 围棋(成功)，
> 翻库看着八数码"又失败了"、围棋"没问题"。实为**记录方式不同**造成的错觉：
> 旧 `turn_summary` 每次 save 重写整份 md，多任务摘要互相盖掉，八数码的"已交付 ✅"
> 被 01 的"未能完成"裹住；围棋是最后任务，`files_written`/`exit_reason` 全被它盖住。

- **折叠器按任务边界分段**（`core/multi_agent_v2/agents/turn_summary.py`）：
  - `save_turn_summary` 按 task 去重累加（json 存 `tasks` 列表，同 task 更新、异 task 新增段），
    不再覆盖。每段自带 `## 任务: <前 40 字>` 边界 + 状态（已完成/在途 + exit_reason + 摘要）。
  - `load_turn_summary` 有 `tasks` 键时**按段重渲染 body**（md 存的是落盘时刻快照，回放以
    json 的 tasks 为准）；无 `tasks` 键（旧数据/首 run）→ 回退 md body，**不破既有守卫**。
  - 守卫 `tests/regress/test_regress_turn_summary_task_boundaries.py`（5 例：多任务各段独立 /
    同任务更新不重复 / 旧数据回退 / 折叠块带任务边界头 / load 按 tasks 重渲染）。
- **被拒的只读验证动作不渲染成失败证据**（`core/multi_agent_v2/agents/verify_claim.py`）：
  - 八数码 seq 38 想跑 `node --check` 自检被用户拒（`permission_denied_by_user` 零副作用），
    旧 `verification_issue` 对 `unbacked_claim` 一律硬拦 → 八数码收尾看着像失败。
  - 新增 `has_denied_verification_action(ctx)`：识别本会话被拒的**只读验证动作**
    （`node/grep/wc/cat/python -c` 解析类 + 指向本会话交付物 basename，**不含** rm/mv/curl/
    重定向副作用）。命中时 `verification_issue` 的 `unbacked_claim` 路径**降级放行**（log 留痕），
    不催改、不渲染成红证据。**真验证器失败（failed/stale_failure）/ 交付物对不上（html_*）
    不豁免，照旧硬拦**（防误放）。
  - 副作用正则 `>\s`（重定向要 `>` 后跟空白才算）+ 不含 `\bwrite\b`（`index.html` 里常有
    "write" 字样会误杀 grep 自检）。
  - 守卫 `tests/regress/test_regress_denied_verification_action.py`（10 例：node/grep 被拒识别 /
    rm/curl 副作用不豁免 / 必须指向本会话交付物 / 对照无被拒照旧硬拦 / 真红不豁免）。
- 遗留：八数码/围棋两份 HTML 交付物都**没跑过运行时验证**（只有 `node --check` 语法 OK），
  用户要的是"能玩"——headless 浏览器加载断言 P1（类 6 注释里已记）。

## 全屏 TUI：固定输入框（2026-10-29，对标 OpenCode `internal/tui`）

- 布局：`cli/pt_app.py` 的 `PTInputSession(persistent=True)` → `Application(full_screen=True)`（alt screen），
  `HSplit([日志窗口(weight=1), 面板, 分隔线, 输入行, 状态栏(2行)])`。日志窗口用 `Window(..., height=Dimension(weight=1))`
  ——**不写 weight 会被当成"内容高度 1 行"，输入框就跑到屏幕顶上**（实测踩过）。
- 宿主循环：`cli/repl.py::_run_tui`。app 常驻，回车只把整行丢进 `asyncio.Queue`（**不退出 app**），
  REPL 在 app 里执行命令；`session.set_dispatch_task()` 登记当前 task，ctrl+c 打断的就是它。
- 输出接管：`cli/tui_bridge.py`（`activate()` 换 `sys.stdout/stderr` + `builtins.input`，
  并把 logging 的 `StreamHandler` 重绑到桥——handler 在构造时就抓住了旧 stderr，不重绑会写花 alt screen）。
  行缓冲语义：`\n` 落行、`\r` 原地重写（spinner / StreamView 活动线）、只保留 SGR、剥掉光标移动序列。
- 键盘：PgUp/PgDn/Home/End 滚日志（上翻时新行不顶跑视图）；`ask()` 用输入行做确认模态（`pt_confirm` 走它，
  不能再开第二个 PromptSession）；`curses_radiolist/single_select` 在 TUI 下改走 `curses_ui._tui_pick`
  → `session.pick_blocking()`（executor 线程阻塞等，UI 由事件循环线程画）；多选弹窗暂未支持。
- 回退：`XIAOLEI_TUI=0` → 老的内联 pt / Rich `input()` 路径。守卫
  `tests/regress/test_regress_tui_fixed_input.py`（布局顺序 + 真按键驱动 + 80×24 整屏渲染断言状态/输入钉底）。

### 底栏 chrome：分隔线 + 标题 + 两行状态栏（2026-10-29，对标 Claude Code / Codex）

画面（自下而上）：`状态栏 2 行（数据行 + 运行行）` → `> 输入行` → `─── 会话标题 ─` → 面板 → 日志区。

- 渲染件：`cli/tui_bridge.py::LinesControl`（按宽度渲染的只读控件）。**必须用这个而不是
  `FormattedTextControl`** —— 后者拿不到布局宽度，右对齐提示 / 贴边分隔线只能靠猜终端列数。
- 数据面：`cli/tui_chrome.py`。`ChromeCollector` 后台线程 0.5s 刷一次「模式 / 运行态」、3s 刷一次
  「模型 / Ctx / git 分支 / 改动数 / 标题」。**红线：渲染路径只读快照，绝不跑 subprocess 或读磁盘**
  （整屏重绘每次按键都发生）；采集线程只在内容变化时 `app.invalidate()`，空闲不空转刷屏。
- 内容：`Model: x │ Ctx: 12.3k │ ⎇ branch │ ±3`（缺哪段就不显示哪段）+ `▶▶ 模式 · 思考Xs·工具N次…`；
  空闲时全零段被裁掉只留「就绪」。右端提示（PgUp/PgDn · ctrl+k · ctrl+o）放不下就整段丢弃，不挤数据。
- 标题：`/title` 写的 `~/.xiaolei/sessions/<sid>.title` 优先，没有就取第一句用户输入截断。
- 提示符：`get_line_prefix` 画 `> `（确认态是 `? `），不是把提示符塞进 buffer。
- 配色串直接进 FormattedText 的 style 位，**必须带 `fg:` 前缀**（裸 `#rrggbb` 会被当 class 名静默不上色）。
- 测试注意: 整屏断言读 `app.renderer.last_rendered_screen`，**别回放 ANSI 字节** ——
  prompt_toolkit 用相对光标移动 + 关自动换行，回放器差一行就会把两帧叠一起（误报过）。

### spinner 不许画原始 `\r` 帧（2026-10-30 用户现场「输入框里怎么还在思考」）

- 症状：`⋮ Thinking…  35.5s  ·  esc to interrupt` 占着**输入行**（`> ` 提示符被顶掉）。
- 根因：`core/ui/spinner.py` 的帧是 `\r` + 80 空格原地重画 —— 没有固定输入框时代的做法。
  全屏 TUI 里它写的是"当前光标行"，而 prompt_toolkit 渲染后光标就在输入行 → 糊在输入框上；
  且与底栏的 `工具N次/成功a/失败b` 重复；`esc to interrupt` 在 TUI 里是**假键位**
  （esc 只关面板/退视角，真键是 ctrl+c）。状态行的 `思考Xs` 帮不上忙：它按轮末累加，
  等 LLM 期间恒为 0，被 `compact_runtime` 当全零段裁掉。
- 修法：stdout 带 `tui_bridge=True`（`cli.tui_bridge.TuiStream` 的鸭子类型标记，
  **core 不 import cli**）时跳过全部帧写屏；`_ACTIVE_COUNT` 照旧维护（`stream_view`
  靠它停写屏防撕裂）；**每帧重取 `sys.stdout`**（桥可能中途装上/卸下）。
  状态改由 `ChromeInfo.activity` 走底栏：`▶▶ think · ⏳ Thinking 4.2s · 工具5次 · …`
  （采集线程 0.5s 读纯内存 `core.ui.spinner.activity()`，思考中省掉矛盾的"就绪"）。
  执行中右端提示换成 `执行中 · ctrl+c 中断`。`XIAOLEI_SPINNER=0` 可全局关动画。
- 守卫：`tests/regress/test_regress_tui_spinner_status_bar.py`（13 例，含真 Application
  末 6 行断言：输入行仍是 `> `、状态行必须出现 ⏳、日志区永不出现 `esc to interrupt`）。

#### 派子代理不许卸掉 TUI 输出桥（2026-10-30 第二次现场：「派子代理时还是跑到输入行」）

- **根因在 `subagent/spawn.py` 的 stdout 栈**：子代理跑动期间为了攒输出，会把**全局
  `sys.stdout`** 换成 `io.StringIO()`（`_push_stdout`），跑完 `_pop_stdout` 恢复。
  旧实现"栈空恢复"写的是 `_orig_stdout` —— **模块 import 那一刻**的流，而 TUI 的
  `activate()` 是进程起来**之后**才装的 → 第一次 `task` 结束的一刻，`sys.stdout`
  从 `TuiStream` 变回裸终端，**桥被永久卸掉**。紧接着 spinner 每帧重取 `sys.stdout`
  就诚实地拿到裸终端，`\r` 帧写在终端"当前光标行" = 输入行，`> ` 被顶掉。
  另外同一根因还会让主代理 `print` 不进日志区、把子代理自己的 spinner 帧攒进它的
  输出缓冲（回放成 `[子代理] ⠿ Thinking…` 假正文）。
- **修法 A（根因）**：新增 `_stdout_base` —— 栈从空变非空时记住**那一刻**的流，
  栈回空恢复到它；`_orig_stdout` 降级为最后兜底；栈空恢复时若基流是裸终端但
  `cli.tui_bridge.is_active()` 为真则取桥（`sys.modules` 鸭子类型，不 import cli/）。
  token 精确配对的并发/嵌套语义不变（非 LIFO 先 pop 也不丢基流）。
- **修法 B（兜底）**：`core.ui.spinner._quiet_stream()` 加 `_tui_session_active()` ——
  **TUI 会话在跑时任何流都不许画 `\r` 帧**，状态只走底栏。哪个组件再把 stdout 换掉
  都糊不进输入行。
- 守卫：`tests/regress/test_regress_subagent_stdout_restore_keeps_tui_bridge.py`（9 例：
  桥必须恢复 / 攒输出不破 / 嵌套 / 并发非 LIFO / 第二轮新基流 / 裸终端也不写帧 /
  **反面对照**普通终端照旧有帧 / 子代理缓冲不收帧 / 真 `TuiStream` 端到端）。
  `tests/regress/test_regress_p2_audit_logging_caches.py::test_p2_4_stdout_token_stack`
  断言语义迁移（原 `sys.stdout is sp._orig_stdout` 正是在固化这个 bug，未删测试）。

### 滚轮 + 同步弹窗（2026-10-29 用户现场两个 bug）

- **滚轮绝不能落到 ↑/↓**：不打开鼠标上报时，终端 (macOS Terminal / iTerm) 会把滚轮翻译成
  ↑/↓ 转义序列，用户一滚就把历史输入翻出来。修法有两层，缺一层都不完整：
  ① `Application(mouse_support=True)`（仅全屏模式）→ 现代终端的滚轮变成 SGR 鼠标事件；
  ② `pt_app._install_mouse_scroll()` 接管**每个控件**的 `mouse_handler`（SGR 事件按光标所在格子
  派发，`LogControl` 自绘可视窗口不走 `Window.vertical_scroll`，默认滚轮对它是空操作），
  非滚轮事件一律交还原 handler（输入行点击定位光标不受影响）；
  ③ 老式终端发 `\x1b[62~` / `\x1b[63~` → 绑 `Keys.ScrollUp/ScrollDown` 到日志滚动
  （默认绑定会 feed 一个 ↑/↓）。**↑/↓ 真按键仍翻历史**，别误伤。
  代价：鼠标拖选文本要按住 Shift/Alt（与 Claude Code / OpenCode 同款取舍），要写进用户文档。
- **同步命令 handler 必须丢 worker 线程**：主 REPL 的 TUI 循环在事件循环线程里
  `await _dispatch(...)`，而命令处理器内部是同步写法的 curses 选择器 / `input()` ——
  在事件循环线程里只能二选一：阻塞（界面冻死）或降级成"/switch 弹窗不受支持"（用户现场）。
  `cli.tui_bridge.maybe_offload(fn)` 在「TUI + 事件循环线程」时 `await asyncio.to_thread(fn)`，
  弹窗于是走 `pick_blocking()` / `blocking_input()`（阻塞的是 worker 线程），UI 由事件循环线程画。
  接线点：`enhanced_cli.handle_command`（主 handler 表 + 插件子命令）、`repl._dispatch` 的
  `/patches` `/restore`。**新增同步 handler 不用改它，新增"直接 await 同步函数"的路径要记得包一层。**
- 聊天模式 (`chat_handler._chat_mode_loop`) 的 `get_chat_input()` 同理：TUI 下改
  `await session.next_line()`，否则 `/chat` 一进去就冻界面。
- `pick_blocking` / `blocking_input` 都是**有界等待**（0.5s 轮询 `_closed`），app 关掉后返回取消值 /
  抛 `EOFError`，不会把 worker 线程焊死。
- **多选弹窗 + async handler 里的选择器（2026-11-02 用户现场：`/plugin` 报"多选弹窗暂未支持"、
  `/mcp` 报"交互弹窗不受支持"）**：
  ① `curses_checklist` 以前**没有** TUI 替身，直接打印"暂未支持"并把原选择返回（用户看到"未做改动"）。
  现在走 `PTInputSession.pick_multi_blocking()` + `_tui_pick_multi()`：面板行画 `[✓]/[ ]`，
  **SPACE 勾选 / ENTER 保存 / ESC 取消（回原选择）**，勾选状态在 `_pick_chosen`（纯内存）。
  ② `maybe_offload(fn)` 只把**调用**丢线程 —— `async def` handler 的**协程体仍在事件循环线程里跑**，
  所以它内部直接调的同步选择器照样被拒。红线：**async 函数里开同步弹窗/同步 input() 必须
  `await maybe_offload(lambda: ...)`**。已接线的点：`popups.select_option`（澄清/权限/orchestrate）、
  `mcp_picker.run_mcp_tui`（一级+二级）、`task_handler.handle_plugin`（多选）、
  `handle_model add`（`_launch_add_provider` 的连续 input）、`chat_handler` 的 4 处
  `_console.input`/`input`。新加的 async 入口照此办理，别再让 `_tui_pick` 打"不受支持"。
  守卫 `tests/regress/test_regress_tui_multiselect_pickers.py`（11 例：真按键 SPACE 勾选/ENTER 保存/
  ESC 回原选择 + 单选语义不变 + 四个 async 调用点确实落到 worker 线程 + 旧提示语不许回来）。
- 回车后必须 `input_buffer.reset()`，**不能只写 `.text = ""`**：`reset()` 才会把刚提交的命令
  重新挂回 `_working_lines`，否则 ↑ 只能翻到"启动时那批"旧历史，本会话敲的命令永远翻不出来。
- `/clear` 在 TUI 下要直接 `log_buffer.clear()`：`print("\033c")` 会被日志桥当控制序列剥掉，
  用户敲了像没反应（`utility_handler.handle_clear` 已分流）。
- 回退开关 `XIAOLEI_TUI_MOUSE=0`：不开鼠标上报（换来正常拖选文本，代价是滚轮退化）。

### 看子代理：ctrl+f 智能体面板（2026-10-29 补）

- 键位（全屏模式，输入行空闲时）：`ctrl+f` 开/关 → `tab`/`←→` 切区（主代理 / 子代理 / 编排 DAG）
  → `↑↓` 选卡 → `⏎` **看**（只看窗口，2026-10-30 起与"切会话"解耦，见下节；ENTER 也不再是"展开"）→ `空格` 展开该卡工具流水
  → `ESC` 收起。面板开着时状态栏右端显示这套键位。
- **空参打开走 `_fleet_default_area()`**：有子代理卡直落子代理区；只有编排伪 sid 卡（`orch:*`，还没起跑）
  落编排区；否则主代理区。口径与执行期覆盖层 `fleet_live._default_area` 一致 —— 新增入口别写死 `"main"`。
  守卫样例用进程级单例 bus 时**必须先 `bus.reset()`**，否则前一个用例的卡片串场。
- **实时刷新靠轮询指纹，不订阅 bus**：`AgentEventBus.reset()` 会 `_subs.clear()`（events.py 契约），
  而每个新会话开头都会 reset —— 启动时订阅好的回调跑到一半静默失效，面板又变回"按键才刷新"。
  `_fleet_watch_loop`（`run_persistent` 起、`close`/退出停）每 0.3s 比一次
  `_fleet_fingerprint()`（`agents()` + `stats()` + 最近一条事件，全公共 API），变了才
  `_render_fleet_panel()` + `_sync_panel_height()`。指纹**故意不含 `think_s`**，否则思考时每 0.3s 重绘一次。
- 未经按键的重渲染只能发生在事件循环线程（bus 非线程安全），所以这是 asyncio 任务不是线程。

### 执行期看见子代理：活块 + 聚焦窗口（2026-10-30 用户拍板）

> 用户原话：「执行过程中如果是子代理进的话，就有一个 TUI 的块，你点进去可以自动跳到子代理的那个运行窗口。」
> 硬红线（用户批准时唯一强调的）：**不能阻塞 TUI** —— 渲染路径只读内存快照，不查库/不读盘/不跑子进程/不加线程。

- **「看」与「切」是两条路，别合并**：
  - 切 = `/agent enter <sid>` → `_submit_line()` → `asyncio.Queue`，**要排队到本轮结束**（执行期按了像没反应）；
  - 看 = 直接换 `LogControl.buffer`，纯显示层，执行期随时可开。
  - 路由在 `pt_app._fleet_enter`：**`⏎` 永远 = 看**（2026-10-30 第二次修，不再看 `_dispatch_running()`）——
    旧判据「执行期走看 / 空闲走切」导致**空闲态按 ⏎ 走 `/agent enter` → 排队 → 切 session → 弹出旧 fleet_live
    对话视图**（用户截图：⏎ 进去看到「按智能体分段」，还以为是新窗口没生效）。非 sub 区按 `⏎` = 本地
    `jump_area("main")`，同样不排队。「切」只走底栏 `⛨ sub` 的 `/agent enter` 通道。
  - 可行前提：`repl._run_tui` 把 app 与 dispatch 拆成两个 task —— 事件循环活着，只有**命令**排队。
- **活块（`tui_bridge`）**：子代理起跑打成 4 行圆角块，块内那行（`读 x.py · 2/15 · 31s`）原地刷新。
  `strip_control()` 会剥掉所有光标移动序列 → 已落定行无法 ANSI 重画，所以 `LogBuffer` 的行
  **存 `LiveRef` 引用而不是字符串**，渲染时向 provider 现算。哨兵是 PUA `\ue000XLB<sid>:<row>\ue001`，
  只在 `live_blocks_on()`（TUI 激活）时输出；`raw_line()`/`text()` 保证不泄漏。
  provider 注销前 `freeze_refs()` 把所有块**冻结在终值**（不是起跑那一刻）。
- **鼠标点块进窗口（2026-10-30 补，用户「那个方块还是点不动」）**：块顶提示已改为 `点击/⏎ 查看`。
  链路：`LogControl.mouse_handler`（只认 MOUSE_UP/MOUSE_DOWN）→ 回调 `pt_app._on_block_click` →
  `_enter_view_focus`（同一套显示层，不入队不切 session）。
  - **行号 → sid 必须用渲染期快照**（`LogBuffer.sids_for_range`）：缓冲是 `deque(maxlen=3000)`，
    左端溢出会让行号整体漂移 —— 点击时现查会指到隔壁（点到别的块 / 点到普通行）。`create_content`
    每帧把可视区 sid 拍进 `_click_sids`，与本次渲染同一份 `start/count`，天然免疫溢出。
  - prompt_toolkit 的 `Window` 包装器已把屏幕坐标换算成**控件内行号**（`containers.py` 的 `yx_to_rowcol`），
    所以 handler 只看 `event.position.y`；非块行返回 `NotImplemented`，不影响其它交互。
  - 接线点是 `pt_app._install_mouse_scroll`（与滚轮同一个鼠标通道）；`XIAOLEI_TUI_MOUSE=0` 时点击也一并关掉。
- **块并发上限 3**（`stream_view._box_slots_left`）：第 4 个起降级为一行标题 + 活动线 `| +N`，不静默丢弃。
  短名取 `_task_slice()`（任务切片），不是 profile 名。
- **`print_block` 遇 spinner busy 要整块进 `_deferred`**：不能逐行走 `_emit_settled`，否则块面被别的落定行撕散。
- **聚焦窗口（`cli/focus_view.py`）**：`focus_lines()` / `focus_title()` / `agent_name()` / `focus_fingerprint()`
  全是纯函数，只吃 `bus.agents()` + `bus.drain_recent()`；工具 start/end 按工具名配成 `✓ 1.1s` 一行。
- **刷新靠已有 0.3s 轮询**：`_fleet_watch_loop` 门槛从「面板开着」扩成「面板 **or** 聚焦窗口」。
  指纹 = `focus_view.focus_fingerprint()`（state/phase/rounds/last_ts/success）—— `events._merge` 对**每个事件**
  都刷 `last_ts`，所以"有没有新事件"已含在指纹里，**不需要再数行数**；没变直接 return，不重排不刷屏。
- **ESC 两段式**：先退聚焦窗口（显示层），再退子会话。聚焦期间主时间线照常写，`esc` 回来一行不丢。
  `ctrl+f` 开着窗口时先回主时间线；`set_dispatch_task`（新命令开始）自动退聚焦 —— 否则输出被窗口挡住。
- 底栏 `ChromeInfo.view`（青蓝 `C_VIEW`）与 `focus`（紫，= 已切进子会话）是两件事，别混用。
- 守卫 `tests/regress/test_regress_subagent_view_focus.py`（14 例：⏎ 分流 / esc 两段式 / 窗口活性 + 空闲不重排 /
  活块原地刷新 + 冻结终值 + 哨兵不泄漏 / 块位有界 + `+N` / 渲染路径不 open 不 subprocess / bus 挂了不抛）
  + `tests/regress/test_regress_block_click_focus.py`（11 例：快照映射 / 点块任意行 / 普通行不抢 /
  deque 溢出后不漂移 / 上翻后 y 对齐 / pt_app 接线不入队 / **真 SGR 点击端到端**）。
  迁移 2 处（语义换防，测试未删）：`test_regress_stream_view_timeline.py::test_foreground_park_and_background_settled`
  （起跑从"整行标题"变"块 + 已起跑标记"）、`test_regress_agent_enter_live_follow.py::test_fleet_enter_submits_agent_enter`
  （⏎ 从不排队变成"必须进聚焦窗口且不入队"；同批 `test_regress_fleet_state_unify.py`、`tests/v2/test_fleet_view.py`
  三处断言同步迁移，测试 session 一律 `persistent=True` —— 非 persistent 没有 `_log_control`，聚焦窗口建不起来）。
- 遗留：`/agent peek <sid>` 未接聚焦、
  `fleet_view.py:657/937` 与 `fleet_live.py:49` 仍写 "ENTER 展开"（并行线文件，未动）。

## 子代理「接入」：认知交接块 + 切入子会话（2026-10-29 用户拍板）

> 用户原话批评：「读什么做什么很复杂，而且读不全……要么失败一次重新派，要么拿到东西了自己又重新读一遍。
> 处理得太简单了，它简简单单就是它执行的什么步骤而已。我们要的是它能够像主代理一样，一接入对话的那种。」

**P0 认知交接块（`spawn.py`）**
- `task()` 返回 dict 新增结构化字段 `state / session_id / did_read / did_write / handoff` —— **XML 只是渲染层**，
  格式化器怎么截都不丢钥匙（12:21 事故里 543 字符 dict 连 session_id 都没了）。
- `handoff` = `{known: 已确认结论, open: 未竟, next: 建议下一步}`：`_llm_handoff_v2` 浓缩优先，
  拿不到 LLM 走 `_mechanical_handoff_v2`（零臆测，**永不把 success 翻 True**）。
- 门控 `XIAOLEI_HANDOFF_MODE=auto(默认)/full/off`（off = 回滚老行为）。
- 失败分支注入消费规则：「先基于 known 干活，open 按 next 补做；冲突才定点复核，
  **禁止从头重读 did_read 清单，也禁止原样重派**」。
- **`tool_evaluator._structured_task_footer`**：失败正文走「头 70% + 尾 20%」截断，认知块在 XML 中段会被吃掉
  → 结构化字段单独成段**在截断之后**追加。这是同一坑的第二道防线，别合并回正文。

**P1 切入子会话（`/agent enter` / `/agent exit` / `/switch <子代理id>`）**
- 数据面**本来就有**：子会话是 `sessions` 表普通节点（`parent_id`）、72 条流水在 `messages` 表。
  所以实现只复用 `/switch` 通道（`_switch_to` → `SessionHandler.handle_switch`），**不要新建一套切换逻辑**。
- `cli.subagent_focus` = 内存标记（`{session_id, parent, state, task}`）：`/agent enter` 设、
  任何 `/switch` 先清（切到挂了父指针的会话再自动设回去）、`/agent exit` 清并回 parent。
- 底栏 `cli/tui_chrome.py`：`ChromeInfo.focus` → 状态栏第一行最前 `⛨ sub 1b31047c · error`，标题行同款。
  **采集只读 `cli.subagent_focus` 内存属性**（每 tick 跑），不查库、不跑子进程。
- 续跑的执行期反馈（spinner / 耗时 / 工具流水 / 活动线 / 429 降噪）零开发 —— 走的还是
  `react_core` + `chat_handler._fleet_live_guard` 同一条链路。
- 守卫：`tests/regress/test_regress_subagent_handoff_v2.py`（7 例）+
  `tests/regress/test_regress_agent_enter_subagent_session.py`（7 例，含「/switch 子代理 id 自动进视角」）。
- 遗留：ctrl+f 面板「选中 + Enter 直接切入」未接线；切入后工具面用主代理集合（用户要的就是这个）。

## 插件系统（单一系统，2026-10-02 旧系统退役 Step 3-D 删码后）

| | 新 `core/plugin_registry.py` (PluginManager) |
|---|---|
| 管的目录 | **唯一来源** `~/.xiaolei/plugins/`（user 通道；含 skill / mcp / 模型提供商 / tool / memory / cli 六面）。仓库 `plugins/` **已退役**（2026-11-10 用户拍板：`~/.xiaolei/plugins` 是唯一插件来源），`_BUNDLED_PLUGINS_DIR` 属性与 bundled 通道保留在代码里但目录不存在 → `discover()` 直接跳过。pip entry-point 通道当前死代码（P2） |
| 管什么 | 用户扩展槽：`register(ctx)` 窄接口 6 可插拔面（tool/mcp/skill/llm/memory/cli）；内置件（MCP/349 专家/video_generation）已迁为插件 |
| 启动时调用 | `system_init` / `cli` 都调 `core/plugin_registry.boot_plugin_layer()`（P0① 接线；内部 activate_all + 门控 + 并入 V2） |

启动序：① `boot_plugin_layer()` 通电全部扩展（新系统 activate_all + 门控 + 并入 V2）→ ② `connect_all_plugin_mcp()` 连插件 MCP。
**删除面（2026-10-02 Step 3-D 删码）**：`core/plugin_loader.py` + `plugin/` 旧目录（除 `skill_loader` 独立机制）+ `boot_plugin_layer` B 路径 + `system_init` 旧 `load_plugins` 调用 + `watcher_setup.get_plugin_loader` 依赖（改 `discover(force=True)`）+ `TestLegacyAutoLoad` 测试。`XIAOLEI_LEGACY_PLUGIN` 回滚开关随删码失效，回滚靠 git。
**工具冲突注意**：插件工具撞**内置**工具名会被拒绝覆盖 + WARNING（P0② 修复），撞其它插件保留 later-wins + WARNING。写新插件工具前先查内置工具名。

- **llm 面桥接 (2026-09-23)**: 插件 `ctx.register_llm_provider()` 的档案经 `boot_plugin_layer` 末尾的 `_bridge_llm_profiles()` 映射成 `ProviderProfile` 注册进 `core/engine/provider_registry`（守卫 `tests/regress/test_regress_plugin_llm_bridge.py`）。语义：与内置档案同名 → 拒绝覆盖 + WARNING（同 P0② 工具面内置保护）；`model_keyword` 留空 → 不劫持模型名关键字路由，仅显式 provider 配置可达，fallback 链按注册序排在内置之后。memory 面仍预留（后期接 goal_store）。
- **用户插件目录懒解析 (2026-09-23)**: `_USER_PLUGINS_DIR = None` 哨兵，`discover()` 调用时 `data_path("plugins")` 解析（**勿改回 import 期固化** — 收集期提前 import 会固化到真实家目录，守卫 `tests/regress/test_regress_plugin_user_dir_lazy_resolve.py`）；`boot_plugin_layer` 先 `discover(force=True)` 重扫（通电=重扫, 防单例 stale 缓存漏掉新插件）。
- **MCP 同名去重 (2026-10-02, 退役方案 Step 0)**: `mcp_client.connect_server` 同名 server 已配置时先清理旧连接 (stdio 子进程 + http 连接) 再写新配置，打 WARNING 保证新配置生效。守卫 `tests/regress/test_regress_mcp_same_name_dedup.py`。
- **agency-agents 逻辑抽离 (2026-10-02, 退役方案 Step 1)**: `plugin/agency_agents` 的 Python 注册逻辑已抽至 `core/skills/agency_agents_register.py`，新 bundled 插件 `plugins/agency_agents/` 壳调它。注册路径 = `GuidanceSkill → get_skill_registry()`，**不走** `register_skill_provider` (SKILL.md 语义不等价，会断供)。旧 `plugin/github_mcp/` 目录已删，新 `plugins/github_mcp/` token 门控 + Step 0 去重守卫兜底。守卫 `tests/regress/test_regress_legacy_plugin_equivalence.py` (旧/新双路专家计数 + 样例命中)。
- **23 个测试 MCP 迁入 (2026-10-02, 退役方案 Step 1)**: `config/mcp_servers.yml` 经 `plugins/test_mcp_servers/` bundled 插件 register(ctx) 读 yml 循环 register_mcp_server，yml 保留作数据源 (不改 yml 本身)。remotion 子插件同样迁入 `plugins/remotion/`，video_generation 走 register_tool。

- **心跳判定"限流排队"还是"真挂了" + FIFO 队列 + 主代理优先（2026-10-20 晚，用户拍板 3 分钟窗口）**：`core/engine/provider_health.py`（新模块，与并行会话的 `provider_inflight` 在飞闸叠加，互不依赖）。
  - **心跳**：`log_llm_call` 是所有出口（主/子代理/记忆/总结/`chat_stream_compat`）的唯一落点 → 在它里按 **provider 分桶**记"最近一次真成功"。连续失败但窗口内**有任何成功** → 队列在走，照常退避重试；窗口内**零成功** → `queue_stalled`，跳过退避直接故障转移，并打一句准话（"Agnes 在限流：已连续 3.3 分钟没有一次成功 → 正在换可用模型"）；慢性停电（成功只在窗口之后零星出现）只算续命，`XIAOLEI_PROVIDER_STALL_CAP`（默认 600s）绝对上限兜底。**恢复判定靠 `_last_fail`：只有">= 一个窗口没再失败"才算真恢复**，否则零星成功会把硬上限永久架空（守卫 `test_trickle_success_cannot_reset_absolute_cap`）。
  - **必须按 provider 分桶，不能全局一盏灯**：实测 DeepSeek 402 欠费时成功空档 3288s，同期 Agnes 成功 702 次，全局灯会被 Agnes 永久点亮。
  - **FIFO 队列**：`provider_queue_slot()` 用 `threading.Lock` + heap（`(-priority, ticket)`）+ `asyncio.sleep` 轮询，**不用模块级 `asyncio.Queue`/`Semaphore`**（绑 loop，第二次 `asyncio.run` 直接 RuntimeError）。同 provider 先来后到、`CancelledError` 时**摘票**（否则幽灵请求还会发出去烧额度）、超 patience（默认 90s）**fail-open 不占槽**、**重入保护记的是"持槽的那个 Task"而不是布尔值**（ContextVar 会被 `create_task` 复制，布尔值会让父任务持槽时新建的子任务整条绕过队列）。接线点：`chat`/`chat_structured`（backend）、`chat_stream`/`chat_structured_stream`（router，槽位占到流读完）。
  - **主代理优先**：`provider_health.MAIN_PRIORITY=10 / SUBAGENT_PRIORITY=0`，角色走 ContextVar；标记点只有一处 —— `subagent/cancel_registry.register_session()`（只有子代理登记，主代理不走这条路），所以子代理任务里所有 LLM 调用自动降级，主代理的请求能插到前面。
  - env：`XIAOLEI_PROVIDER_QUEUE`（默认 2，0=关；**`XIAOLEI_TEST_MODE=1` 时默认关**，显式设值优先）、`XIAOLEI_PROVIDER_HEARTBEAT_WINDOW`（180）、`XIAOLEI_PROVIDER_STALL_CAP`（600）、`XIAOLEI_PROVIDER_QUEUE_PATIENCE`（90）。
  - 守卫：`tests/regress/test_regress_provider_heartbeat_stall.py` + `test_regress_provider_fifo_queue.py`。
- **429 退避后必须真重试（2026-10-20 晚，用户现场“执行到一半就失败”的根因）**：`_chat_impl` / `chat_structured_stream` 的 429 分支旧实现是 `await _429_sleep(_bk)` 然后掉到函数尾部 `[LLM_MOCK]` —— **日志写着“退避 4.6s 后重试”，实际睡完就放弃**；上层 `_await_llm_recovery` 只能整轮重来（再撞一次 429）。现改为退避后**自递归重试**（`XIAOLEI_429_RETRY_MAX` 默认 2，0=回滚老行为），重试不重复领 rate_limiter 令牌（`_skip_rate_limit`，否则同一段限流会被等两遍）；单次退避 > `XIAOLEI_429_RETRY_MAX_BACKOFF`（默认 20s）就不再链内等（交给上层，别让人干等一分钟）。两条路径（非流式 + 流式）一起修 —— 旧代码两条都睡完就放弃。守卫 `tests/regress/test_regress_429_backoff_actually_retries.py`（6 例：真重试/开关回滚/上限封顶/不重复领令牌/流式同修/长退避不干等）；旧守卫 `test_429_moving_keeps_backoff` 的“只睡 1 次”断言其实固化了这个 bug，已改为“必须真的重试”。
- **MCP 启动噪音不刷终端（2026-10-20 晚，用户要求）**：一进 CLI 会滚 6 行 `MCP 服务器 '…' 已配置/连接, 先断后连…` / `MCP 工具 read_file … 丢弃…` —— 这些是运行状态不是异常。`cli/logging_system.py` 给**控制台** handler 挂 `_McpBootNoiseFilter`（只过滤这两类前缀），**文件日志照旧**（排查可查），同名去重守卫断言的 WARNING 也不受影响。连接情况改为敲 `/mcp` 看：`/mcp list` 三段展示 ✅已连接 / ⏸已配置未连接 / 📦可快速连接，并带 connect/disconnect 用法。
- **`/plugin` 面板三层（2026-11-08 建，2026-11-11 恢复）**：用户要求「仿 Claude Code 一模一样的界面」。
  - `cli/plugin_panel_view.py` = `CCStylePluginPanel` provider（纯逻辑，零 IO / 零 subprocess）：六 tab
    `Plugins/Discover/Installed/Marketplaces/Errors/Stats`、横向 tab 条（`cc_tab_active` 反色框）、
    `N mod active · names` 副行、`○ Search...` 行、`ALL N · 类别 n` 过滤行、两行条目
    （`○/★ name · 类别 · 官方` + 缩进灰描述）、`↓ more below`、斜体脚注、Discover 详情视图。
    行形状允许 **裸 `(style, text)` 二元组**（`pt_app._panel_formatted_text` 负责归一化，
    `to_formatted_text` 本身不吃裸 tuple —— 直接喂会 ValueError 把 TUI 打死）。
  - `cli/pt_app.py` = 通道：`custom_panel_blocking`（worker 线程有界等）+ `_open_custom`/`_custom_key`/
    `_close_custom`；按键绑定注册在通用面板导航**之后**（prompt_toolkit 取 `matches[-1]` = 最晚注册者胜出）；
    搜索词 = 输入行文本（`on_text_changed` 同步）。
  - `cli/plugin_picker.py` = 数据 + 路由：`_panel_state()` 快照（entries/enabled/caps/errors/stats/
    discover/sources，pm 挂了 errors/stats 空、面板照开）→ `_plugin_panel_tui()`（有活会话走 provider，
    无会话返 None）→ `_plugin_panel()` 回落 `_panel_curses`（curses 逐屏五 tab）/ `_panel_text`（非 TTY）。
    **回滚开关 `XIAOLEI_PLUGIN_PANEL=flat`** → 老扁平多选 picker（`cmd_toggle`）。
  - 命令面板**一次回车就执行**：`_panel_select` 里 `typed.split()[0] in self._commands` → 直接
    `_submit_line(typed)` + 清输入行；半截命令才回填 `cmd + " "`（旧语义"只回填"会让用户以为没反应）。
  - 守卫：`test_regress_plugin_panel_cc_style.py`(28) + `test_regress_plugin_panel_tabs.py`(20) +
    `test_regress_plugin_panel_render_and_single_enter.py`(17) + `test_regress_plugin_picker_capabilities.py`(12)。
  - **教训**：这三层里有 untracked 新文件（`plugin_panel_view.py`）+ 并行热点文件，11-08 建完后
    **`plugin_picker.py` 的路由层没 commit，11-10 被覆盖回 HEAD** → 面板退回老扁平清单，且 git 对象里
    救不回（无 dangling blob / 无分支 / 无 stash）。**动这三个文件必须当天 commit，untracked 也要 `git add`。**

## JS 编排（`/orchestrate`）超时容错：failover + 429 冷却 + stallMs 看门狗（2026-11-02，分支 `fix/wf-js-orch-timeout-retry` 未合并）

对齐 Claude Code workflow 容错语义，治「大任务写不完被固定墙砍死」（现场：国际象棋 run `1793592360`
`chess_rules` 持续写 38min `chess_rules.js`，被 600s/1200s 固定 `wait_for(timeout)` 砍死整条 DAG 失败）：

- **failover 3 次 + 撞墙 ×2**（`c022846a`）：`XIAOLEI_AGENT_FAILOVER_MAX` 默认 1→3；重派墙每次 ×2，
  封顶 600s。旧默认 1 次在 429 退避窗口（4.4s/12s/42s/…）内重派整条 DAG 全灭。
- **429 冷却暂停**（`a11f452d`）：`_429_pause_seconds()` 读 `llm_backend.global_429_cooldown_until()`，
  failover 前等冷却走完（`XIAOLEI_AGENT_429_PAUSE_CAP` 默认 90s），不在冷却窗口内盲目重派。
- **stallMs 看门狗**（`53f6d7b2`，本轮核心）：`orchestrator._stall_watchdog_wait` 不再用固定
  `wait_for(timeout)` 当「执行总时长」砍死持续产出但没跑完的大任务，改成轮询
  `agent.last_activity_ref[0]`（`WorkAgent.execute` 起跑置 `time.monotonic()`，`react_core._touch_agent_activity`
  在 LLM 成功回复 / 工具批成功时同步刷），只有「连续 N 秒无任何产出」才判挂死。
  - `XIAOLEI_AGENT_STALL_MS` 默认 900s（15min 无产出判挂死）；`<=0` 关闭 stall 看门狗，退化回旧固定墙（回滚路径）。
  - `XIAOLEI_AGENT_STALL_MS_CAP` 默认 3600s（绝对总时长上限，单一来源，**不与 timeout 取 min** ——
    实测 `min(timeout, cap)` 会让 `timeout=2s` 把 60s 的 cap 架空）；`<=0` 关闭绝对上限。
  - agent 挂在 `ctx._chain._agent`（`run_react` 入口 `chain.bind_agent(agent)`），不是 `ctx.agent`；
    `_touch_agent_activity` 从 `ctx._chain._agent` 取 ref。
  - 旧测试 fixture（fake agent 没挂 ref）设 `XIAOLEI_AGENT_STALL_MS=0` 走回滚路径，旧断言语义不变。
  - 守卫：`tests/regress/test_regress_orchestrator_failover_max_default.py`（含 4 个 stall 用例：
    续命 / 真 idle 判死 / 绝对上限砍墙 / 关闭回滚路径）；端到端驱动真实 `_agent_pool` 验证
    （持续产出 12s > 固定墙 5s 应续命 / 产出 1s 后停住应 ~5s 判挂死）均 PASS。

关键文件：`core/multi_agent_v2/orchestration/orchestrator.py`（`_stall_watchdog_wait` + `agent_stall_ms/cap`）
+ `core/multi_agent_v2/agents/base/work_agent.py`（`last_activity_ref` / `touch_activity()`）
+ `core/multi_agent_v2/agents/react_core.py`（`_touch_agent_activity` 两个接入点 ~L3759 / ~L4216）。

分支未合并 main；等用户确认后走合并流程。执行报告：`Hermes执行记录/2026-11-02-JS编排超时stallMs看门狗与429退避对齐.md`。

### `~` 被换成「工作目录」导致契约判缺（2026-11-02，第三个现场 bug）

用户现场：`chess_architext` 节点明明写成功（5188 字符），DAG 报
`Error: 缺少必需文件: /Users/Admin/Desktop/chess_game/chess_architext.md` → 整条 DAG failed。

- **根因不是契约，是工具层的路径幻觉**：prompt 写 `~/Desktop/chess_game/chess_architext.md`，
  LLM 看到系统提示里的工作目录后把 `~` 换成 cwd → `write_file(path="<repo>/Desktop/...")`，
  文件老实写进了**仓库里的 Desktop/**，契约按 `~/Desktop/...` 查自然不存在。
  全库工具流水 `<cwd>/Desktop` 命中 **15 处**（write_file/edit_file/read_file 都有，最早 10-25），是系统性问题。
- **修法**：`tool_registry._remap_workspace_desktop_path()` —— `<cwd>/Desktop/...`（含小写 `desktop/`）
  且 cwd ≠ 家目录 → 重映射回 `~/Desktop/...`，接线 write_file / edit_file / read_file（新「情况 C」，
  与既有「情况 A `/home/<u>/Desktop`」「情况 B `/Users/<错用户名>/Desktop`」同类）。**只认 Desktop 这一层**，
  其它 cwd 目录不猜（宁可报错，不把用户真想写进仓库的路径偷偷搬走）。
- **契约层只补一处归一**：`_required_file_present` 比 required(已 expanduser) 与 written(可能原样带 `~`)
  前先做同样展开。**没放宽**：「含 `/` 的明确路径写到别处」照旧判缺（曾试过按 basename 兜底，
  会把"真写错地方"也放过，还推翻既有守卫 `test_explicit_path_written_elsewhere_still_missing` → 已否决）。
- 守卫：`tests/regress/test_regress_tilde_path_rewritten_to_cwd_desktop.py`（10 例：重映射单元 /
  小写 desktop / 非 Desktop 目录不动 / 幂等 / cwd==home 不改写 / write_file 端到端不污染仓库 /
  read_file 上下游一致 / edit_file 同修 / 契约 `~` 归一 / 明确路径写到别处仍判缺）。
- 遗留：仓库里已被写脏的 `Desktop/chess_game/`、`desktop/`、`desktop_target.json` 是历次幻觉产物（未清理）。

### cli.py 实跑暴露的 6 个新问题（2026-11-02/03，`/orchestrate 2` 真实跑完后的结果审查）+ 第 7 个（复跑验证时暴露）

同一分支追加，全修 6 项：

1. **交付物自测跑红仍判成功**（最严重）：任务明确要 `__main__` 自测、写好了 .py，
   但没跑过 / 跑出 AssertionError，节点 `status=done`、DAG `success=True`。
   修法：`verify_claim.selftest_issue()`（类 4）—— 任务含 自测/自检/可运行 +
   write_file 过带 `__main__` 守卫的 .py + 没有「最后一次写之后」的成功运行
   （Traceback/AssertionError 即便工具层 success=True 也判失败）→
   `selftest_not_run / selftest_failed / selftest_stale`，完成门
   `exit_reason=verification_selftest_failed`。**改动之后有通过的验证器记录时放行**
   （防误杀）。守卫 `tests/regress/test_regress_deliverable_selftest_gate.py`（12 例）。
2. **`/orchestrate 2`（串行流水线）生成并行脚本**：prompt 里无条件注入的
   「禁止串行」硬规则推翻了 ② 模板。修法：`chat_handler` 模块级
   `_pattern_order_rule_rule()` + `_compose_workflow_prompt()` 单一来源——
   ②/⑥/⑦（或模板含 串行/迭代/→验证）→「有数据依赖的步骤必须串行」，其余保持并行规则。
   守卫 `tests/regress/test_regress_orchestrate_serial_pattern_rule.py`（6 例）。
3. **timeout 毫秒/秒混用**：LLM 写 `timeout: 120000`（≈33h 形同虚设）。
   修法：`js_workflow._normalize_agent_timeout()` —— `>=10000` 且 `%1000==0` 判毫秒
   除以 1000（合法 `3600s` 不受影响），再接下限钳制；`XIAOLEI_WF_TIMEOUT_MS=0` 回滚。
   单节点 + `batch_agents` 两条路径统一走 `_apply_agent_timeout`。
   守卫 `tests/regress/test_regress_workflow_timeout_ms_autodetect.py`（6 例）。
4. **桌面污染**：一次编排 3 个节点各覆盖写一次 `~/Desktop/v2_result.txt`
   （还盖掉主会话上一次结果）。修法：新模块 `orchestration/exec_context.py`
   （ContextVar `exec_source`，asyncio 任务树继承、嵌套互不污染），
   `orchestrator._execute_agent` 整段包在 `with exec_source("workflow")`；
   `react_core._save_final_answer_to_desktop()`（抽出的唯一落盘点，P0-1.C 拒收防线保留，
   `desktop_dir` 可注入测试）遇 workflow 节点直接跳过。
   守卫 `tests/regress/test_regress_workflow_node_no_desktop_result.py`（6 例）。
5. **429 尽头日志自相矛盾**（「LLM API 不可用，连续失败=0 backend=Agnes(可用后端: Agnes)」）：
   修法：`llm_backend._unavailable_log_line(was_429, ...)` 单一来源——429 路径说
   「本轮被限流放弃：…429 退避与故障转移已用尽（429 连击=N）」，非 429 保持旧文案
   （旧守卫依赖它）。守卫 `tests/regress/test_regress_429_exhausted_log_message.py`（3 例）。
6. **「执行报告已打开」路径断行**：重定向时 rich 80 列折行把路径甩到下一行。
   修法：`cli/colors.print_success_nowrap()`（`soft_wrap=True`），报告行改走它。
   守卫 `tests/regress/test_regress_exec_report_path_nowrap.py`（3 例）。

遗留：历史 run 快照里的毫秒写法下次执行才生效；⑩ 游戏 pattern 未单独验证串行/并行分流。

### 第 7 个（复跑验证时暴露）：契约把「跑自己写的脚本自测」判成「必须跑 pytest」

`/orchestrate 2` 复跑（run `1793667199`）`sort_py` 节点：任务原文「包含 `__main__` 自测入口，
**运行 python postfix_orch2_sort.py 时自动执行测试**」，节点写了脚本并真跑了
`python3 /Users/Admin/Desktop/postfix_orch2/postfix_orch2_sort.py`（「全部 9 组自测用例通过 ✅」，
退出码 0），仍被 `completion_contract` 判「尚未运行任务要求的测试: **pytest**」→ 节点 failed、DAG failed。

- **根因**：`completion_contract._TEST_RUNNER` 只认 pytest/unittest/npm test 这类**框架**命令，
  `python3 xxx.py` 匹配不上 → 落到通用兜底 `(?:运行|执行|跑|run)[^。\n]{0,6}(?:测试|tests?)`，
  被句中「执行测试」四字命中，硬塞一个任务压根没要求的 `pytest`。**两个门口径打架**：
  自测门（`verify_claim.selftest_issue`，第 1 项）认「跑过脚本」，契约门认「跑过 pytest」。
- **修法**（`_extract_selftest_script_commands()`，纯函数）：祈使动词（运行/执行/跑/run）
  + `.py` 目标，或反引号里 `python3 xxx.py`，且命令前后 60 字内有 自测/自检/self-test/测试/验收/验证
  → 提取成必需命令（**走 `if not cmds` 之前**，提取到具体脚本就不落通用 pytest；显式 pytest 语句照旧并存）。
  `_test_family` 新增 `py-script` 族，`_command_matches_required` 按 **basename** 比对
  （任务写 `~/Desktop/x/a.py`、实际跑 `/Users/.../x/a.py` 认同一份）。
  保守不误伤：`运行 python app.py 启动服务`（无测试语义）、`如需自测，可尝试运行 python3 util.py`
  （可选）、过去时上报都不提取。
- 守卫 `tests/regress/test_regress_contract_selftest_script_not_pytest.py`（10 例）。

### 第 8 个（同批复跑暴露）：上游「📋 其他 Agent 已有成果」冒充本节点任务要求

run `1793680085` 的 `sortpy_code` 节点：`task.description` 末尾被 `work_agent.execute` 的
SharedBus 工作记忆追加了**上一个节点（notes）的成果摘要**（「使用说明（运行 `postfix_orch3_sort.py`）…
交付物已通过系统验证」），契约把摘要里的「运行 + .py + 验证」当成**本节点**的测试要求，
判定「尚未运行任务要求的测试: postfix_orch3_sort.py」—— 而本节点写的是 `sortpy_code.py` 且真跑过。

- **根因**：脚手架注入已有三类剥离（回放块 / 续接元数据 / `<workflow_context>`），
  SharedBus 成果块（`\n\n📋 其他 Agent 已有成果:\n  └─ …`，永远追加在末尾、无闭合标记）是**漏网的第四个源**。
- **修法**：`completion_contract.strip_agent_scaffold()` 单一入口（四个源一起剥）；
  `_SHARED_BUS_BLOCK_RE` 从「📋 其他 Agent 已有成果[:：]」切到文末；
  契约两个提取函数 + `verify_claim.selftest_issue` 的任务正文都走它。
  **判定一律用剥过的正文，别直接读 `ctx.task_description`。**
- 守卫 `tests/regress/test_regress_contract_ignores_shared_bus_summary.py`（7 例）。
- 遗留：注入块本身没删（LLM 需要它），所以 `_classification_task` 的
  「产出型/分析型」分类仍可能被上游摘要里的 交付/文件 字样带偏 —— 下一轮再看。

### 第 9 个（同一跑暴露）：写意图在路径**之后**（「请在 <path> 创建…」）漏提必需文件

run `1793680849` 的 `notes_md` 节点：任务「请在文件 `~/Desktop/postfix_orch4/postfix_orch4_notes.md`
**创建** Markdown 笔记」，节点 `status=done`、DAG `success=True`，而目标目录里**只有 .py** ——
笔记被写进仓库根目录（`write_file` 的 path 把 `~/Desktop/postfix_orch4/` 整段丢了）。

- **根因**：`extract_expected_write_paths` 只认「写意图 **+** 路径」这一个顺序（写入 X / 创建 X）；
  「在 X 创建」整条漏掉 → 必需文件为空 → 完成门 no-op（假成功）。
- **修法**：规则 2b「路径 + 近邻写意图」—— 路径后只放行 `路径下|路径|文件|目录下|处`
  连接词再要求写意图。`读取 /tmp/in.md 并生成摘要`（输入文件）、过去时「已创建 …」、
  可选「如需，可在 … 写入」都不提取。
- 守卫 `tests/regress/test_regress_contract_write_intent_after_path.py`（8 例）。
- 顺带：这一条正好兜住「路径幻觉把 `~/Desktop/<dir>/` 丢了」——目标路径含 `/` 时
  `_required_file_present` 是严格判定，写到别处必判缺。


## 工具超时语义：超时是「上限」不是「预期耗时」（2026-11-15 P0 工具层）

> 用户现场：「默认 120 秒……执行超时然后就判定任务错误，他没有看执行进度就判失败，确实离谱。」
> 真机例证：会话 `e50497a8` 的 `npx skills find` 首次从 npm 拉包，模型填 60s，到点被杀 → 结论「本地执行超时了」。

- **单一来源** `core/multi_agent_v2/tools/timeout_policy.py`：
  `tool_timeout_cap()`（env `XIAOLEI_TOOL_TIMEOUT_MAX` 默认 **600s**，`<=0` 不封顶）、
  `clamp_command_timeout()`（缺失/非法落默认 **120s** 再钳上限）、
  `executor_guard_timeout()`（`execute_shell`/`execute_python` 外层 = 预算 **+15s**）。
- **三处旧硬伤已拆**：schema 文案「默认30，最大60」→「上限，非预期耗时…放心给大」；
  沙盒 `ResourceLimits(timeout=min(timeout,60))` → 原值；本地 `communicate()` → 流式
  `_run_local_shell`（边跑边收，到点 `killpg` 杀进程组后把已产出读干净）。
  **沙盒执行器同病**（`core/tools/sandbox_executor.py`）：旧 `communicate()` 超时丢字节，
  真机实测 stdout 为空 → 同样改流式 `_pump`（真沙盒用例：`echo A; sleep 5` + timeout=1 必须留下 A）。
- **超时 ≠ 失败**：沙盒/本地两条超时路径统一「⏱️ 预算到点…不是命令本身失败」+ 保留超时前
  全部输出（>3000 字符落档给 `read_file` 路径）+ `metadata {"exit":124,"timed_out":True}`
  + 下一步「加大 timeout 重发 / 拆段」。对齐 Hermes `tools/environments/base.py`
  （124 + 部分输出 + `hermes_timed_out`）与 `tools/terminal_tool.py` schema（"set it generously"）。
- **双层墙**：`tool_executor` 外层改用 `executor_guard_timeout` —— 与 handler 同值时外层先到点，
  部分输出拿不到。`_tool_timeout_max()` 只留兼容壳，别再写第二份 env 解析。
- **流式收集两条红线**（`_drain_stream`）：① 非 bytes 块立刻收手（`if not chunk` 判不住真值非 bytes，
  `bytearray.extend(MagicMock)` 静默空迭代 → 死循环，实测 34GB）；② 单流保留上限 `8 MiB`，
  超上限继续读但不再累积（不堵子进程管道）。
- 守卫 `tests/regress/test_regress_command_timeout_is_upper_bound.py`（30 例，含 2 个真沙盒超时用例）+
  迁移 3 个既有测试（`fact_receipts` / `permission_wait_not_tool_timeout` / `tests/v2/test_tool_execution.py`
  的假进程改流式 `read()`，用例未删）。
- 遗留：`execute_python` local 是进程内 `exec()` 无超时（进程内真死循环仍拦不住）。
  P1/P2 已在同日补齐，见下节。

## 超时语义 P1/P2：子代理按进度判生死 + 编排结局分级消费 timed_out（2026-11-15）

> 承接上一节。P0 只修了「工具层把超时说成失败」，但两处更上游的判死逻辑还在按总时长砍：
> ① 子代理 900s 硬墙（**哪怕它一直在写文件**）；② 编排层看不到 `timed_out`，节点被砍只落成
> 泛泛的 error/no_progress，重派指令是「把交付物写完」→ 模型换写法重做，撞同一堵墙。

### P1 子代理：`spawn.py` 的固定墙 → 进度看门狗（对齐 Hermes 450s/1200s）

- 旧：`asyncio.wait_for(run_react_guarded(...), timeout=_SUBAGENT_TIMEOUT)`。
- 新：`_wait_subagent_liveness()` 三态（`ok` / `stall` / `cap`），轮询**两个**外部时间戳：
  - `activity_ref[0]`：`_touch_agent_activity` 每次产出都刷（LLM 成功回复 / 工具批成功 /
    工具批起跑 / mailbox 到达 / LLM 恢复等待）；
  - `busy_ref[0]`：工具批在飞（起跑置时间戳、批结束置 0）→ 切到**更宽的窗口**
    （工具自己可能跑满 600s 预算，450s 空闲窗会误杀）。
- 三个 env（单一来源在 `spawn.py`）：
  `XIAOLEI_SUBAGENT_STALL_MS`（默认 **450s**，`<=0` 回滚旧固定墙）、
  `XIAOLEI_SUBAGENT_TOOL_STALL_MS`（默认 **1200s**）、
  `XIAOLEI_SUBAGENT_STALL_MS_CAP`（默认 **3600s** 绝对上限，`<=0` 不封顶）。
- `timeout` 参数（`task`/`orchestrate` 传的）语义降级为**软预算**：只喂 ReAct 的
  「60% 时强推先写交付物」提示，**不再砍人**。判死文案如实说是「连续无产出」还是「撞绝对上限」。
- `activity_ref`/`busy_ref` 走 `run_react(activity_ref=, busy_ref=)` → `ctx._activity_ref` /
  `ctx._busy_ref`；`_touch_agent_activity` 是唯一刷新点（4 处裸 `ctx._last_activity_ts = ...`
  已收编成调它，否则看门狗看不到产出）。
- **外层兜底绳不许变成新的固定墙**（同一轮的收尾，`tool_executor._subagent_outer_guard`）：
  `task`/`orchestrate` 的 `timeout` 现在是软预算，而工具执行器外层还有一堵
  `await_excluding_human_wait(..., timeout=模型填的值)`（且被 `XIAOLEI_TOOL_TIMEOUT_MAX`
  钳到 600s）。P1 上线后内层不再到点 → **外层 600s 先到点**，报「工具 task 执行超时」，
  等于换个位置重犯旧 bug。改法：`spawn._subagent_wall_cap()`（进度模式 = STALL_MS_CAP
  3600s；回滚模式 = 旧 `_SUBAGENT_TIMEOUT`）+ `tool_executor._subagent_outer_guard(tool)`：
  `task = wall_cap + 2×MARGIN`、`orchestrate = wall_cap×4 + 2×MARGIN`（多波），外层取
  `max(模型值, 该值)`。`TOOL_TIMEOUTS["task"/"orchestrate"]`（模型漏填时的默认）不变，
  仍是单一来源推导。
- **真机对照**（同一条命令 `sleep 25; echo PROGRESS_DONE`，`timeout=20`）：
  进度模式 **93.9s 正常完成 success=True**；`XIAOLEI_SUBAGENT_STALL_MS=0` 回滚路径
  **21.1s 被杀（state=error, "子代理执行超时 (20s)"）** —— 就是旧行为。
- 守卫 `tests/regress/test_regress_subagent_progress_not_wall.py`（10 例：三态 / 持续产出续命 /
  真空闲判死 / 在飞宽窗 / 绝对上限 / 端到端活着 vs 回滚被砍 / 文案 / ref 接线）+
  迁移 1 个既有守卫（`test_regress_subagent_cold_start_fixes` 与 `subagent_idle_timeout`
  的源码结构断言，语义换防，用例未删）。

### P2 编排：`timed_out` → `exit_reason="tool_timeout"` 定向重派

- 判据单一来源 `timeout_policy.is_timeout_result(result, tool=...)`：认
  `metadata.timed_out`（标准位）；文本兜底**只在** `SELF_BOUNDED_TOOLS`
  （`execute_shell`/`execute_python`）并且只看**前 300 字符**。
  **踩过的坑**：`write_file` 的返回里带「写入内容摘要」（`content[:500]+content[-300:]`），
  文件正文写了「预算到点」→ 旧文本兜底把 write_file 也记成超时（真机真跑暴露）。
- `react_core` 工具结果循环里记账 `ctx._tool_timeouts`，出口 `_collect_output_evidence`
  透传 `tool_timeouts`（WorkAgent metadata 白名单同批放行）。
- `orchestrator._tool_timeout_gate()`：节点失败 + 有 tool_timeouts + 死因属「泛泛失败」
  （`_FLIPPABLE_BY_TOOL_TIMEOUT`）→ 翻成 `tool_timeout`；**success 不动**（命令超时但活干完了），
  验证类/LLM 类死因不覆盖（它们有更精确的重派指令）。env `XIAOLEI_AGENT_TOOL_TIMEOUT_GATE=0` 关。
- `tool_timeout` ∈ `_CONTRACT_FAILOVER_REASONS` → 定向重派一次，指令是
  **「把同一条命令的 timeout 加大（≤600s）重发 / 拆段，不要换写法重做、不要因为超时就判失败」**；
  三分诊断归「静默类」并提示调大工具 timeout。
- 子代理交接：`<partial>` 加 `tool_timeouts=N次预算到点 (命令…) → 重发时加大 timeout`，
  主代理据此「加大 timeout 重派」而不是从头重做。
- 守卫 `tests/regress/test_regress_orchestrator_tool_timeout_outcome.py`（20 例：判据含
  write_file 误判对照 / 出口证据 / 翻判与不误翻 / 回滚 / 重派指令 / 三分诊断 / XML 渲染）。
- 真机：真模型跑 `execute_shell sleep 8` timeout=1 → 出口 `tool_timeouts` 只有那一条
  `execute_shell`（无 write_file 假阳性），`_tool_timeout_gate` 翻成 `tool_timeout`。

## Shell 超时自动转后台 + wait_shell（2026-12-20 P0，对齐 CC auto-background，分支 `feat/shell-timeout-auto-background`）

> 承接上节 2026-11-15 P0/P1/P2。调研（CC 2.1.346 逆向，见 Hermes 执行记录
> `2026-12-20-ClaudeCode超时机制逆向调研`）钉出最大差距：CC 的 shell 超时**不杀进程**，
> 转后台继续跑（~2h 硬顶、完成自动发事件、输出流落 spill 文件、模型用 wait 类工具拉取、
> 不鼓励轮询）。本机 P0 补的就是这一层。

- **单一来源 `core/multi_agent_v2/tools/background_shell.py`**（新模块）：
  - `bg_on_timeout_enabled()`：env `XIAOLEI_SHELL_BG_ON_TIMEOUT` **默认 on**；
    `0/off/false/no`（大小写不敏感）= 回滚旧「到点杀进程树」行为。
  - `bg_cap_seconds()`：env `XIAOLEI_SHELL_BG_CAP` 默认 **7200s**（≈CC「about 2 hours」）；
    **负值归一 0 = 不设顶**（仅调试）。cap 快照在 `spawn_detached` 时落进记录。
  - `spawn_detached(command, session_id)`：Popen `stdout=stderr=fout`（合并流写 spill 文件，
    与终端语义一致）+ `start_new_session=True`；**返回内部记录**（含 `proc`/`fout` 私有位），
    唯一调用方 `_run_local_shell_detached` 靠 `rec["proc"].wait(timeout)` 等。公开读面
    （`status/wait/list_tasks/cancel`）才走 `_public` 剥句柄。
  - `ensure_reaper()`：**进程级 daemon 线程**（0.5s 一拍，`poll()` 收终态 + 硬顶杀 `killpg`
    + 泄漏 LRU 淘汰 `_MAX_RECORDS=32`）。不依赖 asyncio loop——子代理 loop 拆掉后 cap 与
    收尾仍生效（外层兜底绳独立于内层事件循环，同 spawn.py 判死绳结构）。
    **cap 判定挂单调钟 `started_mono`（`time.monotonic()`），不挂 wall `started_at`**——
    机器睡眠/时钟跳变不失真（对齐 CC「时钟跳变识别」；旧 bug 就是 monotonic 减 wall 永远为负）。
  - 完成/被停 → `_emit_bg_event`（best-effort，吞异常）：`EventKind.TOOL_END` +
    `auto_backgrounded=True` + `state/exit_code/spill/command`，session_id 缺省 "main"。
- **接线 `core/multi_agent_v2/tools/tool_registry.py`**：
  - `_run_local_shell` 签名扩成返回 5 元组 `(proc, out_b, err_b, timed_out, rec_or_None)`；
    `detach_on_timeout=True` 走 `_run_local_shell_detached`（预算内完成→回读 spill 当输出、
    `rec` 收尾由 reaper 管；到点**不杀**，`_timed_out=True` + `rec`）。
  - `_execute_shell_body` 本地分支：`_timed_out and _bg_rec is not None` → 新 metadata
    `{"exit":124,"mode":"local","timed_out":True,"auto_backgrounded":True,"background_task":<id>,"spill":<path>}`
    + 文案「已自动转入后台…不要重发原命令（重发=双开同一份活）…wait_shell(task_id=…)」。
    `rec is None`（回滚路径）→ 旧 `_local_timeout_text`（「进程树已终止」）原样保留。
  - **新工具 `wait_shell`**（`_handle_wait_shell`）：全可选参数（`task_id`/`timeout`/`cancel`，
    `required:[]`）。无 task_id → 列 running 任务；`cancel=true` → 杀进程组；否则有界等待
    （handler 内钳 `timeout` 到 `max(0,min(int,120))`）。三态文案 running/done/killed_cap。
    **killed_cap 文案刻意不用「预算到点/执行超时（」原句**——防 `is_timeout_result` 文本兜底
    把 wait_shell 结果误标成工具层超时事实（守卫 `test_cap_kills_task` 专钉 `not is_timeout_result`）。
  - `execute_shell` description 追加 auto-background 提示（`XIAOLEI_SHELL_BG_ON_TIMEOUT=0` 可回滚）。
  - **沙盒路径不波及**：`_handle_execute_shell` mode=sandbox 保持旧 TIMEOUT 语义（P0 只改 local）。
- **`timeout_policy.SELF_BOUNDED_TOOLS`** 加 `wait_shell`（外层 guard +15s 一档，文本兜底只看
  前 300 字符）；**`tool_executor.TOOL_TIMEOUTS["wait_shell"]=20`**（≤20 判快控类：模型漏填
  timeout 落默认不烧轮次）。
- **守卫**：新 `tests/regress/test_regress_shell_timeout_auto_background.py`（27 例：env 矩阵 /
  超时转后台+wait 收 done / 快速命令内联不谎报 / 回滚杀行为 / 列表 / cancel / 硬顶 killed_cap /
  完成事件上总线 / 结构接线 / 沙盒不波及）。旧 `tests/regress/test_regress_command_timeout_is_upper_bound.py`
  迁移 3 例走回滚路径（`_run` 显式 `XIAOLEI_SHELL_BG_ON_TIMEOUT=0`，docstring 注明 2026-12-20 换防，用例未删）。
- **遗留**：P1/P2 差距项未做（CC 前台 sleep 封锁 + Monitor/until-loop、LLM 首字节/idle 看门狗
  + 流→非流回退 + 429 retry watchdog、MCP idle 超时、子代理 maxTurns 而非墙钟）；
  沙盒路径未转后台。~~编排 P2 `tool_timeout` 门尚未消费 `auto_backgrounded`~~ → 已补，见下节；
  ~~`execute_python` local 进程内 `exec()` 仍无超时~~ → 已补，见下节。

### P2 尾巴：`tool_timeout` 消费 auto_backgrounded + execute_python 无会话超时洞（2026-12-20 同分支第二批）

- **事实透传链**：`react_core` 工具结果循环记 `ctx._tool_timeouts` 时，超时结果若带
  `metadata.auto_backgrounded` → 条目加 `background_task`/`spill` 钥匙 → 出口
  `_collect_output_evidence` 原样透传（`tool_timeouts` 白名单放行）→ 子代理
  `spawn.py` 的 `_brief`（metadata 摘要）+ `<partial>` 渲染器 + 编排
  `orchestrator._tool_timeout_gate` 各自消费。
- **重派指令双轨**：`_RETRY_DIRECTIVES["tool_timeout"]` 基础文案只说「加大 timeout 重发」；
  `_with_retry_directive` 扫 `ar.metadata["tool_timeouts"]` 里的 bg 条目 → 动态拼
  「【已自动转后台的命令 — 别重发，用 wait_shell 拉（进程还在跑）】」块（task_id/spill/
  wait_shell 行 + 「加大 timeout 只针对普通超时」消歧尾注）。**静态文案里不许出现
  「已自动转后台的命令」整句**（守卫 `test_plain_directive_has_no_bg_block` 就钉这个：
  普通超时不许谎报 bg 块）。`_tool_timeout_gate` 的 diagnostic/日志同步分两轨
  （「转后台 N 条 → wait_shell 拉 / 普通超时加大 timeout 重派」）。
- **execute_python 无会话也走内核**（`tool_registry._handle_execute_python`）：
  `if _sk.kernel_enabled() and _sid` → `if _sk.kernel_enabled()`——无 `_session_id` 时
  内核 `run(code, "", timeout)` 走一次性无状态 ns（语义不变）但多一道 `join(timeout)`
  + exit=124 硬顶。旧洞：无会话退进程内 `exec()` 无超时，真死循环拦不住
  （2026-11-15 P0 节遗留项）。旧路径只剩 `XIAOLEI_PYTHON_KERNEL=0` 回滚。
  守卫 `test_regress_execute_python_persistent_kernel.py::test_local_no_session_id_timeout_returns_124`。
- **对账结论（差距项其实已覆盖，勿重做）**：子代理 maxTurns = `_MAX_SUBAGENT_ROUNDS=50`
  + P1 进度看门狗（超 CC maxTurns 口径）；MCP idle = 30s readline + `process_timeout=60`
  + `wait_for` 锁。真未做只剩：LLM 首字节/idle 看门狗（深层 LLM 层，高风险，留 P1）、
  沙盒 auto-background（需 adopt-PID reaper + 常驻管道→spill 泵，留 P2 规格）、
  CC 前台 sleep 封锁（已被 P0 auto-background 覆盖大半）。
- **e2e 实证（2026-12-20，>120s 长命令）**：400×(0.3s sleep+34KB) ≈130s/13MB 命令走
  local+timeout=120 → 恰 120.0s 自动转后台（`shbg_*`）→ `wait_shell` 收 `done`；
  spill 磁盘 13,654,811B（完整）而 `read_spill` 回读截到 8,388,608（8MiB 上限）；
  `XIAOLEI_SHELL_BG_CAP=20` 场景 reaper 单调钟 20.6s 判 `killed_cap`，零孤儿。

## 节点静默待机架与质检回炉自修（2026-11-20 用户拍板，分支 `fix/standby-rack-selfrepair`）

> 用户原话：「任务结束过后才能死……平常状态不死，就是静默等待。万一质检发现问题，
> 直接告诉他问题是什么，然后让他自己去修。」方案见
> `Hermes执行记录/2026-11-20-节点Agent静默待机与质检判词自修方案.md`（T5 四洞 + L0–L3 分层）。

- **T5 四洞（2026-11-20 全部补上）**：① 门控默认 `on`（`XIAOLEI_AGENT_STANDBY` 只认
  on/1/true/yes；`auto`/`0`/`off` 一律关 = 回滚旧行为「用完即弃」）；
  ② 准入收窄成**成功才上 + 可回炉失败**（`_standby_release_decided(success, exit_reason)`
  两参；单参向后兼容——旧失败仍不进架）；③ `claim_standby` 原是全仓零调用点的**孤儿架**
  → 由 `repair_peer` 接生产调用点（结构守卫钉死）；④ 旧 TTL 600s 短于 DAG 墙钟，
  节点活活等到过期被 gc → TTL 默认改 3600s 且**降级为内存泄漏上限**（真正判死点是
  run 结束 + 宽限，见下）。
- **run 边界（动作 2，判死点）**：`AgentPool._run_depth` + `on_run_start()` /
  `on_run_end()`。唯一接线点 = `ClaudeCodeWorkflow.run` 包装器（实现改名 `_run_impl`，
  嵌套 `workflow()` 调 `self.run` 走同一实例 → 深度 +1/-1 安全）。**run 内**
  （depth>0）`gc_standby()` 直接返回 0（TTL 免疫，在架节点随便活）；
  顶层 run 结束（depth 归 0）时所有**有限 TTL** 条目被标成
  `expires_at = now + XIAOLEI_AGENT_STANDBY_RUN_GRACE`（默认 300s）——
  这就是「任务结束过后才能死」；inf 条目（TTL<=0 调试「永不过期」）跳过不标；
  grace<=0 直接标 now 并立即 gc。`_STANDBY_MAX=32` 溢出淘汰仍走旧回收（内存上限，
  不是判死点）。
- **可回炉集合**：`_REWORK_STANDBY_REASONS = frozenset({"quality_check_failed"})`。
  真机命中后按需扩充（user_aborted / no_progress / llm_error / agent_timeout 都不在
  集合里——它们上不了架，照旧 reset 回池）。
- **L1 原地自修（动作 3）**：`_failover_retry` 闭包里（`pool_agent` 作用域内，
  `pool_agent.agent_id = agent_id` 已同步）：`_inplace = _reason_is_contract and
  ar.exit_reason in _REWORK_STANDBY_REASONS` → 重派**不换实例**（不 reset、不造新
  ex_sid），prompt 走 `_with_retry_directive(task.description, ar)`（判词经 diagnostic
  的「质检未通过: {判词}」实体带过去），重试 finally `if _inplace: pass`——
  **外层 finally 按最终 ar 决策上不上架**。门控无关（run 内行为；门控只决定 run 后
  在架存活）。「他记得」的诚实边界：节点 agent `is_subagent=False` → C4
  `_maybe_restore_memory_block` 会话账本按**同 ex_sid** 恢复 + 判词进 prompt +
  交付物事实，不是常驻 LLM 对话。
- **L2 唤醒回炉（动作 4）**：`orchestrator.repair_peer(sid, verdict, task_description,
  timeout, label)` —— `claim_standby(sid)` 拿回同一实例（不在架 → None，调用方退路，
  **不自动开新会话**）；prompt = 原任务[:1500] + 「【质检回炉指令】…问题是: {verdict[:500]}…
  不要从头重做原任务、不要重读全部文件；基于你本会话（同 session 账本）已完成的成果，
  针对判词指出的问题实质修改交付物/正文」。三条路径（正常 / wait_for 超时 →
  agent_timeout / 异常 → llm_error）**收敛成同一收尾决策**——claim 已弹出条目，
  任何路径提前 return 都会把实例弄丢（孤儿）；且**不许手动 reset 后再
  `pool.release(agent)`**（release 内部自带 reset = 双重 reset），其它失败直接
  `pool.release` 让它内部 reset。`sweep_run_end_qc_nodes(nodes, timeout)`：
  上限 `XIAOLEI_REPAIR_MAX_ROUNDS`（默认 6，0=关），判词剥「质检未通过:」前缀，
  结果 outcome ∈ repaired/still_failed/no_rack/no_sid/error，进
  `wr.metadata["qc_run_end_repair"]`，**不改已定格 DAG 结果**。接线 =
  `run_claude_workflow` 顶层（`runtime.run` 之后、`persist_workflow_run` 之前，
  快照能带上回炉结果；嵌套 run 共享同一 `_qc_failed_nodes`，只在顶层扫一遍）。
  记录器在 `js_workflow` 两处（单 agent 分支 + batch 分支）：`success=False` +
  `exit_reason=="quality_check_failed"` + 有 agent_id 才进 `_qc_failed_nodes`。
- **P0/P1 前置（同批已交付）**：P0 = 质检判词进 `ctx.forced_instructions`
  （`react_core._audit_answer_quality`，下一轮 LLM 前必见）；P1 =
  `quality_check_failed` 进 `_CONTRACT_FAILOVER_REASONS`（11 项）+
  `classify_failure` 映射 + `_RETRY_DIRECTIVES` 判词重派指令（依赖第三期③
  classify_failure 块，提交时作为标记依赖一并带上）。
- **env 速查**：`XIAOLEI_AGENT_STANDBY`（默认 on；0/off/auto=关，回滚）/
  `XIAOLEI_AGENT_STANDBY_TTL`（3600，泄漏上限；<=0=inf 永不过期，仅调试）/
  `XIAOLEI_AGENT_STANDBY_RUN_GRACE`（300，run 后宽限；<=0=run 末即收）/
  `XIAOLEI_REPAIR_MAX_ROUNDS`（6，回炉上限；0=关）。
- **守卫**：新 4 文件——`test_regress_standby_admits_reworkable_fail.py`（12 例：门控默认
  on + 关法 + REWORK 集合 + 准入决策矩阵）/ `test_regress_standby_run_end_grace_reap.py`
  （14 例：grace env + run 深度 + run 内 gc 免疫 + run 末标宽限 + 嵌套 + grace 0 即收 +
  run 内 claim 免疫 + 包装器接线源码守卫）/ `test_regress_quality_fail_inplace_selfrepair.py`
  （4 例：QC fail 原地续跑同一实例 + 判词进二 prompt + 门控关仍原地 + 非 REWORK 对照换
  实例 + 源码结构守卫）/ `test_regress_rack_wake_repair_peer.py`（13 例：唤醒同实例 +
  判词实体 + 三种结局收尾 + 不在架 None + 超时 agent_timeout 不外抛 + sweep 五例 +
  孤儿架结构守卫 + 顶层接线）。迁移 3 文件（语义换防，用例未删）：
  `test_regress_agent_standby_no_reset.py`（15 例，默认 on 口径翻转）/
  `test_regress_roster_injection.py`（comm hints 门控）/
  `test_regress_orchestrator_agent_timeout_failover.py`（外层 finally 默认上架）。

## 子代理超时 / 递归（P0③ / P1③ 修复备忘）

- `core/multi_agent_v2/agents/subagent/spawn.py`：`_SUBAGENT_TIMEOUT`(**900s**) 自 2026-11-15 起
  只是**软预算**（喂 60% 收尾提示），判死由 `_wait_subagent_liveness` 按进度决定（见上节）；
  外层 tool_handler 跟随 `_SUBAGENT_TIMEOUT + _SUBAGENT_TIMEOUT_MARGIN`(60s)，**两层语义对齐**，
  复杂任务由 `task`/`orchestrate` 工具 `timeout` 字段传参覆盖（勿在两层各自硬编码）。
- executor 兜底绳（P0③ 收尾）：`tool_executor.TOOL_TIMEOUTS["task"/"orchestrate"]` 从单一来源推导 = 内层+2×MARGIN(420s)，只防 handler 挂死，正常路径结构化超时错误先返回——**勿再改回裸字面量**。
- 子代理递归：`spawn_subagent`/`task` 的 `allow_recursion` 参数（默认 False，**会话级**），**不再读** 进程级 env `XIAOLEI_ALLOW_SUBAGENT_RECURSION`。子代理内未显式授权时 task/orchestrate 进 disallowed。
- **持续操控工具（方案①③④⑤⑥⑦ 全落地, 2026-10-03）**: 主代理侧 6 工具（对齐 codex multi_agents_v2）——`task`(单个派, 前台/后台) / `orchestrate`(DAG 并行) / `followup_task`(插话追加) / `list_agents`(点名看 phase/mailbox) / **`wait_agent`(等任意后台子代理 mailbox 有更新, 到点只回摘要)** / **`interrupt_agent`(软打断某后台子代理, 消息边界停步非 kill, 保持可 resume)**。wait/interrupt 红线: 只能 target 挂了 mailbox 的后台子代理 session（主代理 root 无 mailbox → 拒绝, 对齐 codex `delivery.rs:88-95`/`interrupt.rs:39`）；interrupt 走 mailbox `kind="interrupt"` 消息, `react_core.py` 轮末 drain 到 → 置 `ctx.interrupted=True`（消息边界优雅停, 不跨 LLM 调用中途打断）。守卫 `test_regress_wait_agent_mailbox_wakeup.py` + `test_regress_interrupt_agent_message_boundary.py`。
- 产出校验（P1④）：`spawn_subagent` 优先用 `result["tool_results"]` 里**真实成功过的 write_file** 作 ground truth，`_extract_expected_files`（正则解析 LLM 文本）降级为期望来源取差集，两者都空跳过。
- 插件沙盒（P1① 第二阶段）：`plugin.yaml` 写 `sandbox: true`（或 env `XIAOLEI_PLUGIN_SANDBOX=1` 全开）时，插件 `__init__.py` exec + 工具 handler 执行走独立子进程（`core/plugin_sandbox.py`），父进程只收 JSON 元数据；工具参数/结果必须 JSON 可序列化；子进程崩溃自动重启重试 1 次。
- 写去重按会话分桶（P2② 第二阶段）：`RunContext.session_id` 透传进 `write_file` handler，`_written_file_registry` 键为 `<sid>|<path>`，各会话去重判定独立；无会话调用退回裸 path 全局桶；桶数超 64 整桶淘汰最旧会话。
- 插件 cli 子命令完整体验（P0① 收尾）：`register_cli_command(name, handler, description=...)` 的命令会**动态并入** `/help` 的 "🔌 Plugins" 分组与 Tab 补全（`cli/command_panel.get_category_groups` + `cli/repl._plugin_completer_*` 单一来源），unknown 命令仍经 `get_cli_plugin_commands()` 兜底派发。

---
**历史会话记录** (KOF 修复/ReAct 11 bug/Postconditions/工具策略重构等):
见 `docs/session_history_agenda.md`
