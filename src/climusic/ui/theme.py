"""Curses color pair manager with dynamic xterm-256 theme and chafa pair pool."""

from __future__ import annotations

import curses
from collections import OrderedDict

from climusic.cover import DEFAULT_THEME
from climusic.models import ThemeColors

PAIR_ACCENT = 1
PAIR_SECONDARY = 2
PAIR_MUTED = 3
PAIR_SELECTED = 4
PAIR_TAB_ACTIVE = 5
PAIR_BADGE = 6
PAIR_BORDER = 7
PAIR_ERROR = 8
PAIR_SUCCESS = 9

_ART_PAIR_START = 20
_MAX_ART_PAIRS = 1500


def _xterm256_to_basic(color_idx: int) -> int:
    """Fallback mapping from xterm-256 index to 8 basic curses colors."""
    if color_idx < 0:
        return -1
    if color_idx < 8:
        return color_idx
    if color_idx < 16:
        return color_idx - 8
    if color_idx >= 232:
        return curses.COLOR_WHITE if color_idx >= 244 else curses.COLOR_BLACK
    c = color_idx - 16
    r = c // 36
    g = (c % 36) // 6
    b = c % 6
    br = 1 if r >= 3 else 0
    bg = 1 if g >= 3 else 0
    bb = 1 if b >= 3 else 0
    table = {
        (0, 0, 0): curses.COLOR_BLACK,
        (1, 0, 0): curses.COLOR_RED,
        (0, 1, 0): curses.COLOR_GREEN,
        (1, 1, 0): curses.COLOR_YELLOW,
        (0, 0, 1): curses.COLOR_BLUE,
        (1, 0, 1): curses.COLOR_MAGENTA,
        (0, 1, 1): curses.COLOR_CYAN,
        (1, 1, 1): curses.COLOR_WHITE,
    }
    return table[(br, bg, bb)]


class ThemeManager:
    """Manages curses color pairs for UI chrome and dynamic chafa cover art."""

    def __init__(self) -> None:
        self.has_colors = False
        self.supports_256 = False
        self.max_pairs = 0
        self.current_theme: ThemeColors = DEFAULT_THEME
        self._art_pairs: OrderedDict[tuple[int, int], int] = OrderedDict()
        self._next_art_pair = _ART_PAIR_START

    def init_curses(self) -> None:
        """Initialize curses color subsystem after curses.wrapper starts."""
        self.has_colors = curses.has_colors()
        if not self.has_colors:
            return
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        self.supports_256 = curses.COLORS >= 256
        self.max_pairs = max(0, curses.COLOR_PAIRS - 1)
        self.apply_theme(self.current_theme)

    def _safe_color(self, idx: int) -> int:
        if idx < 0:
            return -1
        if self.supports_256 and idx < curses.COLORS:
            return idx
        return _xterm256_to_basic(idx)

    def apply_theme(self, theme: ThemeColors) -> None:
        """Update base UI color pairs from a ThemeColors object."""
        self.current_theme = theme
        if not self.has_colors:
            return

        r, g, b = theme.accent_rgb
        luminance = 0.299 * r + 0.587 * g + 0.114 * b
        contrast_fg = self._safe_color(16 if luminance >= 130 else 231)

        accent = self._safe_color(theme.accent_256)
        secondary = self._safe_color(theme.secondary_256)
        muted = self._safe_color(theme.muted_256)
        badge_bg = self._safe_color(236) if self.supports_256 else -1
        border = self._safe_color(239) if self.supports_256 else curses.COLOR_WHITE
        err = self._safe_color(203) if self.supports_256 else curses.COLOR_RED
        ok = self._safe_color(114) if self.supports_256 else curses.COLOR_GREEN

        pairs = (
            (PAIR_ACCENT, accent, -1),
            (PAIR_SECONDARY, secondary, -1),
            (PAIR_MUTED, muted, -1),
            (PAIR_SELECTED, contrast_fg, accent),
            (PAIR_TAB_ACTIVE, contrast_fg, accent),
            (PAIR_BADGE, accent, badge_bg),
            (PAIR_BORDER, border, -1),
            (PAIR_ERROR, err, -1),
            (PAIR_SUCCESS, ok, -1),
        )
        for pair_id, fg, bg in pairs:
            if pair_id <= self.max_pairs:
                try:
                    curses.init_pair(pair_id, fg, bg)
                except curses.error:
                    pass

    def attr(self, pair_id: int, extra: int = 0) -> int:
        if not self.has_colors or pair_id > self.max_pairs:
            return extra
        return curses.color_pair(pair_id) | extra

    def art_attr(self, fg: int, bg: int) -> int:
        """Get or allocate a curses color_pair attribute for a chafa cell."""
        if not self.has_colors or self.max_pairs < _ART_PAIR_START:
            return 0
        sfg = self._safe_color(fg)
        sbg = self._safe_color(bg)
        if sfg == -1 and sbg == -1:
            return 0

        key = (sfg, sbg)
        pair_id = self._art_pairs.get(key)
        if pair_id is not None:
            self._art_pairs.move_to_end(key)
            return curses.color_pair(pair_id)

        limit = min(self.max_pairs, _ART_PAIR_START + _MAX_ART_PAIRS - 1)
        if self._next_art_pair <= limit:
            pair_id = self._next_art_pair
            self._next_art_pair += 1
        elif self._art_pairs:
            _, pair_id = self._art_pairs.popitem(last=False)
        else:
            return 0

        try:
            curses.init_pair(pair_id, sfg, sbg)
        except curses.error:
            return 0
        self._art_pairs[key] = pair_id
        return curses.color_pair(pair_id)
