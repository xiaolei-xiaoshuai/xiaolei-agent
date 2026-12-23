"""core/group — BOT 大圈（群）P0 基础层。

三层圈模型（对齐 OpenMausBot Group）：
  内圈：一个 bot 套 N 个 session（sessions 表 + session.bot 分桶）
  外圈：Group = 一条共享消息流 + 成员名单（若干 session）+ 路由策略
        —— 「打入 @ 符号就能定向到某个会话派任务」

模块划分：
  - mentions.py  @ 定向纯函数（渲染/路由共用一份，边界规则见下）
  - routing.py   P0 路由策略（显式 @ / @all / 无 @ 派 lead）
  - store.py     群与群消息流持久化（state_dir, 测试 hermetic 可覆盖）
  - dispatch.py  投递钩子槽位（T1 任务实现唤醒/mailbox 投递后注册）
  - decider.py   LLM 自动路由（T3 已交付，T5 起默认接主链路）：
                 群消息经 api/routes/group.py::_effective_auto_router 默认
                 传入 make_auto_router()。env 三态（XIAOLEI_GROUP_LLM_ROUTING）：

                   | env            | 行为                          |
                   |----------------|-------------------------------|
                   | 未设（默认）   | 开：无 @ 消息走 LLM decider 判定目标 |
                   | =0            | 显式关：无 @ 一律 lead 单点兜底     |
                   | =1            | 显式开：与「未设」同路径（向后兼容/文档可读） |

                 超时(默认 6s, env XIAOLEI_GROUP_DECIDER_TIMEOUT 可覆盖)/LLM 异常/低置信(<0.6)/mock 占位/decider import 失败
                 一律回落 lead —— 群消息永不因路由失败而丢；回落时打 INFO 日志（8001 可查）。
  - delivery.py  T1 投递实现：运行中 mailbox 追加 / 空闲会话唤醒 / 结果写回群流

硬规则：mentions/routing 是纯函数（无 IO、无 LLM），任何界面高亮与后台
派发必须调用同一份 —— 保证「画面上定向给谁」=「实际派给谁」。
"""
