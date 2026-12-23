"""web_app — 小雷版 agent 的网页版后端 (FastAPI + SSE + 轻 ReAct 引擎)

参考 penguin-harness 精髓: 引擎下沉 (Agnes LLM 经薄模型层)、SSE 事件流、审批门下沉、
会话/工具可换。本包只做单机多会话的 web 服务, 不含多用户/OAuth。

模块:
  tools.py     安全工具集 (OpenAI schema + 执行器, 路径限项目根, 危险工具需审批)
  engine.py    轻 ReAct 引擎 (流式 token + 工具调用 + 审批门 + 事件流)
  sessions.py  会话状态 + JSONL 持久化 + 索引
  server.py    FastAPI + SSE 路由 + 斜杠命令
"""
__version__ = "0.1.0"
