"""Regress: TUI model panel pages its visible items so the cursor arrow stays on screen."""
from unittest.mock import patch

import pytest

from cli.pt_app import PTInputSession, _MODEL_PAGE


def _make_session(items, groups=None, cursor=0, scroll=0, search=""):
    """Bare PTInputSession without prompt_toolkit wiring, just enough for model panel."""
    sess = object.__new__(PTInputSession)
    sess._show_model_panel = True
    sess._model_search = search
    sess._model_cursor = cursor
    sess._model_scroll = scroll
    sess._esc = PTInputSession._esc
    if groups is None:
        sess._model_flat = list(items)
        sess._model_groups = []
        sess._model_group_start = []
    else:
        sess._model_groups = groups
        sess._model_flat = []
        sess._model_group_start = []
        for g in groups:
            sess._model_group_start.append(len(sess._model_flat))
            sess._model_flat.extend(g["items"])
    return sess


def test_model_page_lines_flat_returns_page_count():
    sess = _make_session([f"m{i}" for i in range(20)], cursor=0, scroll=0)
    assert sess._model_page_lines() == _MODEL_PAGE
    # near the end the page is shorter
    sess._model_scroll = 15
    assert sess._model_page_lines() == 5


def test_model_page_lines_grouped_counts_visible_group_titles():
    items = [f"m{i}" for i in range(20)]
    groups = [
        {"title": "Alpha", "items": items[:10], "provider": "Alpha"},
        {"title": "Beta", "items": items[10:], "provider": "Beta"},
    ]
    sess = _make_session(items, groups=groups, cursor=0, scroll=0)
    # Page shows 8 items, all in group Alpha: 1 title + 8 items = 9 lines
    assert sess._model_page_lines() == 9
    # Scroll to the very end: last 5 items in group Beta: 1 title + 5 items = 6
    sess._model_scroll = 15
    assert sess._model_page_lines() == 6


def _line_text(line) -> str:
    """Plain text of a panel line (str or prompt_toolkit HTML object)."""
    if hasattr(line, "value"):
        return line.value
    return str(line)


def test_render_model_panel_only_shows_visible_items():
    items = [f"m{i}" for i in range(15)]
    sess = _make_session(items, cursor=10, scroll=5)  # visible m5..m12
    with patch("cli.model_picker._load_models", return_value=(items, "", "")):
        lines = sess._render_model_panel()
    # First two lines are title + hint; then 8 model rows; last is hint.
    model_rows = [_line_text(l) for l in lines[1:-1]]
    assert len(model_rows) == 8
    # The first visible model row should start with "m5" (cursor at 10, scroll 5)
    assert "m5" in model_rows[0]
    # The cursor row should carry the -> arrow
    assert "→" in model_rows[5]  # m10 is the 6th row (m5..m12)


def test_render_model_panel_grouped_skips_groups_outside_page():
    items = [f"m{i}" for i in range(20)]
    groups = [
        {"title": "Alpha", "items": items[:10], "provider": "Alpha"},
        {"title": "Beta", "items": items[10:], "provider": "Beta"},
    ]
    sess = _make_session(items, groups=groups, cursor=12, scroll=5)
    # Page m5..m12 spans groups Alpha and Beta
    with patch("cli.model_picker._load_models", return_value=(items, "", "")):
        lines = sess._render_model_panel()
    # Both group titles should be present because each group has visible items
    texts = [_line_text(l) for l in lines]
    assert any("Alpha" in t for t in texts)
    assert any("Beta" in t for t in texts)
    # Scroll past group Alpha completely
    sess._model_scroll = 10
    sess._model_cursor = 10
    with patch("cli.model_picker._load_models", return_value=(items, "", "")):
        lines2 = sess._render_model_panel()
    texts2 = [_line_text(l) for l in lines2]
    # Group Alpha title should be gone, group Beta title remains
    assert not any("Alpha" in t for t in texts2)
    assert any("Beta" in t for t in texts2)


def test_render_model_panel_search_mode_slices_flat_items():
    items = ["alpha", "beta", "gamma", "delta", "epsilon"]
    sess = _make_session(items, cursor=3, scroll=2, search="")
    with patch("cli.model_picker._load_models", return_value=(items, "", "")):
        lines = sess._render_model_panel()
    model_rows = [_line_text(l) for l in lines[1:-1]]
    # Visible page is gamma, delta, epsilon (3 rows — last page of 5)
    assert len(model_rows) == 3
    assert "gamma" in model_rows[0]
    assert "→" in model_rows[1]  # delta is the cursor row
