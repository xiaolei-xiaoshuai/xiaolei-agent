"""回归守卫: 独立 HTML DAG 监控网页 (T3/T4/T5)。

覆盖：
1. ui/omb/dag-monitor.html 文件存在且含 WebSocket + runId 支持
2. list_dag_sm_snapshots() 返回正确结构（无依赖本进程活动机）
3. get_dag_sm_snapshot(run_id) 读取特定快照，不存在返回 None
4. WebSocket /api/extensions/dag-state/ws 路由已注册
5. GET /api/extensions/dag-state/snapshots 路由已注册
6. GET /api/extensions/dag-state/snapshot/{run_id} 路由已注册
7. ChatHandler._print_dag_monitor_url 方法存在
8. orchestrator 快照落盘默认开启（XIAOLEI_DAG_SM_SNAPSHOT 默认 "1"）

纯同步/无网络：不启动真 WebSocket、不跑 LLM、不碰生产目录。
"""

import os
import inspect

import pytest

# ui/omb/dag-monitor.html 相对 tests/regress/ 的 repo 根目录
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HTML_PATH = os.path.join(_REPO_ROOT, "ui", "omb", "dag-monitor.html")


# ── 1. 独立 HTML 文件存在 ──
def test_dag_monitor_html_exists():
    """独立监控网页文件存在。"""
    assert os.path.isfile(_HTML_PATH), f"缺少文件: {_HTML_PATH}"


def test_dag_monitor_html_has_websocket():
    """HTML 页面包含 WebSocket 客户端连接 /api/extensions/dag-state/ws。"""
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    assert "dag-state/ws" in content
    assert "WebSocket" in content or "websocket" in content.lower()


def test_dag_monitor_html_supports_runid():
    """HTML 页面支持 ?runId= URL 参数。"""
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    assert "runId" in content
    assert "search" in content or "URLSearchParams" in content or "parseRunIdFromUrl" in content


def test_dag_monitor_html_has_svg_dag():
    """HTML 页面包含 SVG DAG 渲染（节点+边）。

    迁移 (2026-11-20): 旧断言查 "dag-node"/"dag-edge" 字面量, 现行 HTML 节点组
    class 是 'node' (data-node 属性) / 边 class 是 'edge' — 换成现行标记。
    语义不变: SVG 里必须同时存在节点与边的渲染代码 (测试未删)。
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    assert "<svg" in content
    assert "data-node" in content
    assert "'edge'" in content


# ── 2. list_dag_sm_snapshots 结构 ──
def test_list_dag_sm_snapshots_structure(tmp_path, monkeypatch):
    """list_dag_sm_snapshots 返回 {has_data, snapshots, note} 结构。"""
    from api import extensions

    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    # DAG 快照目录独立于 XIAOLEI_STATE_DIR（见 dag_snapshots_dir）—— 写测快照时
    # 必须同时把专用覆盖指到同一个 tmp_path/workflow_runs，读写才一致。
    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(tmp_path / "workflow_runs"))
    result = extensions.list_dag_sm_snapshots()

    assert "has_data" in result
    assert "snapshots" in result
    assert "note" in result
    assert isinstance(result["snapshots"], list)
    assert result["has_data"] is False  # 空目录无快照


def test_list_dag_sm_snapshots_with_snapshot(tmp_path, monkeypatch):
    """list_dag_sm_snapshots 能读取已写入的 dag_sm.json。"""
    from api import extensions

    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    # DAG 快照目录独立于 XIAOLEI_STATE_DIR（见 dag_snapshots_dir）—— 写测快照时
    # 必须同时把专用覆盖指到同一个 tmp_path/workflow_runs，读写才一致。
    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(tmp_path / "workflow_runs"))

    run_dir = tmp_path / "workflow_runs" / "test_run_001"
    run_dir.mkdir(parents=True)
    (run_dir / "dag_sm.json").write_text(
        '{"version": 1, "dag": {"nodes": ["a"], "up": {}, "down": {}}, "states": {"a": "done"}}',
        encoding="utf-8",
    )

    result = extensions.list_dag_sm_snapshots()
    assert result["has_data"] is True
    assert len(result["snapshots"]) == 1
    assert result["snapshots"][0]["run_id"] == "test_run_001"


# ── 3. get_dag_sm_snapshot ──
def test_get_dag_sm_snapshot_nonexistent(tmp_path, monkeypatch):
    """get_dag_sm_snapshot 不存在的 runId 返回 None。"""
    from api import extensions

    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    # DAG 快照目录独立于 XIAOLEI_STATE_DIR（见 dag_snapshots_dir）—— 写测快照时
    # 必须同时把专用覆盖指到同一个 tmp_path/workflow_runs，读写才一致。
    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(tmp_path / "workflow_runs"))
    result = extensions.get_dag_sm_snapshot("nonexistent_run")
    assert result is None


def test_get_dag_sm_snapshot_existing(tmp_path, monkeypatch):
    """get_dag_sm_snapshot 读取指定 runId 的快照。"""
    from api import extensions

    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    # DAG 快照目录独立于 XIAOLEI_STATE_DIR（见 dag_snapshots_dir）—— 写测快照时
    # 必须同时把专用覆盖指到同一个 tmp_path/workflow_runs，读写才一致。
    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(tmp_path / "workflow_runs"))

    run_dir = tmp_path / "workflow_runs" / "run_alpha"
    run_dir.mkdir(parents=True)
    snap_data = {
        "version": 1,
        "dag": {"nodes": ["a", "b"], "up": {"b": ["a"]}, "down": {"a": ["b"]}},
        "states": {"a": "done", "b": "running"},
    }
    (run_dir / "dag_sm.json").write_text(
        __import__("json").dumps(snap_data, ensure_ascii=False), encoding="utf-8"
    )

    result = extensions.get_dag_sm_snapshot("run_alpha")
    assert result is not None
    assert result["run_id"] == "run_alpha"
    assert result["data"]["states"]["a"] == "done"
    assert result["data"]["states"]["b"] == "running"


# ── 4-6. 路由已注册 ──
def test_websocket_route_registered():
    """WebSocket /api/extensions/dag-state/ws 路由已注册。"""
    from api.routes.session_adapter import router

    paths = [getattr(r, "path", "") for r in router.routes]
    assert any("/dag-state/ws" in p for p in paths), f"未找到 WS 路由: {paths}"


def test_snapshot_list_route_registered():
    """GET /api/extensions/dag-state/snapshots 路由已注册。"""
    from api.routes.session_adapter import router

    paths = [getattr(r, "path", "") for r in router.routes]
    assert any("/dag-state/snapshots" in p for p in paths), f"未找到 snapshots 路由: {paths}"


def test_snapshot_get_route_registered():
    """GET /api/extensions/dag-state/snapshot/{run_id} 路由已注册。"""
    from api.routes.session_adapter import router

    paths = [getattr(r, "path", "") for r in router.routes]
    assert any("/dag-state/snapshot" in p for p in paths), f"未找到 snapshot 路由: {paths}"


# ── 7. ChatHandler._print_dag_monitor_url ──
def test_chat_handler_print_dag_monitor_url_method():
    """ChatHandler 存在 _print_dag_monitor_url 方法。"""
    from cli.handlers.chat_handler import ChatHandler

    assert hasattr(ChatHandler, "_print_dag_monitor_url")


# ── 8. orchestrator 快照落盘默认开启 ──
def test_orchestrator_snapshot_save_default_on():
    """orchestrator 快照落盘默认开启（不再要求 XIAOLEI_DAG_SM_SNAPSHOT=1）。

    默认 env 值应为 "1"，且 opt-out 判断为 not in ("0", "false", "off", "no")。
    """
    from core.multi_agent_v2.orchestration import orchestrator

    source = inspect.getsource(orchestrator)
    assert 'os.environ.get("XIAOLEI_DAG_SM_SNAPSHOT", "1")' in source
    assert 'in ("0", "false", "off", "no")' in source


def test_orchestrator_saves_snapshot_after_node_start():
    """hook_node_start 之后必须立即落盘，监控页才能实时看到「运行中」。

    2026-11-24 DAG 监控空→跳变现场：单 Agent 模板没有 $dag() 声明 → 初始快照
    节点列表为空 → 监控页「暂无 DAG 数据」；节点起跑后只在内存里自注册，
    无落盘 → 监控页直到节点终态才首次出现节点。修法：hook_node_start 后
    紧接 save()，RUNNING 态即刻写盘。
    """
    from core.multi_agent_v2.orchestration import orchestrator
    source = inspect.getsource(orchestrator)
    # 找到 hook_node_start 调用段，确认其后有快照落盘调用
    idx = source.find("_sm.hook_node_start(")
    assert idx != -1, "hook_node_start 调用必须存在"
    snippet = source[idx : idx + 1000]
    assert "_save_dag_sm_snapshot_if_enabled(" in snippet, (
        "hook_node_start 后必须立即落盘（_save_dag_sm_snapshot_if_enabled），否则监控页"
        " 执行期看不到 RUNNING 态，只能等终态才出现节点"
    )


# ── 9. 内联脚本语法必须可解析 (node --check) ──
import re as _re
import shutil as _shutil
import subprocess as _sp
import tempfile as _tempfile


@pytest.mark.skipif(_shutil.which("node") is None, reason="node 不可用")
def test_dag_monitor_html_inline_script_syntax():
    """页面内联 <script> 必须语法合法 — 坏了整页白屏 (停留在"暂无 DAG 数据/未连接" HTML 默认态)。

    根因 (2026-11-20): 布局重构给 computeLayout 加了第二个 `const layerCount`
    (与既有声明重名) → 整个内联脚本解析失败 → 监控页永远停在 HTML 默认文案。
    守卫: 提取 <script> 段跑 node --check。
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    m = _re.search(r"<script>(.*)</script>", content, _re.S)
    assert m, "dag-monitor.html 缺内联 <script>"
    with _tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(m.group(1))
        tmp = tf.name
    try:
        r = _sp.run(["node", "--check", tmp], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"内联脚本语法错误:\n{r.stderr[:600]}"
    finally:
        os.unlink(tmp)


# ── 10. 快照周期重拉兜底 (2026-11-20) ──
def test_dag_monitor_html_snapshot_polling_fallback():
    """页面必须有快照轮询兜底: WS 实时事件只活在其**本进程**广播器里,
    编排进程与 :8001 服务进程不是同一份 (或编排已结束) 时, WS 永远等不到新事件,
    页面停在打开时刻的快照。orchestrator 每处理一个节点落盘一次 dag_sm.json,
    页面须周期重拉 REST 快照并按 mtime 变更全量应用。

    守卫断言 (防删除/防漂移):
      1. 轮询间隔常量存在 (5s)
      2. startSnapshotPolling 在 init() 里接线 (单一调用点, 覆盖 urlRunId/历史面板两条路)
      3. 变更检测用 mtime (get_dag_sm_snapshot 返回的秒级 iso) — mtime 不变不重画
      4. 轮询必须走 no-store fetch, 不许吃 snapshotCache 的旧值 (fetchSnapshot 有缓存, 轮询吃它会永远不更新)
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    assert "_SNAPSHOT_POLL_MS = 5000" in content, "轮询间隔常量缺失 (兜底被删了?)"
    assert "function startSnapshotPolling" in content
    assert "startSnapshotPolling()" in content.replace("function startSnapshotPolling", ""), \
        "startSnapshotPolling 未在 init() 接线"
    assert "cached.mtime === snap.mtime" in content, "mtime 变更检测缺失 → 会每轮全量重画"
    assert "encodeURIComponent(currentRunId)" in content and "no-store" in content, \
        "轮询必须绕过 snapshotCache 直拉 REST"


# ── 11. 布局: 图是主角 — 自动 fit + 居中, 右栏压成小块 (2026-11-20) ──
def test_dag_monitor_html_graph_centered_autofit():
    """布局修复: 编排图占大部分区域, 不再钉左上角留一大坨死空白。

    旧实现 `transform: scale` + `transformOrigin 'top left'` — transform 不影响
    布局盒子, 缩小后残留原始尺寸的幻影滚动区, 图钉左上角、下方全空 (用户现场)。
    新实现: 缩放后的 CSS 尺寸直接写给 svg, 容器 flex + `margin:auto` 居中
    (小于视口居中 / 大于视口左上锚定+滚动), 数据到达 (applySnapshot) 自动 fit。

    守卫:
      1. 居中语义: svg `margin: auto` + 容器 flex
      2. 自动 fit 接线: applySnapshot 末尾调 maybeAutoFit (数据到即 fit)
      3. userZoomed 门控: 手动缩放后不抢视角 (切 run / ⊡ 恢复)
      4. 旧写法不许回来: 'top left' 锚点 + transform 缩放必须不存在
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    assert "margin: auto; display: block; flex: none" in content, "svg 居中 (margin:auto) 缺失"
    assert "overflow: auto; display: flex" in content, "画布容器 flex 缺失"
    assert "function maybeAutoFit" in content
    assert content.count("maybeAutoFit()") >= 2, "maybeAutoFit 未在 applySnapshot/resize 接线"
    assert "let userZoomed = false" in content and "userZoomed = true" in content, \
        "手动缩放门控缺失 (自动 fit 会抢走用户视角)"
    assert "'top left'" not in content, "旧的左上锚点缩放写法回潮 (死空白根因)"
    assert "style.transform" not in content, "transform 缩放回潮 (幻影滚动区根因)"


def test_dag_monitor_html_right_rail_compact():
    """右栏压成「一小块当前状态」: 运行统计 + 节点状态外露,
    事件日志/回炉单/仲裁/预算 收进默认收起的「详情」卡 (点开才展开)。

    守卫:
      1. 详情卡存在且默认收起 (#detailsBody display:none)
      2. 四个区 (log/tickets/arbitrations/budget) 仍在折叠体内 — 折叠是收起不是删功能
      3. 展开/收起切换接线
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    assert 'id="detailsBody" style="display:none;"' in content, "详情卡必须默认收起"
    body_start = content.index('id="detailsBody"')
    tail = content[body_start:]
    for fid in ('id="log"', 'id="tickets"', 'id="arbitrations"', 'id="budget"'):
        assert fid in tail, f"{fid} 必须留在折叠体内 (收起 ≠ 删功能)"
    assert "$detailsToggle.onclick" in content, "详情卡展开/收起未接线"


# ── 12. 卡片必须是 column 布局 (2026-11-20 死区根因) ──
def test_dag_monitor_html_card_column_layout():
    """画布卡必须纵向 (column) 排布: 标题在上、画布撑满宽度、图例压底。

    根因 (2026-11-20 用户现场 "为什么这么大一块区域它都是没有用的"):
    .card 规则里写过一条**非法值**的 flex-direction (值不是 row/column 中的任何一个) —
    浏览器按规范静默丢弃整条声明 → 所有卡片回落默认 row:
    画布卡 [h3, 画布inner(flex:1), 图例] 被横排, 图被标题和图例挤成 ~426px 窄条,
    图例吃掉剩余 978×764 变成一整块死区 (EgoBrowser 几何实测:
    #dag-canvas-inner 宽 426, #legend 宽 978 高 764)。

    守卫 (防根因回潮, 只锁 .card 规则本身):
      1. .card 规则必须是合法 column
      2. .card 规则里不得再出现非法 flex-direction 值
      3. 死选择器 #canvas-wrap 的**规则**不得回来 (HTML 里真实 id 是 #dagCanvas)
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    start = content.index(".card {")
    card_rule = content[start:content.index(".card h3")]
    assert "flex-direction: column" in card_rule, ".card 必须是合法 column 布局"
    assert "flex-direction: flex" not in card_rule, \
        "非法 flex-direction 值回潮 (浏览器静默丢弃 → 卡片 row 化, 死区根因)"
    assert "id=\"dagCanvas\"" in content, "画布卡真实 id 必须存在"
    assert "#canvas-wrap {" not in content, "死选择器 #canvas-wrap 规则回潮 (HTML 无此 id)"


# ── 13. render() 不许强制重 fit 抢用户手动缩放 (2026-11-20) ──
def test_dag_monitor_html_render_respects_user_zoom():
    """render() 每次快照更新都会跑 (5s 轮询命中磁盘新 mtime / 切 run),
    结尾若裸调 zoomFitToView() (内部置 userZoomed=false) 会把用户手动
    放大/缩小的视角在下次数据更新时抢走。

    守卫: render() 函数体走 userZoomed 门控的 maybeAutoFit(), 且不含裸 zoomFitToView()。
    切 run 的重新 fit 由 loadRun 置 userZoomed=false 保证, 不依赖 render() 强制重置。
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    m = _re.search(r"function render\(\)\s*\{", content)
    assert m, "render() 未找到"
    body = content[m.end():content.index("\nfunction ", m.end())]
    assert "maybeAutoFit()" in body, "render() 必须走 userZoomed 门控的自动 fit"
    assert "zoomFitToView()" not in body, \
        "render() 不许强制重 fit (裸调会把用户手动缩写在 5s 内抢走)"


# ── 14. 页脚终态派生: 快照缺 is_terminal 字段时不许永远卡「进行中」(2026-11-20) ──
def test_dag_monitor_html_footer_terminal_derivation():
    """落盘快照 (state_machine_snapshot 写入侧) 从不带 is_terminal 字段,
    页面若 `data.is_terminal || false` 一律落 false → 终态 run 页脚永远「进行中」
    (用户现场 "这又是什么情况?" 的混淆源之一)。

    修法 (页面端派生, 不动写端文件 — 写端属并行工作线):
      快照有显式 is_terminal → 以它为准; 缺字段 → states 全部落在终态类
      (done/verified/failed/skipped) 即判终态。

    守卫:
      1. 旧的「一律落进行中」写法 `is_terminal || false` 不许回来
      2. 派生集合常量存在 (四个终态类一个不能少)
      3. 显式字段优先路径保留 (is_terminal !== undefined 判断)
    """
    with open(_HTML_PATH, encoding="utf-8") as f:
        content = f.read()
    assert "is_terminal || false" not in content, "旧的「缺字段一律进行中」写法回潮"
    assert "TERMINAL_STATE_SET" in content, "终态派生集合缺失"
    for st in ("done", "verified", "failed", "skipped"):
        assert st in content, f"终态类 {st} 必须参与派生"
    assert "is_terminal !== undefined" in content, "显式 is_terminal 字段必须优先"
