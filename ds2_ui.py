"""
Terminal interface for the DS2 converter
========================================
Colour themes, terminal capability detection and the live progress line.

Everything here is presentation: it never touches the audio. Output degrades in
steps. Without a terminal there is no colour and no animation, without a Unicode
encoding the waveform becomes a plain ASCII bar, and body text always keeps the
terminal's own foreground colour so it stays readable on any background.
"""

import math
import os
import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional, TextIO, Tuple

import numpy as np

RGB = Tuple[int, int, int]

# =============================================================================
# Untrusted text
# =============================================================================

_ESCAPED_CATEGORIES = frozenset({'Cc', 'Cf', 'Zl', 'Zp', 'Co', 'Cs'})


def _escape_char(c: str) -> str:
    code = ord(c)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def sanitize_for_terminal(text: str) -> str:
    """
    Escape control, format and separator characters before printing.

    DS2 header strings are untrusted. Beyond C0/C1 controls, bidi overrides and
    zero-width characters (Cf) can reorder or hide text, and line/paragraph
    separators (Zl, Zp) can break a line. Private-use and surrogate code points
    (Co, Cs) are escaped too so they cannot render as arbitrary glyphs.
    """
    return ''.join(
        _escape_char(c) if unicodedata.category(c) in _ESCAPED_CATEGORIES else c
        for c in text
    )


# =============================================================================
# Themes
# =============================================================================

@dataclass(frozen=True)
class Theme:
    """
    Colours for one terminal background.

    accent, muted, success, warning and error carry text and keep a contrast ratio
    of at least 4.5:1 on the background they are made for. track draws the part of
    the waveform that is not decoded yet and is deliberately quieter.
    """
    name: str
    description: str
    background: str  # 'dark', 'light' or 'any'
    colors: Dict[str, RGB]


def _palette(accent: int, muted: int, track: int,
             success: int, warning: int, error: int) -> Dict[str, RGB]:
    values = dict(accent=accent, muted=muted, track=track,
                  success=success, warning=warning, error=error)
    return {role: (v >> 16, v >> 8 & 0xFF, v & 0xFF) for role, v in values.items()}


THEMES: Dict[str, Theme] = {theme.name: theme for theme in (
    Theme('slate', 'Steel blue, for dark terminals', 'dark',
          _palette(0x8AB4D8, 0x9AA5B1, 0x4A5563, 0x8FC1A0, 0xE0BE7E, 0xE59A94)),
    Theme('forest', 'Soft sea green, for dark terminals', 'dark',
          _palette(0x86C5B4, 0x9DAAA2, 0x46544D, 0xA9CC8C, 0xDDC07F, 0xE39C8E)),
    Theme('ember', 'Warm copper, for dark terminals and late hours', 'dark',
          _palette(0xE3A877, 0xB0A499, 0x574D45, 0xA8C490, 0xE6CB7D, 0xE88F86)),
    Theme('orchid', 'Muted violet, for dark terminals', 'dark',
          _palette(0xC3A6DC, 0xA8A2B3, 0x514B5C, 0x94C4A8, 0xDFC184, 0xE8989F)),
    Theme('daylight', 'Deep blue, for light terminals', 'light',
          _palette(0x1F5F99, 0x5B6570, 0xB4BCC5, 0x2B6E47, 0x855400, 0xA8322A)),
    Theme('mono', 'No colour, only bold and dim', 'any', {}),
)}

AUTO_THEME = 'auto'

# Fallbacks for terminals that only have the 16 standard colours. None keeps the
# default foreground, because bright black is unreadable in many of those palettes.
_ANSI16 = {
    'dark': dict(accent=36, muted=None, track=90, success=32, warning=33, error=31),
    'light': dict(accent=34, muted=None, track=37, success=32, warning=35, error=31),
}


def pick_theme(name: str, env: Mapping[str, str]) -> Theme:
    """
    Resolve a theme name. 'auto' picks daylight on a light background, else slate.

    The background is known only when the terminal sets COLORFGBG ("fg;bg").
    """
    if name != AUTO_THEME:
        return THEMES[name]
    background = env.get('COLORFGBG', '').rpartition(';')[2]
    return THEMES['daylight' if background in ('7', '15') else 'slate']


# =============================================================================
# Terminal capabilities
# =============================================================================

NO_COLOR, ANSI_16, ANSI_256, TRUECOLOR = 0, 16, 256, 1 << 24


def _enable_windows_escapes(stream: TextIO) -> bool:
    """Turn on escape sequence processing for a Windows console handle."""
    import ctypes
    import msvcrt
    enable_virtual_terminal = 0x0004
    try:
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
    except (OSError, ValueError):
        return False
    kernel32 = ctypes.windll.kernel32
    mode = ctypes.c_uint32()
    if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    if mode.value & enable_virtual_terminal:
        return True
    return bool(kernel32.SetConsoleMode(handle, mode.value | enable_virtual_terminal))


def supports_escapes(stream: TextIO, env: Mapping[str, str]) -> bool:
    """True if stream is an interactive terminal that understands escape sequences."""
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if env.get('TERM') == 'dumb':
        return False
    return _enable_windows_escapes(stream) if os.name == 'nt' else True


def color_depth(env: Mapping[str, str], windows: bool = os.name == 'nt') -> int:
    """Number of colours to use on a terminal that supports escape sequences."""
    if env.get('NO_COLOR'):
        return NO_COLOR
    term = env.get('TERM', '')
    # Every Windows console that accepts escape sequences also accepts 24-bit colour.
    if env.get('COLORTERM') in ('truecolor', '24bit') or 'direct' in term or windows:
        return TRUECOLOR
    return ANSI_256 if '256color' in term else ANSI_16


def _to_ansi256(color: RGB) -> int:
    """Nearest entry of the xterm 6x6x6 cube or grey ramp."""
    steps = (0, 95, 135, 175, 215, 255)
    cube = [min(range(6), key=lambda i: abs(steps[i] - c)) for c in color]
    grey = min(23, max(0, round((sum(color) / 3 - 8) / 10)))

    def distance(candidate: RGB) -> int:
        return sum((a - b) ** 2 for a, b in zip(candidate, color))

    cube_color = (steps[cube[0]], steps[cube[1]], steps[cube[2]])
    grey_level = 8 + 10 * grey
    if distance((grey_level, grey_level, grey_level)) < distance(cube_color):
        return 232 + grey
    return 16 + 36 * cube[0] + 6 * cube[1] + cube[2]


def _mix(a: RGB, b: RGB, amount: float) -> RGB:
    return tuple(round(x + (y - x) * amount) for x, y in zip(a, b))  # type: ignore[return-value]


# =============================================================================
# Formatting
# =============================================================================

def format_duration(seconds: float) -> str:
    """Format seconds as M:SS, or H:MM:SS from one hour."""
    minutes, s = divmod(int(seconds), 60)
    h, m = divmod(minutes, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_size(size: int) -> str:
    """Format a byte count with a decimal unit."""
    if size < 1000:
        return f"{size} B"
    value = float(size)
    for unit in ('kB', 'MB', 'GB'):
        value /= 1000
        if value < 999.95 or unit == 'GB':
            break
    return f"{value:.1f} {unit}"


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"


# =============================================================================
# Console
# =============================================================================

_UNICODE_GLYPHS = dict(ok='✓', fail='×', warn='!', dot='·', arrow='→', bars='▁▂▃▄▅▆▇█', rest='▁')
_ASCII_GLYPHS = dict(ok='+', fail='x', warn='!', dot='-', arrow='->', bars='########', rest='.')

MAX_WIDTH = 78


class Console:
    """Writes styled lines to one output stream."""

    def __init__(self, stream: TextIO, theme: Theme, depth: int = NO_COLOR,
                 animate: bool = False, unicode: bool = True,
                 interactive: bool = False) -> None:
        self.stream = stream
        self.interactive = interactive
        self.theme = theme
        self.depth = depth
        self.animate = animate
        self.glyphs = dict(_UNICODE_GLYPHS if unicode else _ASCII_GLYPHS)
        if unicode and (depth == NO_COLOR or theme.name == 'mono'):
            # Height alone cannot separate silence from "not decoded yet".
            self.glyphs['rest'] = '·'

    @classmethod
    def detect(cls, theme: str = AUTO_THEME, animate: bool = True,
               stream: Optional[TextIO] = None,
               env: Optional[Mapping[str, str]] = None) -> 'Console':
        """Build a console that matches what the stream can display."""
        stream = sys.stdout if stream is None else stream
        env = os.environ if env is None else env
        escapes = supports_escapes(stream, env)
        try:
            ''.join(_UNICODE_GLYPHS.values()).encode(getattr(stream, 'encoding', None) or 'utf-8')
            unicode = True
        except (UnicodeEncodeError, LookupError):
            unicode = False
        return cls(stream, pick_theme(theme, env),
                   depth=color_depth(env) if escapes else NO_COLOR,
                   animate=animate and escapes, unicode=unicode, interactive=escapes)

    def paint(self, text: str, role: str, bold: bool = False,
              fade: float = 0.0) -> str:
        """
        Colour text with a theme role. fade blends it toward the track colour.

        The text is not escaped here; sanitize untrusted strings first.
        """
        if self.depth == NO_COLOR or not text:
            return text
        codes = ['1'] if bold else []
        color = self.theme.colors.get(role)
        if color is None:
            if role in ('muted', 'track'):
                codes.append('2')
        elif self.depth == TRUECOLOR:
            if fade:
                color = _mix(color, self.theme.colors['track'], fade)
            codes.append('38;2;%d;%d;%d' % color)
        elif self.depth == ANSI_256:
            codes.append(f'38;5;{_to_ansi256(color)}')
        else:
            code = _ANSI16[self.theme.background][role]
            if code is not None:
                codes.append(str(code))
        return f"\x1b[{';'.join(codes)}m{text}\x1b[0m" if codes else text

    def line(self, text: str = '') -> None:
        print(text, file=self.stream, flush=True)

    def field(self, label: str, value: str) -> None:
        """Print an aligned label and value. The value is escaped."""
        self.line(f"  {self.paint(f'{label:<8}', 'muted')} {sanitize_for_terminal(value)}")

    def status(self, kind: str, text: str, indent: int = 2) -> None:
        """Print a message behind a coloured mark: 'ok', 'warn' or 'fail'. It is escaped."""
        role = {'ok': 'success', 'warn': 'warning', 'fail': 'error'}[kind]
        mark = self.paint(self.glyphs[kind], role, bold=True)
        self.line(f"{' ' * indent}{mark} {sanitize_for_terminal(text)}")

    def flow(self, indent: int, *parts: str) -> List[str]:
        """
        Escape the non-empty parts and join them with separator dots.

        On a narrow terminal the result is broken between parts instead of in the
        middle of a word. Redirected output always stays on one line.
        """
        width = self.width() - indent if self.interactive else math.inf
        separator = f" {self.glyphs['dot']} "
        lines: List[str] = []
        for part in (sanitize_for_terminal(part) for part in parts if part):
            if lines and len(lines[-1]) + len(separator) + len(part) <= width:
                lines[-1] += separator + part
            else:
                lines.append(part)
        return lines

    def width(self) -> int:
        """Usable columns. The last one stays free so that no line wraps."""
        return min(shutil.get_terminal_size().columns - 1, MAX_WIDTH)


# =============================================================================
# Progress
# =============================================================================

class WaveProgress:
    """
    A progress bar that draws the recording's own waveform as it is decoded.

    Each column covers a fixed slice of the recording and its height is that slice's
    loudness, so the line only ever grows from left to right. The column being
    decoded breathes slowly to show that work continues between percent changes.
    There is no blinking and nothing loops across the screen.

    Drawing runs on its own thread. A console call can block for many milliseconds
    on a busy machine, and the decoder should not wait for it.
    """

    BINS = 240
    MAX_COLUMNS = 44
    FRAMES_PER_SECOND = 12
    BREATH_SECONDS = 2.4
    ETA_AFTER_SECONDS = 1.0
    # Loudness range mapped to the bar heights, in dB relative to full scale
    FLOOR_DB, CEILING_DB = -54.0, -12.0

    def __init__(self, console: Console, indent: int = 2,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.console = console
        self.indent = indent
        self._clock = clock
        self._energy = [0.0] * self.BINS
        self._count = [0] * self.BINS
        self._started = clock()
        self._fraction = 0.0
        self._live = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> 'WaveProgress':
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.clear()

    def decoded(self, done: int, total: int, samples: np.ndarray) -> None:
        """Record a decoded frame. Matches ds2_decoder.FrameProgress."""
        if not self.console.animate:
            return
        # int16 squares overflow, so the sum is taken in floating point
        values = samples.astype(np.float32)
        energy = float(np.dot(values, values))
        first = (done - 1) * self.BINS // total
        for i in range(first, max(first + 1, done * self.BINS // total)):
            self._energy[i] += energy
            self._count[i] += len(samples)
        self._fraction = done / total
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def encoded(self, done: int, total: int) -> None:
        """Track the encoding step. The line is removed once it completes."""
        if done == total:
            self.clear()

    def clear(self) -> None:
        """Stop drawing, erase the live line and give the cursor back."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        if self._live:
            self._erase()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self.draw()
                self._stop.wait(1 / self.FRAMES_PER_SECOND)
        except (OSError, ValueError):
            # The terminal was closed. The conversion itself can still finish.
            self._live = False

    def waveform(self, columns: int, fraction: float = 1.0, fade: float = 0.0) -> str:
        """Render the waveform, with columns past fraction drawn as the empty track."""
        console = self.console
        bars = console.glyphs['bars']
        played = min(columns, math.ceil(fraction * columns))
        text = ''.join(bars[self._level(c, columns)] for c in range(played))
        head = ''
        if fraction < 1.0:
            text, head = text[:-1], text[-1:]
        return (console.paint(text, 'accent') + console.paint(head, 'accent', fade=fade)
                + console.paint(console.glyphs['rest'] * (columns - played), 'track'))

    def final_columns(self) -> int:
        """Columns available for the finished waveform."""
        return max(1, min(self.MAX_COLUMNS, self.console.width() - self.indent))

    def _level(self, column: int, columns: int) -> int:
        first = column * self.BINS // columns
        last = max(first + 1, (column + 1) * self.BINS // columns)
        count = sum(self._count[first:last])
        if not count:
            return 0
        rms = math.sqrt(sum(self._energy[first:last]) / count) / 32768
        if rms <= 0:
            return 0
        position = (20 * math.log10(rms) - self.FLOOR_DB) / (self.CEILING_DB - self.FLOOR_DB)
        return min(7, max(0, int(position * 8)))

    def _remaining(self, fraction: float) -> str:
        elapsed = self._clock() - self._started
        if elapsed < self.ETA_AFTER_SECONDS:
            return ''
        return f"{format_duration(math.ceil(elapsed / fraction - elapsed))} left"

    def draw(self) -> None:
        """Draw the current state over the previous one."""
        now = self._clock()
        fraction = self._fraction
        note = 'encoding' if fraction >= 1.0 else self._remaining(fraction)
        # The size is read on every draw so a resized window never wraps the line.
        available = self.console.width() - self.indent
        percent = f"{int(fraction * 100):3d}%"
        if available < len(percent):
            if self._live:
                self._erase()
            return
        columns = min(self.MAX_COLUMNS, available - len(percent) - 2)
        phase = (now - self._started) / self.BREATH_SECONDS
        fade = 0.3 * (1 - math.cos(2 * math.pi * phase))

        parts = []
        if columns >= 8:
            parts.append(self.waveform(columns, fraction, fade))
            available -= columns + 2
        parts.append(percent)
        available -= len(percent) + 2
        if note and len(note) <= available:
            parts.append(self.console.paint(note, 'muted'))

        prefix = '' if self._live else '\x1b[?25l'
        self._live = True
        self._write(f"{prefix}\r{' ' * self.indent}{'  '.join(parts)}\x1b[K")

    def _erase(self) -> None:
        self._live = False
        self._write('\r\x1b[K\x1b[?25h')

    def _write(self, text: str) -> None:
        self.console.stream.write(text)
        self.console.stream.flush()


# =============================================================================
# Theme preview
# =============================================================================

def print_theme_preview(console: Console) -> None:
    """Show every theme with the colours it uses for real output."""
    # A short spoken phrase: two bursts with a pause between them
    shape: List[float] = [0.02, 0.1, 0.3, 0.5, 0.35, 0.6, 0.4, 0.2, 0.05, 0.01,
                          0.01, 0.08, 0.25, 0.55, 0.45, 0.3, 0.12, 0.03]
    for theme in THEMES.values():
        sample = Console(console.stream, theme, console.depth,
                         unicode=console.glyphs['ok'] == _UNICODE_GLYPHS['ok'])
        wave = WaveProgress(sample)
        for i in range(wave.BINS):
            wave._energy[i] = (shape[i * len(shape) // wave.BINS] * 12000) ** 2
            wave._count[i] = 1
        sample.line()
        sample.line(f"  {sample.paint(theme.name, 'accent', bold=True)}")
        sample.line(f"  {sample.paint(theme.description, 'muted')}")
        marks = '  '.join(
            sample.paint(f"{sample.glyphs[kind]} {word}", role)
            for kind, word, role in (('ok', 'done', 'success'), ('warn', 'warning', 'warning'),
                                     ('fail', 'failed', 'error')))
        sample.line(f"  {wave.waveform(30, 0.7)}   70%   {marks}")
    console.line()
