"""TUI view renderers inspired by Kew's clean minimal aesthetic."""

from __future__ import annotations

import curses
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from climusic.library import LibraryNode, SearchResult
from climusic.models import LibraryMode, LibrarySort, PlaybackSnapshot, RepeatMode, Track
from climusic.ui.ansi_art import AnsiGrid, draw_ansi_grid
from climusic.ui.theme import (
    PAIR_ACCENT,
    PAIR_BADGE,
    PAIR_BORDER,
    PAIR_ERROR,
    PAIR_MUTED,
    PAIR_SECONDARY,
    PAIR_SELECTED,
    PAIR_SUCCESS,
    PAIR_TAB_ACTIVE,
    ThemeManager,
)

VIEW_NOW_PLAYING = 0
VIEW_QUEUE = 1
VIEW_LIBRARY = 2
VIEW_SEARCH = 3

TAB_LABELS = (
    ("1", "Reproduciendo"),
    ("2", "Cola"),
    ("3", "Biblioteca"),
    ("4", "Buscar"),
)

FALLBACK_ART = (
    "┌──────────────────────┐",
    "│                      │",
    "│         ╭───╮        │",
    "│         │ ♫ │        │",
    "│       ╭─╯   │        │",
    "│      (●)   ╭╯        │",
    "│           (●)        │",
    "│                      │",
    "│     c l i m u s i c  │",
    "└──────────────────────┘",
)


def display_width(text: str) -> int:
    """Estimate terminal column width accounting for wide Unicode glyphs."""
    w = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def truncate(text: str, max_width: int) -> str:
    """Truncate text cleanly to fit inside max_width terminal columns."""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    out: list[str] = []
    used = 0
    limit = max_width - 1
    for ch in text:
        ch_w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + ch_w > limit:
            break
        out.append(ch)
        used += ch_w
    return "".join(out) + "…"


def format_time(seconds: float) -> str:
    """Format seconds as MM:SS or H:MM:SS."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def safe_addstr(win: curses.window, y: int, x: int, text: str, attr: int = 0, max_w: int | None = None) -> None:
    """Safely write text to a curses window without raising out-of-bounds errors."""
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    if x < 0:
        text = text[-x:]
        x = 0
    avail = w - x
    if max_w is not None:
        avail = min(avail, max_w)
    if y == h - 1:
        avail = min(avail, w - x - 1)
    if avail <= 0:
        return
    clipped = truncate(text, avail)
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def draw_hline(win: curses.window, y: int, x: int, width: int, ch: str, attr: int) -> None:
    if width <= 0:
        return
    safe_addstr(win, y, x, ch * width, attr, max_w=width)


def draw_progress_bar(
    win: curses.window,
    y: int,
    x: int,
    width: int,
    position: float,
    duration: float,
    theme: ThemeManager,
) -> None:
    """Render a Kew-style progress bar: MM:SS ━━━━━●───── MM:SS."""
    left_time = format_time(position)
    right_time = format_time(duration)
    bar_width = width - len(left_time) - len(right_time) - 4
    if bar_width < 6:
        safe_addstr(win, y, x, f"{left_time} / {right_time}", theme.attr(PAIR_MUTED), max_w=width)
        return

    ratio = min(1.0, max(0.0, position / duration)) if duration > 0 else 0.0
    filled = int(round(ratio * (bar_width - 1)))

    safe_addstr(win, y, x, left_time, theme.attr(PAIR_MUTED))
    bar_x = x + len(left_time) + 2
    if filled > 0:
        safe_addstr(win, y, bar_x, "━" * filled, theme.attr(PAIR_ACCENT, curses.A_BOLD))
    safe_addstr(win, y, bar_x + filled, "●", theme.attr(PAIR_ACCENT, curses.A_BOLD))
    rem = bar_width - filled - 1
    if rem > 0:
        safe_addstr(win, y, bar_x + filled + 1, "─" * rem, theme.attr(PAIR_MUTED))
    safe_addstr(win, y, bar_x + bar_width + 2, right_time, theme.attr(PAIR_MUTED))


@dataclass
class RenderContext:
    """All state needed to render a frame."""

    active_view: int
    snapshot: PlaybackSnapshot
    current_track: Track | None
    up_next: Track | None
    queue_tracks: Sequence[Track]
    queue_current_idx: int
    queue_cursor: int
    shuffle: bool
    repeat: RepeatMode
    cover_grid: AnsiGrid | None
    has_native_cover: bool
    show_cover: bool
    library_root: Path
    library_mode: LibraryMode
    library_sort: LibrarySort
    library_crumbs: Sequence[str]
    library_nodes: Sequence[LibraryNode]
    library_cursor: int
    indexing_progress: tuple[int, int] | None
    search_query: str
    search_focused: bool
    search_results: Sequence[SearchResult]
    search_cursor: int
    status_message: str
    status_is_error: bool
    show_help: bool
    lyrics_window: tuple[str, str, str] | None = None


def _clear_window_preserving_box(win: curses.window, h: int, w: int, box: tuple[int, int, int, int]) -> None:
    """Clear window cells outside the protected native-graphics cover rectangle."""
    by, bx, bw, bh = box
    y_end = by + bh
    x_end = bx + bw
    for y in range(h):
        max_col = w - 1 if y == h - 1 else w
        if by <= y < y_end:
            if bx > 0:
                safe_addstr(win, y, 0, " " * min(bx, max_col), 0, max_w=min(bx, max_col))
            if x_end < max_col:
                rem = max_col - x_end
                safe_addstr(win, y, x_end, " " * rem, 0, max_w=rem)
        else:
            safe_addstr(win, y, 0, " " * max_col, 0, max_w=max_col)


def render_frame(
    win: curses.window,
    ctx: RenderContext,
    theme: ThemeManager,
    preserve_cover_box: tuple[int, int, int, int] | None = None,
) -> None:
    """Render the full TUI frame, optionally preserving native pixel graphics cells."""
    h, w = win.getmaxyx()
    if preserve_cover_box is not None and ctx.active_view == VIEW_NOW_PLAYING and not ctx.show_help:
        _clear_window_preserving_box(win, h, w, preserve_cover_box)
    else:
        win.erase()

    if h < 10 or w < 36:
        safe_addstr(win, h // 2, 2, "Terminal demasiado pequeña (mín. 36x10)", theme.attr(PAIR_ERROR))
        win.noutrefresh()
        return

    _render_header(win, ctx, theme, w)

    footer_h = 2 if ctx.active_view == VIEW_NOW_PLAYING else 3
    body_top = 2
    body_h = max(1, h - body_top - footer_h)

    if ctx.active_view == VIEW_NOW_PLAYING:
        _render_now_playing(win, ctx, theme, body_top, body_h, w)
    elif ctx.active_view == VIEW_QUEUE:
        _render_queue(win, ctx, theme, body_top, body_h, w)
    elif ctx.active_view == VIEW_LIBRARY:
        _render_library(win, ctx, theme, body_top, body_h, w)
    elif ctx.active_view == VIEW_SEARCH:
        _render_search(win, ctx, theme, body_top, body_h, w)

    _render_footer(win, ctx, theme, h - footer_h, footer_h, w)

    if ctx.show_help:
        _render_help_overlay(win, theme, h, w)

    win.noutrefresh()


def _render_header(win: curses.window, ctx: RenderContext, theme: ThemeManager, w: int) -> None:
    x = 2
    for idx, (num, label) in enumerate(TAB_LABELS):
        text = f" {num} {label} "
        if idx == VIEW_QUEUE and ctx.queue_tracks:
            text = f" {num} {label} ({len(ctx.queue_tracks)}) "
        if idx == ctx.active_view:
            safe_addstr(win, 0, x, text, theme.attr(PAIR_TAB_ACTIVE, curses.A_BOLD))
        else:
            safe_addstr(win, 0, x, text, theme.attr(PAIR_MUTED))
        x += display_width(text) + 1

    right = f"Vol {ctx.snapshot.volume:>3d}%  ? Ayuda"
    rx = w - display_width(right) - 2
    if rx > x + 2:
        safe_addstr(win, 0, rx, right, theme.attr(PAIR_MUTED))

    draw_hline(win, 1, 1, w - 2, "─", theme.attr(PAIR_BORDER))


def _compute_scroll(cursor: int, total: int, visible_rows: int) -> int:
    if total <= visible_rows or visible_rows <= 0:
        return 0
    half = visible_rows // 2
    offset = max(0, cursor - half)
    return min(offset, total - visible_rows)


def compute_cover_dimensions(body_h: int, w: int) -> tuple[int, int]:
    """Compute target (cover_w, cover_h) in terminal cells for crisp high-res display."""
    if w >= 66 and body_h >= 12:
        cover_h = max(10, min(body_h - 2, 26, (w // 2 - 4) // 2))
        cover_w = cover_h * 2
        return cover_w, cover_h
    if body_h >= 15 and w >= 40:
        cover_h = max(8, min(body_h - 9, 16))
        cover_w = min(w - 6, cover_h * 2)
        return cover_w, cover_h
    return 0, 0


def compute_cover_box(term_h: int, term_w: int, show_cover: bool = True) -> tuple[int, int, int, int]:
    """Return exact (art_y, art_x, cover_w, cover_h) for the Now Playing cover art."""
    if not show_cover or term_h < 10 or term_w < 36:
        return (0, 0, 0, 0)
    top = 2
    body_h = max(1, term_h - 4)
    cover_w, cover_h = compute_cover_dimensions(body_h, term_w)
    if cover_w <= 0 or cover_h <= 0:
        return (0, 0, 0, 0)
    side_by_side = term_w >= 66 and body_h >= 12
    if side_by_side:
        pad_x = max(3, (term_w - min(term_w - 4, cover_w + 54)) // 2)
        art_top = top + max(1, (body_h - max(cover_h, 11)) // 2)
        return (art_top, pad_x, cover_w, cover_h)
    if body_h >= 16:
        art_x = max(2, (term_w - cover_w) // 2)
        return (top + 1, art_x, cover_w, cover_h)
    return (0, 0, 0, 0)


def _render_now_playing(
    win: curses.window,
    ctx: RenderContext,
    theme: ThemeManager,
    top: int,
    body_h: int,
    w: int,
) -> None:
    track = ctx.current_track
    side_by_side = w >= 66 and body_h >= 12
    art_y, art_x, cover_w, cover_h = compute_cover_box(top + body_h + 2, w, ctx.show_cover)

    has_lyrics = ctx.lyrics_window is not None
    info_block_h = 16 if has_lyrics else 11

    if side_by_side:
        pad_x = art_x if cover_w > 0 else max(4, (w - 58) // 2)
        if ctx.show_cover and cover_w > 0:
            if not ctx.has_native_cover:
                _draw_cover_or_fallback(win, ctx.cover_grid, art_y, art_x, cover_h, cover_w, theme)
            info_x = pad_x + cover_w + 4
            info_w = max(24, w - info_x - 3)
        else:
            info_x = pad_x
            info_w = max(24, min(64, w - pad_x * 2))
        info_top = top + max(0, (body_h - info_block_h) // 2)
    else:
        info_x = 3
        info_w = w - 6
        if ctx.show_cover and cover_w > 0 and body_h >= 16:
            if not ctx.has_native_cover:
                _draw_cover_or_fallback(win, ctx.cover_grid, art_y, art_x, cover_h, cover_w, theme)
            info_top = art_y + cover_h + 1
        else:
            info_top = top + max(0, (body_h - info_block_h) // 2)

    y = info_top

    if track is None:
        safe_addstr(win, y, info_x, "No hay ninguna canción en reproducción", theme.attr(PAIR_ACCENT, curses.A_BOLD), info_w)
        safe_addstr(win, y + 2, info_x, "Pulsa [3] para explorar tu biblioteca o [/] para buscar.", theme.attr(PAIR_MUTED), info_w)
        safe_addstr(win, y + 3, info_x, f"Biblioteca: {ctx.library_root}", theme.attr(PAIR_MUTED), info_w)
        return

    if ctx.snapshot.is_paused:
        state_str = "⏸ PAUSADO"
    elif ctx.snapshot.is_playing:
        state_str = "▶ REPRODUCIENDO"
    else:
        state_str = "■ DETENIDO"

    safe_addstr(win, y, info_x, state_str, theme.attr(PAIR_ACCENT, curses.A_BOLD), info_w)
    bx = info_x + display_width(state_str) + 2
    if ctx.shuffle:
        badge = " SHUFFLE "
        safe_addstr(win, y, bx, badge, theme.attr(PAIR_BADGE, curses.A_BOLD))
        bx += len(badge) + 1
    if ctx.repeat != RepeatMode.OFF:
        badge = f" REPEAT:{ctx.repeat.label} "
        safe_addstr(win, y, bx, badge, theme.attr(PAIR_BADGE, curses.A_BOLD))

    y += 2
    safe_addstr(win, y, info_x, track.display_title, theme.attr(PAIR_ACCENT, curses.A_BOLD), info_w)
    y += 1
    safe_addstr(win, y, info_x, track.artist, theme.attr(PAIR_SECONDARY), info_w)
    y += 1
    album_line = f"{track.album} ({track.year})" if track.year > 0 else track.album
    safe_addstr(win, y, info_x, album_line, theme.attr(PAIR_MUTED), info_w)

    if track.audio_info:
        y += 1
        extra = f"{track.audio_info} • {track.genre}" if track.genre else track.audio_info
        safe_addstr(win, y, info_x, extra, theme.attr(PAIR_MUTED), info_w)

    y += 2
    duration = ctx.snapshot.duration if ctx.snapshot.duration > 0 else track.duration
    draw_progress_bar(win, y, info_x, min(info_w, 52), ctx.snapshot.position, duration, theme)

    y += 2
    vol = ctx.snapshot.volume
    vol_slots = 12
    vol_filled = int(round((vol / 100.0) * vol_slots))
    safe_addstr(win, y, info_x, "Vol ", theme.attr(PAIR_MUTED))
    safe_addstr(win, y, info_x + 4, "█" * vol_filled, theme.attr(PAIR_ACCENT))
    safe_addstr(win, y, info_x + 4 + vol_filled, "░" * (vol_slots - vol_filled), theme.attr(PAIR_MUTED))
    safe_addstr(win, y, info_x + 4 + vol_slots + 2, f"{vol}%", theme.attr(PAIR_MUTED))

    if ctx.up_next is not None and y + 2 < top + body_h:
        y += 2
        nxt_label = f"Siguiente: {ctx.up_next.display_title} — {ctx.up_next.artist}"
        safe_addstr(win, y, info_x, nxt_label, theme.attr(PAIR_MUTED), info_w)

    if ctx.lyrics_window is not None:
        prev_line, curr_line, next_line = ctx.lyrics_window
        lyrics_y = y + 2
        if lyrics_y + 3 <= top + body_h:
            if prev_line:
                safe_addstr(win, lyrics_y, info_x, f"  {prev_line}", theme.attr(PAIR_MUTED), info_w)
            if curr_line:
                safe_addstr(win, lyrics_y + 1, info_x, f"♪ {curr_line}", theme.attr(PAIR_ACCENT, curses.A_BOLD), info_w)
            else:
                safe_addstr(win, lyrics_y + 1, info_x, "♪ · · ·", theme.attr(PAIR_SECONDARY), info_w)
            if next_line:
                safe_addstr(win, lyrics_y + 2, info_x, f"  {next_line}", theme.attr(PAIR_MUTED), info_w)
        elif lyrics_y < top + body_h:
            center_text = f"♪ {curr_line}" if curr_line else "♪ · · ·"
            center_attr = theme.attr(PAIR_ACCENT, curses.A_BOLD) if curr_line else theme.attr(PAIR_SECONDARY)
            safe_addstr(win, lyrics_y, info_x, center_text, center_attr, info_w)


def _draw_cover_or_fallback(
    win: curses.window,
    grid: AnsiGrid | None,
    top: int,
    left: int,
    h: int,
    w: int,
    theme: ThemeManager,
) -> None:
    if grid:
        draw_ansi_grid(win, grid, top, left, h, w, theme)
        return
    art_h = len(FALLBACK_ART)
    art_w = display_width(FALLBACK_ART[0])
    y0 = top + max(0, (h - art_h) // 2)
    x0 = left + max(0, (w - art_w) // 2)
    for idx, line in enumerate(FALLBACK_ART):
        if idx >= h:
            break
        safe_addstr(win, y0 + idx, x0, line, theme.attr(PAIR_ACCENT), max_w=w)


def _render_queue(
    win: curses.window,
    ctx: RenderContext,
    theme: ThemeManager,
    top: int,
    body_h: int,
    w: int,
) -> None:
    header = f"Cola de reproducción ({len(ctx.queue_tracks)} pistas)"
    if ctx.shuffle:
        header += "  [SHUFFLE]"
    if ctx.repeat != RepeatMode.OFF:
        header += f"  [REPEAT:{ctx.repeat.label}]"
    safe_addstr(win, top, 2, header, theme.attr(PAIR_ACCENT, curses.A_BOLD), w - 4)

    list_top = top + 2
    visible = max(1, body_h - 2)
    if not ctx.queue_tracks:
        safe_addstr(win, list_top, 4, "La cola está vacía. Añade música desde [3] Biblioteca o [4] Buscar.", theme.attr(PAIR_MUTED), w - 6)
        return

    offset = _compute_scroll(ctx.queue_cursor, len(ctx.queue_tracks), visible)
    for row_idx in range(visible):
        idx = offset + row_idx
        if idx >= len(ctx.queue_tracks):
            break
        track = ctx.queue_tracks[idx]
        y = list_top + row_idx
        is_sel = idx == ctx.queue_cursor
        is_cur = idx == ctx.queue_current_idx

        marker = "▶" if is_cur else " "
        dur_str = format_time(track.duration) if track.duration > 0 else "--:--"
        left_part = f" {marker} {idx + 1:>3d}. {track.display_title} — {track.artist}"
        line_w = w - 4
        left_max = max(10, line_w - len(dur_str) - 2)
        left_trunc = truncate(left_part, left_max)
        pad = max(1, line_w - display_width(left_trunc) - len(dur_str))
        full_line = f"{left_trunc}{' ' * pad}{dur_str}"

        if is_sel:
            attr = theme.attr(PAIR_SELECTED, curses.A_BOLD)
        elif is_cur:
            attr = theme.attr(PAIR_ACCENT, curses.A_BOLD)
        else:
            attr = 0
        safe_addstr(win, y, 2, full_line, attr, max_w=line_w)


def _render_library(
    win: curses.window,
    ctx: RenderContext,
    theme: ThemeManager,
    top: int,
    body_h: int,
    w: int,
) -> None:
    mode_badge = f"[{ctx.library_mode.label} · {ctx.library_sort.label}]"
    crumb = f"Biblioteca {mode_badge}"
    if ctx.library_crumbs:
        crumb += " / " + " / ".join(ctx.library_crumbs)

    progress_str = ""
    if ctx.indexing_progress is not None:
        done, total = ctx.indexing_progress
        if total > 0 and done < total:
            progress_str = f"Indexando {done}/{total}…"

    max_crumb = w - 4 - (display_width(progress_str) + 2 if progress_str else 0)
    safe_addstr(win, top, 2, crumb, theme.attr(PAIR_ACCENT, curses.A_BOLD), max(10, max_crumb))
    if progress_str:
        px = w - display_width(progress_str) - 2
        if px > 12:
            safe_addstr(win, top, px, progress_str, theme.attr(PAIR_SECONDARY))

    list_top = top + 2
    visible = max(1, body_h - 2)

    if not ctx.library_nodes:
        safe_addstr(win, list_top, 4, "No se encontraron archivos de audio en esta biblioteca.", theme.attr(PAIR_MUTED), w - 6)
        safe_addstr(win, list_top + 1, 4, f"Ruta actual: {ctx.library_root}", theme.attr(PAIR_MUTED), w - 6)
        safe_addstr(win, list_top + 2, 4, "Usa `climusic --set-dir /ruta/a/tu/musica` para cambiarla.", theme.attr(PAIR_MUTED), w - 6)
        return

    cur_path = ctx.current_track.path if ctx.current_track else None
    offset = _compute_scroll(ctx.library_cursor, len(ctx.library_nodes), visible)
    line_w = w - 4

    for row_idx in range(visible):
        idx = offset + row_idx
        if idx >= len(ctx.library_nodes):
            break
        node = ctx.library_nodes[idx]
        y = list_top + row_idx
        is_sel = idx == ctx.library_cursor
        is_cur = (not node.is_group) and node.track is not None and cur_path is not None and node.track.path == cur_path

        if node.is_group:
            sub = f" — {node.subtitle}" if node.subtitle else ""
            left_part = f" ▸ {node.name}{sub}"
        else:
            marker = "▶" if is_cur else "♪"
            sub = f"  ·  {node.subtitle}" if node.subtitle else ""
            left_part = f" {marker} {node.name}{sub}"

        right_str = node.right_label
        left_max = max(10, line_w - display_width(right_str) - 2)
        left_trunc = truncate(left_part, left_max)
        pad = max(1, line_w - display_width(left_trunc) - display_width(right_str))
        full_line = f"{left_trunc}{' ' * pad}{right_str}"

        if is_sel:
            attr = theme.attr(PAIR_SELECTED, curses.A_BOLD)
        elif is_cur:
            attr = theme.attr(PAIR_ACCENT, curses.A_BOLD)
        elif node.is_group:
            attr = theme.attr(PAIR_SECONDARY)
        else:
            attr = 0
        safe_addstr(win, y, 2, full_line, attr, max_w=line_w)


def _render_search(
    win: curses.window,
    ctx: RenderContext,
    theme: ThemeManager,
    top: int,
    body_h: int,
    w: int,
) -> None:
    prompt = "Buscar: "
    cursor_glyph = "█" if ctx.search_focused else ""
    safe_addstr(win, top, 2, prompt, theme.attr(PAIR_ACCENT, curses.A_BOLD))
    query_display = f"{ctx.search_query}{cursor_glyph}"
    query_attr = curses.A_BOLD if ctx.search_focused else theme.attr(PAIR_SECONDARY)
    safe_addstr(win, top, 2 + len(prompt), query_display, query_attr, w - 4 - len(prompt))
    draw_hline(win, top + 1, 2, w - 4, "─", theme.attr(PAIR_BORDER))

    list_top = top + 2
    visible = max(1, body_h - 2)

    if not ctx.search_query.strip():
        safe_addstr(win, list_top, 4, "Escribe para buscar canciones, álbumes, artistas o géneros.", theme.attr(PAIR_MUTED), w - 6)
        return

    if not ctx.search_results:
        safe_addstr(win, list_top, 4, f"Sin resultados para «{ctx.search_query}».", theme.attr(PAIR_MUTED), w - 6)
        return

    kind_labels = {"album": "ÁLBUM", "artist": "ARTISTA", "track": "PISTA"}
    offset = _compute_scroll(ctx.search_cursor, len(ctx.search_results), visible)
    line_w = w - 4

    for row_idx in range(visible):
        idx = offset + row_idx
        if idx >= len(ctx.search_results):
            break
        res = ctx.search_results[idx]
        y = list_top + row_idx
        is_sel = idx == ctx.search_cursor
        tag = f"[{kind_labels.get(res.kind, res.kind.upper()):<7s}]"
        full_line = f" {tag} {res.label}  ·  {res.subtitle}"
        if is_sel:
            attr = theme.attr(PAIR_SELECTED, curses.A_BOLD)
        elif res.kind == "album":
            attr = theme.attr(PAIR_ACCENT)
        elif res.kind == "artist":
            attr = theme.attr(PAIR_SECONDARY)
        else:
            attr = 0
        padded = truncate(full_line, line_w)
        if is_sel:
            padded += " " * max(0, line_w - display_width(padded))
        safe_addstr(win, y, 2, padded, attr, max_w=line_w)


def _render_footer(
    win: curses.window,
    ctx: RenderContext,
    theme: ThemeManager,
    top: int,
    footer_h: int,
    w: int,
) -> None:
    draw_hline(win, top, 1, w - 2, "─", theme.attr(PAIR_BORDER))
    y = top + 1

    if footer_h >= 3:
        if ctx.current_track is not None:
            icon = "⏸" if ctx.snapshot.is_paused else ("▶" if ctx.snapshot.is_playing else "■")
            dur = ctx.snapshot.duration if ctx.snapshot.duration > 0 else ctx.current_track.duration
            times = f"{format_time(ctx.snapshot.position)} / {format_time(dur)}"
            info = f"{icon} {ctx.current_track.display_title} — {ctx.current_track.artist}"
            max_info = max(10, w - len(times) - 6)
            safe_addstr(win, y, 2, info, theme.attr(PAIR_ACCENT, curses.A_BOLD), max_w=max_info)
            safe_addstr(win, y, w - len(times) - 2, times, theme.attr(PAIR_MUTED))
        else:
            safe_addstr(win, y, 2, "■ Sin reproducción activa", theme.attr(PAIR_MUTED), w - 4)
        y += 1

    if ctx.status_message:
        attr = theme.attr(PAIR_ERROR if ctx.status_is_error else PAIR_SUCCESS, curses.A_BOLD)
        safe_addstr(win, y, 2, ctx.status_message, attr, w - 4)
        return

    hints = {
        VIEW_NOW_PLAYING: "Espacio Pausa  •  n/p Pista  •  ←/→ ±5s  •  +/- Vol  •  s Shuffle  •  r Repeat  •  / Buscar  •  q Salir",
        VIEW_QUEUE: "Enter Reproducir  •  J/K Mover  •  d Quitar  •  c Limpiar  •  s Shuffle  •  r Repeat  •  q Salir",
        VIEW_LIBRARY: "Enter Abrir/Play  •  p Play grupo  •  a Cola  •  o Organizar  •  O Ordenar  •  ←/Bksp Subir  •  q Salir",
        VIEW_SEARCH: "Enter Reproducir  •  a Añadir a cola  •  ↑/↓ Navegar  •  / Enfocar  •  Esc Limpiar  •  q Salir",
    }
    safe_addstr(win, y, 2, hints.get(ctx.active_view, ""), theme.attr(PAIR_MUTED), w - 4)


def _render_help_overlay(win: curses.window, theme: ThemeManager, h: int, w: int) -> None:
    lines = (
        ("Atajos de Teclado — climusic", True),
        ("", False),
        ("Espacio        Reproducir / Pausar", False),
        ("n / >          Siguiente canción", False),
        ("p / <          Canción anterior (o reiniciar si >3s)", False),
        ("← / →          Retroceder / Adelantar 5s (en vista 1)", False),
        ("+ / -          Subir / Bajar volumen (±5%)", False),
        ("s              Activar / Desactivar Shuffle", False),
        ("r              Ciclar Repeat (OFF → ALL → ONE)", False),
        ("1 2 3 4 / Tab  Cambiar de vista", False),
        ("/              Ir a Buscar", False),
        ("↑ / ↓ o j / k  Navegar listas", False),
        ("Enter          Reproducir / Abrir grupo", False),
        ("a              Añadir pista o grupo a la cola", False),
        ("p (Biblioteca) Reproducir artista/álbum/carpeta", False),
        ("o (Biblioteca) Cambiar organización por metadatos", False),
        ("O (Biblioteca) Cambiar orden (Nombre / Año / Pistas)", False),
        ("d / Supr       Quitar pista de la cola", False),
        ("J / K          Mover pista abajo / arriba en la cola", False),
        ("c              Limpiar cola", False),
        ("? / Esc        Cerrar esta ayuda", False),
        ("q              Salir", False),
    )
    box_w = min(w - 4, 60)
    box_h = min(h - 2, len(lines) + 2)
    y0 = max(1, (h - box_h) // 2)
    x0 = max(2, (w - box_w) // 2)

    border_attr = theme.attr(PAIR_ACCENT, curses.A_BOLD)
    safe_addstr(win, y0, x0, "┌" + "─" * (box_w - 2) + "┐", border_attr)
    for idx in range(1, box_h - 1):
        safe_addstr(win, y0 + idx, x0, "│" + " " * (box_w - 2) + "│", border_attr)
        line_idx = idx - 1
        if line_idx < len(lines):
            text, is_title = lines[line_idx]
            attr = theme.attr(PAIR_ACCENT, curses.A_BOLD) if is_title else 0
            safe_addstr(win, y0 + idx, x0 + 2, text, attr, max_w=box_w - 4)
    safe_addstr(win, y0 + box_h - 1, x0, "└" + "─" * (box_w - 2) + "┘", border_attr)
