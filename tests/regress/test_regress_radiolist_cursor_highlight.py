"""Regress: radiolist cursor row uses A_REVERSE highlight so it is visible on any terminal."""
from unittest.mock import MagicMock, patch

from cli.curses_ui import _draw_radiolist_row


def _mock_curses():
    cur = MagicMock()
    cur.A_REVERSE = "A_REVERSE"
    cur.A_NORMAL = "A_NORMAL"
    cur.has_colors.return_value = False
    return cur


def _expected_prefix(arrow: str, radio: str) -> str:
    return f" {arrow} ({radio}) "


def test_cursor_row_prefix_and_plain_label_are_reversed():
    cur = _mock_curses()
    stdscr = MagicMock()
    items = ["alpha", "beta"]
    with patch("cli.curses_ui._draw_radio_item") as mock_radio, \
         patch("cli.curses_ui._draw_segments") as mock_segments:
        _draw_radiolist_row(stdscr, 3, 1, items, selected=0, is_cursor=True,
                            max_x=80, curses_mod=cur)
    expected_prefix = _expected_prefix("→", "○")
    expected_label = "beta"
    stdscr.addnstr.assert_any_call(3, 0, expected_prefix, 79, cur.A_REVERSE)
    stdscr.addnstr.assert_any_call(3, len(expected_prefix), expected_label,
                                   80 - len(expected_prefix) - 1, cur.A_REVERSE)
    mock_radio.assert_not_called()
    mock_segments.assert_not_called()


def test_non_cursor_row_prefix_uses_normal_and_delegates_label():
    cur = _mock_curses()
    stdscr = MagicMock()
    items = ["alpha", "beta"]
    with patch("cli.curses_ui._draw_radio_item") as mock_radio, \
         patch("cli.curses_ui._draw_segments") as mock_segments:
        _draw_radiolist_row(stdscr, 4, 0, items, selected=0, is_cursor=False,
                            max_x=80, curses_mod=cur)
    expected_prefix = _expected_prefix(" ", "●")
    stdscr.addnstr.assert_any_call(4, 0, expected_prefix, 79, cur.A_NORMAL)
    mock_radio.assert_called_once_with(
        stdscr, 4, len(expected_prefix), "alpha", 80, is_cursor=False)
    mock_segments.assert_not_called()


def test_cursor_row_segmented_label_uses_reverse_on_all_segments():
    cur = _mock_curses()
    stdscr = MagicMock()
    items = [("lead", "yellow"), ("trail", "dim")]
    with patch("cli.curses_ui._draw_radio_item") as mock_radio, \
         patch("cli.curses_ui._draw_segments") as mock_segments:
        _draw_radiolist_row(stdscr, 2, 0, [items], selected=0, is_cursor=True,
                            max_x=80, curses_mod=cur)
    expected_prefix = _expected_prefix("→", "●")
    stdscr.addnstr.assert_any_call(2, 0, expected_prefix, 79, cur.A_REVERSE)
    mock_radio.assert_not_called()
    mock_segments.assert_called_once_with(
        stdscr, 2, len(expected_prefix),
        [("lead", cur.A_REVERSE), ("trail", cur.A_REVERSE)],
        80)


def test_selected_marker_is_filled_circle_for_selected_item():
    cur = _mock_curses()
    stdscr = MagicMock()
    with patch("cli.curses_ui._draw_radio_item") as mock_radio:
        _draw_radiolist_row(stdscr, 0, 0, ["selected_item"], selected=0,
                            is_cursor=False, max_x=80, curses_mod=cur)
    expected_prefix = _expected_prefix(" ", "●")
    stdscr.addnstr.assert_any_call(0, 0, expected_prefix, 79, cur.A_NORMAL)


def test_arrow_only_present_on_cursor_row():
    cur = _mock_curses()
    stdscr = MagicMock()
    with patch("cli.curses_ui._draw_radio_item") as mock_radio:
        _draw_radiolist_row(stdscr, 0, 0, ["x"], selected=0, is_cursor=True,
                            max_x=80, curses_mod=cur)
    expected_prefix = _expected_prefix("→", "●")
    stdscr.addnstr.assert_any_call(0, 0, expected_prefix, 79, cur.A_REVERSE)
