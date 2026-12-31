"""Themes stay readable, and the progress line degrades and cleans up correctly."""

import io
import re
import time

import numpy as np
import pytest

import ds2_ui
from ds2_ui import (
    ANSI_16, ANSI_256, NO_COLOR, THEMES, TRUECOLOR, Console, WaveProgress, color_depth,
    format_duration, format_size, pick_theme, supports_escapes
)

# Default backgrounds of Windows Terminal, VS Code, macOS Terminal and GNOME Terminal
BACKGROUNDS = {
    'dark': [(0x0C, 0x0C, 0x0C), (0x1E, 0x1E, 0x1E), (0x00, 0x00, 0x00)],
    'light': [(0xFF, 0xFF, 0xFF), (0xF5, 0xF5, 0xF5)],
}
COLOR_THEMES = [theme for theme in THEMES.values() if theme.colors]


class FakeTerminal(io.StringIO):
    encoding = 'utf-8'

    def isatty(self):
        return True


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


def luminance(color):
    channels = [c / 255 for c in color]
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    lighter, darker = sorted((luminance(a), luminance(b)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def strip_escapes(text):
    return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', text)


class ManualProgress(WaveProgress):
    """Draws only when a test calls draw(), so the output is deterministic."""

    def _run(self):
        pass


def live_progress(cls=ManualProgress, unicode=True, indent=2):
    terminal = FakeTerminal()
    console = Console(terminal, THEMES['slate'], TRUECOLOR, animate=True, unicode=unicode,
                      interactive=True)
    clock = FakeClock()
    return terminal, cls(console, indent, clock=clock), clock


def frame(level):
    return np.full(256, level, dtype=np.int16)


@pytest.fixture
def columns(monkeypatch):
    def resize(count):
        monkeypatch.setenv('COLUMNS', str(count))
        monkeypatch.setenv('LINES', '24')
    resize(100)
    return resize


@pytest.mark.parametrize('role', ['accent', 'muted', 'success', 'warning', 'error'])
@pytest.mark.parametrize('theme', COLOR_THEMES, ids=lambda theme: theme.name)
def test_text_colors_meet_wcag_aa_on_their_background(theme, role):
    for background in BACKGROUNDS[theme.background]:
        assert contrast(theme.colors[role], background) >= 4.5


@pytest.mark.parametrize('theme', COLOR_THEMES, ids=lambda theme: theme.name)
def test_track_is_visible_but_quieter_than_the_accent(theme):
    for background in BACKGROUNDS[theme.background]:
        track = contrast(theme.colors['track'], background)
        assert 1.5 <= track < contrast(theme.colors['accent'], background)


@pytest.mark.parametrize('env, expected', [
    ({}, 'slate'),
    ({'COLORFGBG': '15;0'}, 'slate'),
    ({'COLORFGBG': '0;15'}, 'daylight'),
    ({'COLORFGBG': '0;default;15'}, 'daylight'),
])
def test_auto_theme_follows_the_reported_background(env, expected):
    assert pick_theme('auto', env).name == expected


@pytest.mark.parametrize('env, windows, expected', [
    ({'NO_COLOR': '1', 'COLORTERM': 'truecolor'}, False, NO_COLOR),
    ({'NO_COLOR': '', 'COLORTERM': 'truecolor'}, False, TRUECOLOR),
    ({'TERM': 'xterm-256color'}, False, ANSI_256),
    ({'TERM': 'xterm'}, False, ANSI_16),
    ({}, True, TRUECOLOR),
])
def test_color_depth(env, windows, expected):
    assert color_depth(env, windows) == expected


def test_redirected_output_has_no_escapes_and_no_animation():
    stream = io.StringIO()
    console = Console.detect(stream=stream, env={'COLORTERM': 'truecolor'})
    progress = WaveProgress(console)

    progress.decoded(1, 1, frame(1000))
    progress.encoded(1, 2)
    progress.encoded(2, 2)
    console.status('ok', 'done')

    assert stream.getvalue() == '  ✓ done\n'


def test_dumb_terminal_gets_no_escapes():
    assert not supports_escapes(FakeTerminal(), {'TERM': 'dumb'})


@pytest.mark.parametrize('encoding', ['ascii', 'cp1254', 'cp437'])
def test_legacy_encoding_falls_back_to_ascii_marks(encoding):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, newline='\n')

    Console.detect(stream=stream, env={}).status('fail', 'broken')

    assert raw.getvalue() == b'  x broken\n'


@pytest.mark.parametrize('depth', [NO_COLOR, ANSI_16, ANSI_256, TRUECOLOR])
@pytest.mark.parametrize('theme', THEMES.values(), ids=lambda theme: theme.name)
def test_every_role_paints_at_every_depth_and_resets(theme, depth):
    console = Console(io.StringIO(), theme, depth)

    for role in ('accent', 'muted', 'track', 'success', 'warning', 'error'):
        painted = console.paint('text', role, bold=True, fade=0.5)
        assert strip_escapes(painted) == 'text'
        if depth == NO_COLOR:
            assert painted == 'text'
        else:
            assert painted.endswith('\x1b[0m')


def test_waveform_height_follows_loudness_and_leaves_the_rest_empty(columns):
    _, progress, _ = live_progress()
    progress.decoded(1, 4, frame(0))
    progress.decoded(2, 4, frame(12000))

    wave = strip_escapes(progress.waveform(8, 0.5))

    assert wave == '▁▁██▁▁▁▁'


def test_live_line_redraws_in_place_and_restores_the_cursor(columns):
    terminal, progress, clock = live_progress()

    with progress:
        for done in range(1, 11):
            clock.now += 0.5
            progress.decoded(done, 10, frame(3000))
            progress.draw()
        progress.encoded(10, 10)

    written = terminal.getvalue()
    assert '\n' not in written
    assert ' 50%  0:03 left' in strip_escapes(written)
    assert '100%  encoding' in strip_escapes(written)
    assert written.count('\x1b[?25l') == written.count('\x1b[?25h') == 1
    assert written.endswith('\r\x1b[K\x1b[?25h')


def test_cursor_is_restored_when_decoding_is_interrupted(columns):
    terminal, progress, _ = live_progress()

    with pytest.raises(KeyboardInterrupt):
        with progress:
            progress.decoded(1, 10, frame(3000))
            progress.draw()
            raise KeyboardInterrupt

    assert terminal.getvalue().endswith('\x1b[?25h')


def test_drawing_does_not_block_the_decoder_and_stops_with_it(columns):
    class SlowTerminal(FakeTerminal):
        def flush(self):
            time.sleep(0.05)

    _, progress, _ = live_progress(WaveProgress)
    progress.console.stream = terminal = SlowTerminal()
    started = time.perf_counter()
    for done in range(1, 201):
        progress.decoded(done, 200, frame(3000))
    decoding = time.perf_counter() - started
    time.sleep(0.5)
    progress.clear()
    written = terminal.getvalue()
    time.sleep(0.2)

    # 200 blocking redraws would take 10 seconds
    assert decoding < 2
    assert 1 <= written.count('%') <= 2 + (decoding + 0.6) * WaveProgress.FRAMES_PER_SECOND
    assert terminal.getvalue() == written


def test_closed_terminal_does_not_stop_the_conversion(columns):
    _, progress, _ = live_progress(WaveProgress)
    progress.console.stream.close()

    with progress:
        progress.decoded(1, 2, frame(3000))
        time.sleep(0.05)
        progress.decoded(2, 2, frame(3000))


@pytest.mark.parametrize('unicode', [True, False])
@pytest.mark.parametrize('width', [1, 5, 12, 20, 40, 80, 300])
@pytest.mark.parametrize('indent', [2, 15])
def test_live_line_never_wraps(columns, width, indent, unicode):
    columns(width)
    terminal, progress, clock = live_progress(indent=indent, unicode=unicode)

    with progress:
        for done in range(1, 21):
            clock.now += 700
            progress.decoded(done, 20, frame(3000))
            progress.draw()

    for drawn in strip_escapes(terminal.getvalue()).split('\r'):
        assert len(drawn) < width


def test_flow_breaks_between_parts_only_on_a_terminal(columns):
    columns(20)
    stream = io.StringIO()
    parts = ('DPM 6000', '', 'Ann Smith', 'QP 16 kHz')

    narrow = Console(stream, THEMES['slate'], interactive=True).flow(2, *parts)
    redirected = Console(stream, THEMES['slate']).flow(2, *parts)

    assert narrow == ['DPM 6000', 'Ann Smith', 'QP 16 kHz']
    assert redirected == ['DPM 6000 · Ann Smith · QP 16 kHz']


@pytest.mark.parametrize('seconds, text', [(0, '0:00'), (75.9, '1:15'), (3725, '1:02:05')])
def test_format_duration(seconds, text):
    assert format_duration(seconds) == text


@pytest.mark.parametrize('size, text', [
    (999, '999 B'), (1000, '1.0 kB'), (999_949, '999.9 kB'), (999_960, '1.0 MB'),
    (12_300_000, '12.3 MB'), (5_000_000_000_000, '5000.0 GB'),
])
def test_format_size(size, text):
    assert format_size(size) == text


def test_theme_preview_names_every_theme():
    stream = io.StringIO()

    ds2_ui.print_theme_preview(Console(stream, THEMES['slate']))

    for theme in THEMES.values():
        assert f'  {theme.name}\n' in stream.getvalue()
