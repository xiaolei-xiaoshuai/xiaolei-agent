"""TUI P2 关层回放豁免 spinner — 回归守卫 (2026-10-18)。

根因: _exit_alt 关层时把静音期 _silence_buf 原样 byte 回放 (设计承诺"零丢失")。
但执行期 spinner 8 帧/秒写 fd1, 覆盖层开着时这些刷帧行全落静音 pipe — 关层
一次回放, 数秒内的 spinner 帧垃圾一起吐回主屏 (用户视角: ESC 收起后翻上去一
屏 `⠙ Thinking… 1.1s · esc to interrupt` 残像)。

修复: 回放前按行过滤 spinner 刷帧行 (与 _stream_tail 同一 _SPINNER_RE 口径),
真实输出行字节原样保留。

守卫: 修前红 / 修后绿。
"""
import types

from cli import fleet_live as fl


def _filter(data: bytes) -> bytes:
    """调 fleet_live 的回放过滤 (名字按实现取, 供断言多态)。"""
    fn = getattr(fl, "_filter_replay", None) or getattr(fl, "_filter_spinner_lines", None)
    assert fn is not None, "fleet_live 必须暴露回放 spinner 过滤函数"
    return fn(data)


class TestReplayFiltersSpinnerFrames:

    def test_spinner_line_dropped(self):
        raw = (b"real output line A\n"
               b"\r\x1b[2K\x1b[38;5;245m\xe2\xa0\x99 Thinking\xe2\x80\xa6  1.1s"
               b"  \xc2\xb7  esc to interrupt\n"
               b"real output line B\n")
        out = _filter(raw)
        assert b"real output line A" in out and b"real output line B" in out
        assert b"\xe2\xa0" not in out, "spinner 刷帧行 (braille) 不得回放"

    def test_trailing_partial_spinner_dropped(self):
        raw = b"ok line\n\xe2\xa0\xa6 Thinking\xe2\x80\xa6 0.9s"  # 无结尾 \n
        out = _filter(raw)
        assert b"ok line" in out
        assert not out.endswith(b"s"), "尾部残段 spinner 段不应回放"

    def test_ansi_real_lines_preserved_verbatim(self):
        real = b"\x1b[38;5;118m\xe2\x9c\x93\x1b[0m tool done \xc2\xb7 0.2s\n"
        raw = b"\r\xe2\xa0\x99 spinner\n" + real
        out = _filter(raw)
        assert real in out, "真实行 (含 ANSI 字节) 必须逐字节原样回放"

    def test_multiline_big_chunk(self):
        parts = []
        for i in range(50):
            parts.append(f"log {i} ok\n".encode())
            parts.append(b"\r\xe2\xa0\xa3 Thinking\xe2\x80\xa6\n")
        raw = b"".join(parts)
        out = _filter(raw)
        assert b"log" in out and b"Thinking" not in out

    def test_exit_alt_applies_filter(self):
        """_exit_alt 关层写出前必须过 filter (源码层面断言接线)。"""
        import inspect
        src = inspect.getsource(fl.FleetLiveGuard._exit_alt)
        assert "filter" in src, "_exit_alt 回放写出前必须调用 spinner 过滤"
