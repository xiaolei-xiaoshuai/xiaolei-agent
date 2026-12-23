# 回归守卫约定 (Regression Guard Convention)

> 参考 hermes-agent：每个 bug 修复 commit 必须带 1 个最小回归测试，
> 文件名带 issue/疑点编号，永久保留机器可验证的守卫。

## 规则

1. **修 bug 前**，先在 `tests/regress/` 写一个会**失败**的最小测试。
2. 修完 bug，测试**变绿**，commit 一起提交（一个 commit 一个语义）。
3. 命名：`test_regress_<疑点编号>_<一句话>.py`
   - 示例: `test_regress_243_circuit_breaker_lock.py`
   - 无编号也接受: `test_regress_shell_guard_mv_path.py`（2026-09-10 修的 mv/cp 目标路径漏检）
4. 每个 docstring 顶部写清：根因一句话 + 修复位置 file:line。
5. **永远不删** regress 目录的测试（除非代码根语义变更，迁移时也要留的意图注释）。

## 与主测试目录的关系

- 主目录（tests/、tests/v2/）关注**功能生命周期**（compaction/shell_guard/subagent）
- regress/ 只关注**历史 bug 守卫**，细化到具体修复行为

## 当前守卫清单

| 日期 | 疑点/bug | 守卫文件 |
|------|---------|---------|
| 2026-09-10 | shell_guard mv/cp 目标路径漏检 | （包含在 tests/test_shell_guard_bounds.py） |
| 2026-09-10 | memory CircuitBreaker 缺 sync_record_* | （包含在 tests/test_compaction_lifecycle.py） |
| 2026-09-10 | js_workflow._depth 未初始化 | （包含在 tests/v2/test_real_scenarios.py 的 pattern 测试） |
| 2026-09-10 | react_depth 轮次推进丢失 | tests/v2/test_react_core_mock.py (iterative ≥1 断言) |
| 2026-10-02 | MCP 同名重复 connect_server 静默覆盖 | tests/regress/test_regress_mcp_same_name_dedup.py (先断后连 + WARNING) |
| 2026-10-02 | agency-agents 216 专家迁移后断供风险 | tests/regress/test_regress_legacy_plugin_equivalence.py (旧/新双路专家计数 + 样例命中) |
| 2026-09-17 | P0-2C 子代理读取完整性守卫——文件清单解析率低（顿号连列/跨行/范围/写入目标误计） | tests/regress/test_regress_p02c_read_parse.py (9 样例解析率断言) |
| 2026-09-17 | P1-3C 单后端超时退避空转 3 分钟——总结调用自适应 15s fail-fast | tests/regress/test_regress_p13c_adaptive_timeout.py (假 router 6 断言) |
| 2026-09-17 | P0-1 final_answer 被原始 LLM JSON chunk 污染 (v2_result.txt 坏交付物) | tests/regress/test_regress_p01_rawjson_guard.py |
| 2026-09-17 | P0-2 子代理上下文压缩后任务目标丢失 (16 份只读 1 份就 complete) | tests/regress/test_regress_p02_task_survives_compaction.py |
| 2026-09-17 | P1-3 L3 LLM 失败日志冒号后空 + 单后端超时空转 | tests/regress/test_regress_p13_l3_fail_log.py |
| 2026-09-21 | fetch_url 完整 JSON dump 撞 4k 截断残片 → 模型自传 max_length 硬扛/"补抓"/报告泛化 | tests/regress/test_regress_fetch_url_json_projection.py (工具层 JSON 投影 top-N×字段 + fields/per_page 参数, 5 断言组) |
| 2026-09-21 | tool_evaluator 按字符数判"数据够了", 残片触发"别搜了"假信号 | tests/regress/test_regress_tool_evaluator_semantic_sufficiency.py (语义条目计数: 够数才充足/不足指 per_page/长残片不下结论) |
| 2026-09-21 | -c 续接三处漏: REPL 只认 argv / find_last_unfinished 只认 middleware_kill / 续接块无"只补抓"硬约束 | tests/regress/test_regress_task_continuation_unfinished_reasons.py (15 种未完成 reason 可续 + 完成类排除 + 文本标记识别 + 块约束) |
| 2026-09-21 | 完成判定不校验交付物引用实抓数据 → 假完成 ✅ (GitHub 报告事故) | tests/regress/test_regress_data_reference_gate.py (循环内数据 grounding 门: 拦截/放行/no-op + 快照可续接) |
| 2026-10-06 | `_postcondition_gate` 调用点布尔极性反转 (35b09774) — 拒收变提前 break, 纠正指令永远进不了 LLM | tests/regress/test_regress_postcondition_gate_retry_continue.py (红转绿: 拒收后下一轮 LLM 收到纠正指令, GOOD 报告引用实抓条目后放行) |
| 2026-10-06 | 完成门极性修复后拒收循环跑更长 → context_budget 压缩吃掉 fetch_url 实抓证据 + summary_note 无 tool_call 键 KeyError | tests/regress/test_regress_context_budget_high_value_protection.py (高价值证据条目不被 LLM 摘要吃掉 + summary_note 形状统一) |
| 2026-10-07 | write_file observe 合成消息 role=tool 孤儿 (tool_call_id=observe:{path} 无前置 assistant tool_calls 配对) → DeepSeek 400 连发, 兜底 mock 接管 | tests/regress/test_regress_observe_message_not_orphan_tool.py (DeepSeek 契约断言: 任何 LLM 入参不得含孤儿 tool 消息 + 观察内容防删除回归) |
| 2026-10-07 | 数据门拒收后 LLM 连回多轮纯文本"解释"不改写交付物 (纠正指令是陈述句非行动指令) + goal_store 快照 exit_reason 被 generic 原因 (middleware_kill/round_limit) 覆盖 | tests/regress/test_regress_data_ref_blocked_exit_reason.py (纠正指令含"再次调用 write_file 改写+交付物路径+禁止只输出文字解释" + goal_store 快照如实标 data_reference_missing) |
| 2026-10-10 | ~~LLM 复读门 + `_task_seed` 历史过滤~~ **根语义变更, 已移除** (用户拍板: 回归"摘要/减法 + 账本翻"设计; 不再往 conversation_history 播种合成 user 消息, 复读门一并回退) | (原 `test_regress_llm_cache_echo_replay.py` / `test_regress_user_msg_enters_history.py` 随机制删除; 用户原话真相源 = `conversation_ledger` 账本 + SQLite messages 表) |
| 2026-10-18 | CLI 会话导出走死码 ConversationStore.get_instance() (ValueError("SQLite 中没有会话") 无兜底, 导出功能静默失效) | tests/regress/test_regress_cli_export_standard_db.py (导出端 StandardSessionDB roundtrip + 缺会话/空库 ValueError 边界) |
| 2026-11-11 | 验证证据门 2 次催改用完即 `interrupted=True` 判死, 用户无法"继续执行"; 另有收尾兜底晚于软收尾提升 → 红验证器场景白烧 1 次质检 LLM 且归因被洗白 | tests/regress/test_regress_verification_nudge_popup.py (MAX_NUDGES=3 + 弹窗数据 / 子代理不弹 / retries 只给 1 次 + 收尾兜底顺序) + tests/regress/test_regress_verification_gate_text_exit_ordering.py (纯文本收尾: 红验证器 qc==0 / 绿验证器质检照拦 / 预算用尽弹窗端到端 metadata 透传) |
 | 2026-11-12 | P1-A 契约门耗尽走别的出口（轮次耗尽/早退出）→ 收尾不补挂弹窗, 用户只能静默失败; P1-B 非交互场景（后台/API/管道）弹窗挂上但 select_option 无 UI 可弹 → 静默收手, 日志无痕迹 | tests/regress/test_regress_verification_nudge_popup.py 新增 8 例: ⑧ 契约收尾兜底（挂弹窗/retries≥1 不弹/子代理不弹/验证门已弹不重挂/无正文不越权）+ ⑨ 非交互 _is_interactive_tty（三态判定 + 双 handler 接线 + 自动继续/retries 收手语义） |
 | 2026-11-12 | P1-C 红验证器 echo 绿色短语 (OK: 1/1 checks passed) 被 _CHECKS_SUMMARY_RE 骗成 verdict=pass → 假完成 completed_with_answer (非交互真 LLM E2E Phase A 暴露); 另有软收尾提升 _promote_soft_stop 不看验证门 issue → 红验证器 idle_round_limit 被洗白 | tests/regress/test_regress_verification_nudge_popup.py 新增 5 例 verdict 守卫 (退出码 1 压绿短语 / 退出码 0 保绿 / _fact.exit=1 压绿 / 0/1 判 fail / 沙盒无退出码保绿), 文件 37 例全绿; verify_claim.verification_verdict 退出码事实优先 + react_core _promote_soft_stop 验证门 issue 在场时不提升 (提交 8098d66c) |
 | 2026-11-12 | P1-B 非交互自动「继续」内联判定重复两处 + WARNING 日志无观测点 (遗留 2: 可观测性闭环) | tests/regress/test_regress_verification_nudge_popup.py 新增 2 例: `_non_interactive_auto_continue` 三态行为 (非交互 retries=0 自动继续 / retries=1 收手 / 交互走 select_option) + WARNING「非交互场景弹窗不可用 → 自动选择继续修复」真打 + 单一来源文案断言 (提交 33c5d825, 内联判定抽成模块级单一来源, 两 handler 各调一次) |
 | 2026-11-23 | 底栏「3/5 已完成」永久冻结：第 1 轮 write_todos 只更到 3/5，后续轮次实际干完却不再调 write_todos；续轮 ctx.active_todos 为空 → 底栏一直读按 sid 的陈旧注册表条目 | tests/regress/test_regress_stale_todos_completion_gate.py (收尾 todo 同步门 _stale_todos_gate: 3/5 首次拦截+指令含 write_todos / 预算用尽软放行不弹窗不判死 / 弹窗态 _verification_blocked 让路保 final_answer 载体 / 子代理 no-op / 注册表回退触发+清理 no-op, 7 例) |
 | 2026-11-23 | write_todos 证据匹配按空格切词 → 中文 todo (无空格=单个巨型 token) 永远匹配不上写路径/命令 → 每次标 completed 都假报「未检测到产出」，反向压制模型更新清单意愿 | tests/regress/test_regress_write_todos_evidence_hint_cjk.py (CJK 感知 token 重叠 [ASCII≥3 + CJK≥2 含 2 字滑窗] + 执行类动词 (跑\|运行\|执行\|测试\|验证\|自检\|验收) 有任一成功 shell/python 记录即算证据; 无证据/无关写仍照出提示; 英文口径不变; 提示文案逐字节不变, 6 例) |
