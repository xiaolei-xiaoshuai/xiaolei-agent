"""回归守卫: /btw 右侧小窗切换式交互 (2026-11-17).

规则 (用户拍板):
  - 会话初始侧栏不显示, 布局跟原来一模一样 (纯 HSplit, 不占列)。
  - 敲 /btw → 侧栏出 (VSplit([左侧主列, btw侧栏])); 再敲 /btw → 消失 (回纯 HSplit)。
  - 不敲不显; 侧栏是纯显示层, 主任务照常跑在左侧日志区 (两边同时可见)。
"""
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_PTAPP = _REPO / "cli" / "pt_app.py"
_HANDLER = _REPO / "cli" / "handlers" / "btw_handler.py"


class TestSidebarLayout:
    def test_default_hsplit_no_sidebar(self):
        """初始 _show_btw_sidebar=False → 纯 HSplit, 与老布局等价 (不显形不占列)。"""
        src = _PTAPP.read_text(encoding="utf-8")
        assert 'self._show_btw_sidebar = False' in src, "初始侧栏应关 (会话初始无变化)"
        # _rebuild_layout: 关着 → 仅左侧主列 (Layout(self._left_split), 无 VSplit)
        assert 'Layout(self._left_split)' in src, "侧栏关时应退化为纯左侧列 (纯 HSplit)"

    def test_open_uses_vsplit(self):
        """侧栏开 → VSplit([左侧主列, btw侧栏]), 主任务在左列照常滚。"""
        src = _PTAPP.read_text(encoding="utf-8")
        assert 'VSplit([self._left_split, self._btw_window])' in src, "侧栏开应 VSplit 双列"

    def test_toggle_api_exists(self):
        src = _PTAPP.read_text(encoding="utf-8")
        assert "def toggle_btw_sidebar" in src, "应有切换 API"
        assert "def set_btw_answer" in src, "应有答案回填 API"
        assert "def btw_sidebar_visible" in src, "应有可见性查询 API"

    def test_sidebar_render_is_readonly_snapshot(self):
        """侧栏渲染只读 _btw_* 内存快照, 不查库不读盘不跑子进程。"""
        src = _PTAPP.read_text(encoding="utf-8")
        m = src[src.index("def btw_sidebar_lines"):]
        m = m[:m.index("\n    def ", 10)]  # 到下一个方法
        assert "open(" not in m and "subprocess" not in m, "侧栏渲染不得读盘/跑子进程"


class TestHandlerUsesSidebar:
    def test_toggle_call(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert "toggle_btw_sidebar" in src, "handler 应调 toggle_btw_sidebar"

    def test_bare_toggles_off(self):
        """裸 /btw 再敲一次应收起 (切换式, 不是永远开着)。"""
        src = _HANDLER.read_text(encoding="utf-8")
        assert 'toggle("")' in src, "裸 /btw 应 toggle(\"\") 切换显隐"
