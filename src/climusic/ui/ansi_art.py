"""ANSI SGR parser for chafa output and safe curses cell renderer."""

from __future__ import annotations

import curses
import re
from typing import TYPE_CHECKING

from climusic.cover import rgb_to_xterm256

if TYPE_CHECKING:
    from climusic.ui.theme import ThemeManager

# Matches CSI escape sequences like ESC[38;5;196;48;5;232m or ESC[?25h
_CSI_RE = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z])")

AnsiCell = tuple[str, int, int]  # (character, fg_256_or_-1, bg_256_or_-1)
AnsiGrid = list[list[AnsiCell]]


def parse_ansi_art(ansi_text: str) -> AnsiGrid:
    """Parse ANSI SGR styled text (such as chafa output) into a 2D cell grid."""
    grid: AnsiGrid = []
    fg = -1
    bg = -1
    reverse = False

    for raw_line in ansi_text.splitlines():
        row: list[AnsiCell] = []
        pos = 0
        for match in _CSI_RE.finditer(raw_line):
            start, end = match.span()
            if start > pos:
                eff_fg, eff_bg = (bg, fg) if reverse else (fg, bg)
                for ch in raw_line[pos:start]:
                    if ch >= " ":
                        row.append((ch, eff_fg, eff_bg))

            params_str, final_char = match.group(1), match.group(2)
            if final_char == "m":
                fg, bg, reverse = _apply_sgr(params_str, fg, bg, reverse)
            pos = end

        if pos < len(raw_line):
            eff_fg, eff_bg = (bg, fg) if reverse else (fg, bg)
            for ch in raw_line[pos:]:
                if ch >= " ":
                    row.append((ch, eff_fg, eff_bg))

        grid.append(row)
    return grid


def _apply_sgr(params_str: str, fg: int, bg: int, reverse: bool) -> tuple[int, int, bool]:
    if not params_str:
        return -1, -1, False

    codes: list[int] = []
    for part in params_str.split(";"):
        if not part:
            codes.append(0)
        elif part.isdigit():
            codes.append(int(part))

    i = 0
    n = len(codes)
    while i < n:
        code = codes[i]
        if code == 0:
            fg, bg, reverse = -1, -1, False
        elif code == 7:
            reverse = True
        elif code == 27:
            reverse = False
        elif 30 <= code <= 37:
            fg = code - 30
        elif 40 <= code <= 47:
            bg = code - 40
        elif 90 <= code <= 97:
            fg = (code - 90) + 8
        elif 100 <= code <= 107:
            bg = (code - 100) + 8
        elif code == 39:
            fg = -1
        elif code == 49:
            bg = -1
        elif code in (38, 48) and i + 1 < n:
            mode = codes[i + 1]
            if mode == 5 and i + 2 < n:
                color_val = codes[i + 2]
                if code == 38:
                    fg = color_val
                else:
                    bg = color_val
                i += 2
            elif mode == 2 and i + 4 < n:
                color_val = rgb_to_xterm256(codes[i + 2], codes[i + 3], codes[i + 4])
                if code == 38:
                    fg = color_val
                else:
                    bg = color_val
                i += 4
        i += 1

    return fg, bg, reverse


def draw_ansi_grid(
    win: curses.window,
    grid: AnsiGrid,
    top: int,
    left: int,
    max_h: int,
    max_w: int,
    theme: ThemeManager,
) -> None:
    """Draw a parsed ANSI cell grid into a curses window without overflowing."""
    win_h, win_w = win.getmaxyx()
    for row_idx, row in enumerate(grid[:max_h]):
        y = top + row_idx
        if y < 0 or y >= win_h:
            continue
        for col_idx, (ch, fg, bg) in enumerate(row[:max_w]):
            x = left + col_idx
            if x < 0 or x >= win_w:
                continue
            if y == win_h - 1 and x == win_w - 1:
                continue
            attr = theme.art_attr(fg, bg)
            try:
                win.addstr(y, x, ch, attr)
            except curses.error:
                pass
