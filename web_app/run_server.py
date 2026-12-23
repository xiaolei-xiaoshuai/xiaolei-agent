"""web_app/run_server.py — 启动脚本（避免直接 python -m 的 shell 兼容问题）"""
import sys
import os
import logging

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
log = logging.getLogger("web_app")

if __name__ == "__main__":
    port = int(os.environ.get("WEB_AGENT_PORT", "8322"))
    log.info(f"启动 Web Agent 后端 → http://127.0.0.1:{port}")
    
    from web_app.server import app
    import uvicorn
    
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level="info",
        access_log=False,
    )
