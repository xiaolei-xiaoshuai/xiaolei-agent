# PLAN 链路修复方案（基于 2026-11-22 真机验证 + Hermes 执行记录）

> 背景：Hermes 报告 `2026-11-22-T0档位规划模式行为接线.md` 声称 T0→plan_only 接线 + plan_gate 执行切 T1 已完成（175 例绿），
> 但其「遗留项」两条真机未验证。本方案用真实 `cli.py` 逐条验证，确认**接线做到、闭环没做到**，并给出修复。

---

## 一、真机验证结论（先证据，后方案）

用真实 `./.venv/bin/python cli.py` + 受控注入复现，四问题全部坐实：

| # | 问题 | 真机证据 | 报告对应 |
|---|---|---|---|
| 1 | **plan_gate 死锁** | T0 + `plan_only_mode=True` + `success=False` → `plan_gate` 从未被调用，档位仍 T0 | 遗留项②——真机证明走不到 |
| 2 | **label 污染** | `▸ 目标 · <当前任务> 验证未通过…`；摘要写入 `## 任务: <当前任务>` / `## 任务: 验证未通过…`；连 `extract_display_task()` 都清洗不了半截标签 | 报告未覆盖 |
| 3 | **v2_result.txt 仍写** | 日志 3 次 `Saved result to Desktop/v2_result.txt`；落盘函数 600-670 无 `plan_only` 门 | 遗留项①期望"不再写"——不符 |
| 4 | **user 原话未落库** | session 1a934101 在 messages 表 0 条 user 消息，原话只在 `runs/<sid>/task.md` | 报告未覆盖，是问题2的源头 |

**核心死锁链**（问题1 详述）：

```
T0 规划模式 → plan_only 禁止写 Desktop 交付物
  → completion_contract 要求"必需文件存在"（无 plan_only 豁免）→ success=False
  → plan_gate 触发条件 `if _plan_active and result.success` → 不弹
  → 用户看不到「执行计划」→ 无法切 T1 → 永远卡在 T0
  → 反复"确认继续"只是重跑 plan_only 轮，每次都被拒（本次白烧 28 次工具调用）
```

报告 13:10 的"选执行切 T1"是在单测里手工构造 `success=True` 测的，真机失败路径上该分支一次都没进。

---

## 二、修复策略（按优先级）

### P0-1：打通 plan_gate 触发条件（解死锁）

**根因**：plan_gate 把"规划轮成功"当作弹窗前置，但规划轮的产出是**计划本身**，不是被完成契约校验的交付物。两者用同一个 `success` 判定，必然死锁。

**改法**（`base.py:88`、`chat_handler.py:2092/2377`）：把触发条件从"依赖 result.success"改成"**计划文件已落盘**"——

```python
# 旧：if _plan_active and result.success and exit_reason != "user_interruption":
# 新：规划轮只要写出计划就算成功，应给「执行/不执行/补充」选择权
_plan_has_plan = _plan_only and _plan_file_exists(session_id)  # 新增判定
if _plan_active and (result.success or _plan_has_plan) and exit_reason != "user_interruption":
```

`_plan_file_exists()`：查 `~/.xiaolei/plans/<sid>.md` 是否存在且非空；core 侧 `plan_file_path(session_id)` 已有现成函数，复用。

配套：把 plan_gate 的 `result` 入参在规划轮失败时构造为 `{"success": True, "plan_ready": True}`（注明"计划已就绪，仅交付物未生成属预期"），避免下游 `run_plan_gate` 内部再读 success 误判。

**效果**：规划轮写完计划 → 立即弹「执行计划 / 不执行 / 补充」→ 选执行切 T1 → 下一轮正常写交付物。闭环打通。

### P0-2：label 清洗统一到单一来源（解污染 + 自我复制）

**根因**：三处独立取 task_description，各自 `[:40]` 截断，谁都没剥"验证续跑脚手架"；且现成的 `extract_display_task()` 只认**闭合** `<当前任务>...</当前任务>`，真机里标签被截断成半截，清洗失效。

**改法**：

1. 把本次会话已写、已测的 `_continuation_task_label()`（`react_core.py`）提升为**唯一清洗入口**，处理半截标签 + 验证指令行 + 单行化 + 40 字截断。
2. `▸ 目标` 行（`chat_handler.py:885`）改调该 helper，不再直接 `event.agent_task[:64]`。
3. `turn_summary.py:226/285` 写 `## 任务:` 前先过该 helper，杜绝脏标题写进摘要再喂回下一轮（自我复制）。
4. `text_utils.extract_display_task()` 补"半截 `<当前任务>`"兼容：无闭合标签时取到块尾/行尾，避免清洗放行。

**效果**：弹窗、`▸ 目标`、摘要三处统一显示用户原话「杭州2000元三日游推荐报告」，不再出现 `<当前任务>` / `验证未通过…`。

### P1-3：规划模式跳过 v2_result.txt 落盘

**根因**：`react_core.py:663` 落盘 v2_result.txt 无 `plan_only` 豁免（600-670 段实测无该关键字）。

**改法**：落盘前读 `ctx.plan_only_mode`，为 True 时跳过桌面 v2_result.txt（与 workflow 节点/btw 会话的既有跳过逻辑同款），只保留 `plans/<sid>.md` 作为本轮产物。

**效果**：符合报告遗留项①"不再写 Desktop/v2_result.txt"。注意：v2_result.txt 是结果快照非交付物，危害小，故列 P1。

### P1-4：user 原话落库（治本，可选）

**根因**：messages 表该 session 0 条 user 消息，原话只在 `runs/<sid>/task.md`。label 清洗只能从摘要捞，摘要又可能被污染。

**改法（两步择一，需拍板）**：
- 保守：确认 user 消息是否因 `XIAOLEI_DISABLE_CROSS_SESSION` 或摘要折叠被有意省略；若是有意，则保持，靠 P0-2 清洗兜底。
- 治本：任务开始时把 user 原话以 `role='user'` 落一条进 messages（与 `runs/<sid>/task.md` 同源），让所有展示层有权威来源。

**效果**： label 不再依赖易污染的摘要块。

---

## 三、逐文件改动清单

| 优先级 | 文件:位置 | 改动 |
|---|---|---|
| P0-1 | `cli/base.py:88` | plan_gate 触发条件加"计划已落盘"判定 |
| P0-1 | `cli/handlers/chat_handler.py:2092,2377` | 同上两处对称修改 |
| P0-1 | `cli/plan_gate.py` | 规划轮失败时构造 `{"success":True,"plan_ready":True}` 入参 |
| P0-1 | 新增 `tests/regress/test_regress_plan_gate_deadlock.py` | T0+success=False+计划存在 → plan_gate 被调用；无计划 → 不调用 |
| P0-2 | `core/multi_agent_v2/agents/react_core.py` | `_continuation_task_label` 提升为唯一清洗入口（本会话已写，待并入分支） |
| P0-2 | `cli/handlers/chat_handler.py:885` | `▸ 目标` 行改调清洗 helper |
| P0-2 | `core/multi_agent_v2/agents/turn_summary.py:226,285` | 写 `## 任务:` 前清洗 |
| P0-2 | `core/multi_agent_v2/agents/text_utils.py` | `extract_display_task` 兼容半截 `<当前任务>` |
| P0-2 | `tests/regress/test_regress_goal_continue_confirm_popup.py` | 本会话已加 3 例（已测 18/18） |
| P1-3 | `core/multi_agent_v2/agents/react_core.py:663` | 规划模式跳过 v2_result.txt 落盘 |
| P1-4 | `cli/handlers/chat_handler.py` / 落库处 | user 原话落库（需拍板是否治本） |

---

## 四、验收标准

1. **死锁解除**：真实 `cli.py` T0 规划模式跑任务 → 计划落盘 → 弹出「执行/不执行/补充」三分支 → 选执行 → 档位切 T1 → 下一轮能写桌面交付物（不再被 `[规划模式拒绝]`）。
2. **label 干净**：弹窗、`▸ 目标`、`turn_summary.md` 三处均显示「你现在在桌面上写份2000元去杭州的旅游推荐报告」，无 `<当前任务>` / `验证未通过` / 半截标签。
3. **不再自我污染**：连续两轮验证续跑后，摘要里 `## 任务:` 仍是用户原话，不出现验证指令标题。
4. **v2_result**：规划轮结束后桌面 v2_result.txt 无新增写入（mtime 不变）。
5. **回归**：`test_regress_goal_continue_confirm_popup.py` + `test_regress_plan_gate_no_execute_notice.py` + `test_regress_confirm_tier_t0_plan_only.py` + 新增死锁测试全绿。

---

## 五、风险与回滚

- **风险1**：plan_gate 在"计划落盘但任务失败"时也弹 → 用户可能在明显失败时仍被问"执行计划"。
  - 缓解：弹窗文案注明"计划已就绪，交付物尚未生成，是否照计划执行？"；测试覆盖无计划时不弹。
- **风险2**：清洗 helper 改动面大，可能影响正常任务 label（如真任务里含"验证未通过"字样）。
  - 缓解：helper 只在 `<当前任务>` 块内识别脚手架，普通任务走原路径；3 例普通任务回归锁死。
- **风险3**：跳过 v2_result.txt 可能影响用户查看上轮答复。
  - 缓解：规划轮本就不该产出答复，且计划文件已落盘可查；P1 可单独回退。
- **回滚**：每项独立 commit，出问题单 commit revert；分支隔离，不动 main。
