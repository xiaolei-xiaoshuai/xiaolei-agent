# tests/regress/test_regress_history_stats_route_reachable.py
"""回归守卫: /api/history/stats 与 /api/task-logs/stats 必须可达（2026-10-29, 网页端深度测试发现）。

根因（双重缺陷）:
1. `api/routes/history_stats.py` 定义了 GET /history/stats + GET /task-logs/stats，
   但从未出现在 `api/route_manager.ROUTE_MANIFEST` → 整个模块是死代码：
   - /api/history/stats 实测 422（"stats" 被 history.py 的动态路由
     GET /history/{history_id} 当 int 解析）；
   - /api/task-logs/stats 实测 404（无任何路由兜住）。
2. 即便补进 manifest 也仍会被遮：history_stats.py 借用 history.py 的同一个
   router 对象追加装饰器路由，而 FastAPI 按注册顺序匹配——静态路由永远排在
   history.py 先注册的动态路由 /history/{history_id} 之后 → 永远 422。

修法:
- history_stats.py 自建 `APIRouter(prefix="/api")`（不再借 history 的 router）；
- ROUTE_MANIFEST 把 ("api.routes.history_stats", "router") 排在 history **之前**
  → 静态路由先注册，动态路由抢不走。

测试口径: 不 import main.py（重 init），用 route_manager.register_routes 在
干净 FastAPI app 上复刻真实注册路径，TestClient 实测两个 stats 端点 200。
"""
import warnings

import pytest
from fastapi import FastAPI

fastapi_testclient = pytest.importorskip("fastapi.testclient")

from api.route_manager import register_routes  # noqa: E402


def _client():
    app = FastAPI()
    register_routes(app)
    return fastapi_testclient.TestClient(app)


def test_history_stats_reachable_not_shadowed(_hermetic_environment):
    """GET /api/history/stats 必须 200——不能被 /history/{history_id} 吞成 422。"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = _client()
        r = c.get("/api/history/stats")
    assert r.status_code == 200, f"/api/history/stats 不可达: {r.status_code} {r.text[:200]}"
    body = r.json()
    assert isinstance(body, dict), "统计端点必须回 JSON 对象"


def test_task_logs_stats_reachable_not_404(_hermetic_environment):
    """GET /api/task-logs/stats 必须 200——不能是死模块 404。"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = _client()
        r = c.get("/api/task-logs/stats")
    assert r.status_code == 200, f"/api/task-logs/stats 不可达: {r.status_code} {r.text[:200]}"


def test_dynamic_history_detail_still_works(_hermetic_environment):
    """反向对照（防顺手放水）: 动态路由 /history/{history_id} 语义保持——
    静态 stats 修复后, 动态路由仍按原样注册（非数字 id 仍 422/404, 不许一并放水）。"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = _client()
        r = c.get("/api/history/not-an-int")
    assert r.status_code in (404, 422, 500), (
        f"动态路由语义被破坏: {r.status_code} {r.text[:200]}"
    )
