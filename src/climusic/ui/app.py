"""Main curses TUI controller connecting library, queue, mpv player, native high-res cover art, and KDE MPRIS2."""

from __future__ import annotations

import curses
import locale
import os
import queue
import select
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Sequence
from urllib.parse import unquote, urlparse

from climusic.config import AppConfig
from climusic.cover import (
    DEFAULT_THEME,
    CoverManager,
    RenderedCover,
    detect_cover_protocol,
    kitty_delete_sequence,
)
from climusic.library import LibraryNode, MusicLibrary, SearchResult, is_audio_file
from climusic.lyrics import LyricsManager, SyncedLyrics
from climusic.models import CoverProtocol, LibraryMode, LibrarySort, RepeatMode, ThemeColors, Track
from climusic.mpris import MprisService
from climusic.player import MpvPlayer, PlayerError
from climusic.queue_manager import QueueManager
from climusic.ui.ansi_art import AnsiGrid, parse_ansi_art
from climusic.ui.theme import ThemeManager
from climusic.ui.views import (
    VIEW_LIBRARY,
    VIEW_NOW_PLAYING,
    VIEW_QUEUE,
    VIEW_SEARCH,
    RenderContext,
    compute_cover_box,
    render_frame,
)


class MusicApp:
    """Interactive Kew-inspired terminal music player application."""

    def __init__(
        self,
        config: AppConfig,
        library: MusicLibrary,
        initial_tracks: Sequence[Track] | None = None,
        start_shuffle: bool = False,
        audio_output: str | None = None,
        persist_config_path: Path | None = None,
    ) -> None:
        self.config = config
        self.library = library
        self._persist_config_path = persist_config_path
        self.queue_mgr = QueueManager()
        self.cover_mgr = CoverManager(cache_dir=config.cache_dir)
        self.lyrics_mgr = LyricsManager()
        self.theme_mgr = ThemeManager()
        self.cover_protocol = detect_cover_protocol(config.parsed_cover_protocol)

        self._events: queue.SimpleQueue[tuple[str, object]] = queue.SimpleQueue()
        self._stop_event = threading.Event()
        self.player = MpvPlayer(
            initial_volume=config.volume,
            audio_output=audio_output,
            on_eof=lambda: self._events.put(("eof", None)),
        )
        self.mpris = (
            MprisService(
                on_action=lambda kind, payload: self._events.put((kind, payload)),
                get_position=lambda: self.player.snapshot().position,
            )
            if config.mpris_enabled
            else None
        )

        # UI state
        self.active_view = VIEW_NOW_PLAYING if initial_tracks else VIEW_LIBRARY
        self.show_help = False
        self.queue_cursor = 0

        # Metadata-organized library browser state
        self.library_mode: LibraryMode = config.parsed_library_mode
        self.library_sort: LibrarySort = config.parsed_library_sort
        self.library_nav_path: list[str] = []
        self.library_nodes: list[LibraryNode] = []
        self.library_crumbs: list[str] = []
        self.library_cursor = 0
        self._indexing_progress: tuple[int, int] | None = None
        self._refresh_library_nodes(keep_selection=False)

        self.search_query = ""
        self.search_focused = False
        self.search_results: list[SearchResult] = []
        self.search_cursor = 0

        self.status_message = ""
        self.status_is_error = False
        self._status_until = 0.0

        # Cover & theme rendering state
        self._cover_grid: AnsiGrid | None = None
        self._rendered_cover: RenderedCover | None = None
        self._current_cover_path: Path | None = None
        self._cover_track_path: Path | None = None
        self._cover_dims: tuple[int, int] = (0, 0)
        self._cover_job_id = 0
        self._current_lyrics: SyncedLyrics | None = None
        self._lyrics_job_id = 0
        self._last_term_size: tuple[int, int] = (0, 0)
        self._drawn_native_state: tuple[Path, str, int, int, int, int] | None = None
        self._force_full_redraw = True

        if start_shuffle:
            self.queue_mgr.shuffle = True

        self._initial_tracks = list(initial_tracks) if initial_tracks else []
        self._running = True

    def _set_status(self, message: str, is_error: bool = False, duration: float = 2.8) -> None:
        self.status_message = message
        self.status_is_error = is_error
        self._status_until = time.monotonic() + duration

    @staticmethod
    def _write_tty(seq: str) -> None:
        if not seq:
            return
        try:
            os.write(sys.stdout.fileno(), seq.encode("utf-8"))
        except OSError:
            pass

    def _clear_native_cover(self) -> None:
        if self._drawn_native_state is not None:
            _, proto, *_ = self._drawn_native_state
            if proto == CoverProtocol.KITTY.value:
                self._write_tty(kitty_delete_sequence())
            self._drawn_native_state = None
            self._force_full_redraw = True

    def _draw_native_cover_at(self, art_y: int, art_x: int, rendered: RenderedCover) -> None:
        # Save cursor (DECSC), move to 1-based (row, col), emit graphics payload, restore cursor (DECRC)
        if rendered.protocol == CoverProtocol.KITTY.value:
            self._write_tty(kitty_delete_sequence())
        seq = f"\x1b7\x1b[{art_y + 1};{art_x + 1}H{rendered.payload}\x1b8"
        self._write_tty(seq)
        self._drawn_native_state = (
            rendered.source_path,
            rendered.protocol,
            art_y,
            art_x,
            rendered.width,
            rendered.height,
        )

    def _refresh_library_nodes(self, keep_selection: bool = True, focus_key: str | None = None) -> None:
        selected_key = focus_key
        if selected_key is None and keep_selection and 0 <= self.library_cursor < len(self.library_nodes):
            selected_key = self.library_nodes[self.library_cursor].key

        nodes, crumbs = self.library.browse(self.library_mode, self.library_nav_path, self.library_sort)
        if not nodes and self.library_nav_path:
            self.library_nav_path = []
            nodes, crumbs = self.library.browse(self.library_mode, self.library_nav_path, self.library_sort)

        self.library_nodes = nodes
        self.library_crumbs = crumbs

        if not nodes:
            self.library_cursor = 0
            return

        if selected_key is not None:
            for idx, node in enumerate(nodes):
                if node.key == selected_key:
                    self.library_cursor = idx
                    return

        self.library_cursor = max(0, min(self.library_cursor, len(nodes) - 1))

    def _persist_library_preferences(self) -> None:
        self.config.library_mode = self.library_mode.value
        self.config.library_sort = self.library_sort.value
        if self._persist_config_path is not None:
            try:
                self.config.save(self._persist_config_path)
            except OSError:
                pass

    def _install_termination_signals(self) -> dict[int, object]:
        prev_handlers: dict[int, object] = {}

        def _handle_termination_signal(signum: int, _frame: object) -> None:
            self._running = False
            self._stop_event.set()
            self.player.close()

        for sig in (signal.SIGHUP, signal.SIGTERM):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_termination_signal)
            except (OSError, ValueError):
                pass
        return prev_handlers

    @staticmethod
    def _is_terminal_hung_up() -> bool:
        """Detect if controlling terminal/PTY disconnected (POLLHUP/POLLERR)."""
        try:
            fd = sys.stdin.fileno()
            poller = select.poll()
            poller.register(fd, select.POLLHUP | select.POLLERR | select.POLLNVAL)
            events = poller.poll(0)
            return any(ev & (select.POLLHUP | select.POLLERR | select.POLLNVAL) for _, ev in events)
        except (OSError, ValueError, AttributeError):
            return False

    def run(self) -> int:
        """Start the curses UI event loop with MPRIS2 and robust mpv cleanup."""
        locale.setlocale(locale.LC_ALL, "")
        try:
            self.player.start()
        except PlayerError as exc:
            print(f"Error: {exc}")
            return 1

        if self.mpris is not None:
            self.mpris.start()

        prev_handlers = self._install_termination_signals()

        enrich_thread = threading.Thread(
            target=self.library.enrich_tracks_background,
            args=(
                self.library.tracks,
                self._stop_event,
                lambda done, total: self._events.put(("library_updated", (done, total))),
            ),
            name="climusic-enrich",
            daemon=True,
        )
        enrich_thread.start()

        try:
            curses.wrapper(self._curses_main)
        except KeyboardInterrupt:
            pass
        finally:
            self._running = False
            self._stop_event.set()
            self._clear_native_cover()
            if self.mpris is not None:
                self.mpris.close()
            self.player.close()
            self.library.save_cache()
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)  # type: ignore[arg-type]
                except (OSError, ValueError):
                    pass
        return 0

    def _sync_mpris(self) -> None:
        if self.mpris is None:
            return
        snap = self.player.snapshot()
        track = self.queue_mgr.current_track
        duration = snap.duration if snap.duration > 0 else (track.duration if track else 0.0)
        self.mpris.update_state(
            is_playing=snap.is_playing,
            is_paused=snap.is_paused,
            volume_pct=snap.volume,
            shuffle=self.queue_mgr.shuffle,
            repeat=self.queue_mgr.repeat,
            track=track,
            queue_index=self.queue_mgr.current_index,
            duration=duration,
            cover_path=self._current_cover_path,
        )

    def _curses_main(self, stdscr: curses.window) -> None:
        self._install_termination_signals()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        stdscr.timeout(100)
        self.theme_mgr.init_curses()

        h, w = stdscr.getmaxyx()
        self._last_term_size = (h, w)

        if self._initial_tracks:
            track = self.queue_mgr.replace(self._initial_tracks, start_index=0)
            if track is not None:
                self._play_track(track)
                self.active_view = VIEW_NOW_PLAYING

        while self._running:
            if self._is_terminal_hung_up():
                self._running = False
                break
            self._drain_events()
            if self.status_message and time.monotonic() > self._status_until:
                self.status_message = ""

            h, w = stdscr.getmaxyx()
            if (h, w) != self._last_term_size:
                self._last_term_size = (h, w)
                self._clear_native_cover()
                self._schedule_cover_refresh(h, w, force=False)

            self._sync_mpris()

            art_y, art_x, cover_w, cover_h = compute_cover_box(h, w, self.config.show_cover)
            rendered = self._rendered_cover
            want_native = (
                self.active_view == VIEW_NOW_PLAYING
                and not self.show_help
                and self.config.show_cover
                and rendered is not None
                and rendered.protocol in (CoverProtocol.KITTY.value, CoverProtocol.SIXEL.value)
                and cover_w > 0
                and cover_h > 0
                and rendered.width == cover_w
                and rendered.height == cover_h
            )

            if not want_native and self._drawn_native_state is not None:
                self._clear_native_cover()

            desired_native_state = (
                (rendered.source_path, rendered.protocol, art_y, art_x, cover_w, cover_h)
                if want_native and rendered is not None
                else None
            )

            preserve_box: tuple[int, int, int, int] | None = None
            if (
                want_native
                and not self._force_full_redraw
                and self._drawn_native_state == desired_native_state
            ):
                preserve_box = (art_y, art_x, cover_w, cover_h)

            ctx = self._build_render_context(has_native_cover=want_native)
            render_frame(stdscr, ctx, self.theme_mgr, preserve_cover_box=preserve_box)
            curses.doupdate()
            self._force_full_redraw = False

            if want_native and rendered is not None and self._drawn_native_state != desired_native_state:
                self._draw_native_cover_at(art_y, art_x, rendered)

            try:
                key = stdscr.get_wch()
            except curses.error:
                continue
            except KeyboardInterrupt:
                self._running = False
                break

            if not self._running:
                break

            self._handle_key(key, stdscr)

    def _build_render_context(self, has_native_cover: bool = False) -> RenderContext:
        snap = self.player.snapshot()
        lyrics_window = (
            self._current_lyrics.window_at(snap.position)
            if self._current_lyrics is not None
            else None
        )
        return RenderContext(
            active_view=self.active_view,
            snapshot=snap,
            current_track=self.queue_mgr.current_track,
            up_next=self.queue_mgr.up_next,
            queue_tracks=self.queue_mgr.tracks,
            queue_current_idx=self.queue_mgr.current_index,
            queue_cursor=self.queue_cursor,
            shuffle=self.queue_mgr.shuffle,
            repeat=self.queue_mgr.repeat,
            cover_grid=self._cover_grid,
            has_native_cover=has_native_cover,
            show_cover=self.config.show_cover,
            library_root=self.library.root,
            library_mode=self.library_mode,
            library_sort=self.library_sort,
            library_crumbs=self.library_crumbs,
            library_nodes=self.library_nodes,
            library_cursor=self.library_cursor,
            indexing_progress=self._indexing_progress,
            search_query=self.search_query,
            search_focused=self.search_focused,
            search_results=self.search_results,
            search_cursor=self.search_cursor,
            status_message=self.status_message,
            status_is_error=self.status_is_error,
            show_help=self.show_help,
            lyrics_window=lyrics_window,
        )

    def _drain_events(self) -> None:
        library_dirty = False
        while True:
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                break

            if kind == "eof":
                nxt = self.queue_mgr.next_track(manual=False)
                if nxt is not None:
                    self._play_track(nxt)
            elif kind == "cover_ready":
                job_id, cover_path, rendered, grid, theme_colors = payload  # type: ignore[misc]
                if job_id == self._cover_job_id:
                    self._current_cover_path = cover_path
                    self._rendered_cover = rendered
                    self._cover_grid = grid
                    self._drawn_native_state = None
                    self._force_full_redraw = True
                    if self.config.dynamic_theme and isinstance(theme_colors, ThemeColors):
                        self.theme_mgr.apply_theme(theme_colors)
            elif kind == "lyrics_ready":
                job_id, synced = payload  # type: ignore[misc]
                if job_id == self._lyrics_job_id:
                    self._current_lyrics = synced
            elif kind == "library_updated":
                done, total = payload  # type: ignore[misc]
                if total > 0 and done < total:
                    self._indexing_progress = (done, total)
                else:
                    self._indexing_progress = None
                library_dirty = True
            elif kind == "track_enriched":
                library_dirty = True
            elif kind.startswith("mpris_"):
                self._handle_mpris_event(kind, payload)

        if library_dirty:
            self._refresh_library_nodes(keep_selection=True)
            if self.search_query.strip():
                self.search_results = self.library.search(self.search_query)
                self.search_cursor = max(0, min(self.search_cursor, max(0, len(self.search_results) - 1)))

    def _handle_mpris_event(self, kind: str, payload: object) -> None:
        if kind == "mpris_quit":
            self._running = False
        elif kind == "mpris_play":
            if self.queue_mgr.current_track is None:
                if self.queue_mgr.tracks:
                    t = self.queue_mgr.select(0)
                    if t:
                        self._play_track(t)
            else:
                self.player.resume()
        elif kind == "mpris_pause":
            self.player.pause()
        elif kind == "mpris_play_pause":
            if self.queue_mgr.current_track is None:
                if self.queue_mgr.tracks:
                    t = self.queue_mgr.select(0)
                    if t:
                        self._play_track(t)
            else:
                self.player.toggle_pause()
        elif kind == "mpris_stop":
            self.player.stop()
        elif kind == "mpris_next":
            nxt = self.queue_mgr.next_track(manual=True)
            if nxt is not None:
                self._play_track(nxt)
        elif kind == "mpris_previous":
            self._action_previous()
        elif kind == "mpris_seek" and isinstance(payload, (int, float)):
            snap = self.player.snapshot()
            target = max(0.0, snap.position + float(payload))
            self.player.seek(float(payload))
            if self.mpris is not None:
                self.mpris.emit_seeked(target)
        elif kind == "mpris_set_position" and isinstance(payload, (int, float)):
            target = max(0.0, float(payload))
            self.player.seek_absolute(target)
            if self.mpris is not None:
                self.mpris.emit_seeked(target)
        elif kind == "mpris_set_shuffle" and isinstance(payload, bool):
            if self.queue_mgr.shuffle != payload:
                self.queue_mgr.toggle_shuffle()
                self.queue_cursor = max(0, self.queue_mgr.current_index)
        elif kind == "mpris_set_loop" and isinstance(payload, RepeatMode):
            self.queue_mgr.repeat = payload
        elif kind == "mpris_set_volume" and isinstance(payload, int):
            self.player.set_volume(payload)
        elif kind == "mpris_open_uri" and isinstance(payload, str):
            parsed = urlparse(payload)
            if parsed.scheme == "file":
                local_path = Path(unquote(parsed.path)).resolve()
                if is_audio_file(local_path):
                    track = self.library.tracks_by_path.get(local_path)
                    if track is None:
                        from climusic.library import infer_track_from_path

                        track = infer_track_from_path(local_path, local_path.parent)
                    played = self.queue_mgr.replace([track], start_index=0)
                    if played is not None:
                        self._play_track(played)

    def _play_track(self, track: Track) -> None:
        self.player.play(track.path)
        self.queue_cursor = max(0, self.queue_mgr.current_index)
        self._cover_track_path = track.path
        self._current_cover_path = None
        self._rendered_cover = None
        self._cover_grid = None
        self._current_lyrics = None
        self._clear_native_cover()
        h, w = self._last_term_size
        self._schedule_cover_refresh(h, w, force=True)
        self._schedule_lyrics_load(track.path)

        if not track.metadata_loaded:
            threading.Thread(
                target=self._enrich_and_notify,
                args=(track,),
                daemon=True,
            ).start()

    def _schedule_lyrics_load(self, audio_path: Path) -> None:
        self._lyrics_job_id += 1
        job_id = self._lyrics_job_id

        def _worker() -> None:
            synced = self.lyrics_mgr.get_lyrics(audio_path)
            self._events.put(("lyrics_ready", (job_id, synced)))

        threading.Thread(target=_worker, daemon=True).start()

    def _enrich_and_notify(self, track: Track) -> None:
        self.library.enrich_track(track)
        self.library.rebuild_index()
        self._events.put(("track_enriched", track.path))

    def _schedule_cover_refresh(self, term_h: int, term_w: int, force: bool = False) -> None:
        track = self.queue_mgr.current_track
        if track is None:
            self._cover_grid = None
            self._rendered_cover = None
            self._current_cover_path = None
            self._clear_native_cover()
            if self.config.dynamic_theme:
                self.theme_mgr.apply_theme(DEFAULT_THEME)
            return

        _, _, cover_w, cover_h = compute_cover_box(term_h, term_w, self.config.show_cover)
        dims = (cover_w, cover_h)

        if not force and self._cover_track_path == track.path and self._cover_dims == dims:
            return

        self._cover_track_path = track.path
        self._cover_dims = dims
        self._cover_job_id += 1
        job_id = self._cover_job_id

        threading.Thread(
            target=self._load_cover_worker,
            args=(job_id, track.path, cover_w, cover_h),
            daemon=True,
        ).start()

    def _load_cover_worker(self, job_id: int, audio_path: Path, cover_w: int, cover_h: int) -> None:
        cover_path = self.cover_mgr.find_cover(audio_path)
        rendered: RenderedCover | None = None
        grid: AnsiGrid | None = None
        if self.config.show_cover and cover_path is not None and cover_w > 0 and cover_h > 0:
            rendered = self.cover_mgr.render_cover(
                cover_path,
                cover_w,
                cover_h,
                protocol=self.cover_protocol,
            )
            if rendered is not None and rendered.protocol == CoverProtocol.SYMBOLS.value:
                grid = parse_ansi_art(rendered.payload)

        theme = self.cover_mgr.extract_theme(cover_path) if self.config.dynamic_theme else DEFAULT_THEME
        self._events.put(("cover_ready", (job_id, cover_path, rendered, grid, theme)))

    def _switch_view(self, new_view: int) -> None:
        if new_view != self.active_view:
            self.active_view = new_view
            self._force_full_redraw = True
            if new_view != VIEW_NOW_PLAYING:
                self._clear_native_cover()
            if new_view == VIEW_QUEUE:
                self.queue_cursor = max(0, min(self.queue_cursor, max(0, len(self.queue_mgr) - 1)))
            elif new_view == VIEW_LIBRARY:
                self._refresh_library_nodes(keep_selection=True)

    def _handle_key(self, key: str | int, stdscr: curses.window) -> None:
        if key == curses.KEY_RESIZE:
            h, w = stdscr.getmaxyx()
            self._last_term_size = (h, w)
            self._clear_native_cover()
            self._schedule_cover_refresh(h, w, force=False)
            return

        if self.show_help:
            if key in ("?", "\x1b", "q", " "):
                self.show_help = False
                self._force_full_redraw = True
            return

        if self.active_view == VIEW_SEARCH and self.search_focused:
            if self._handle_search_input_key(key):
                return

        if key == "q":
            self._running = False
            return
        if key == "?":
            self.show_help = True
            self._clear_native_cover()
            return

        if key == "1":
            self._switch_view(VIEW_NOW_PLAYING)
            return
        if key == "2":
            self._switch_view(VIEW_QUEUE)
            return
        if key == "3":
            self._switch_view(VIEW_LIBRARY)
            return
        if key == "4":
            self._switch_view(VIEW_SEARCH)
            self.search_focused = True
            return
        if key == "/":
            self._switch_view(VIEW_SEARCH)
            self.search_focused = True
            return
        if key == "\t":
            nxt_view = (self.active_view + 1) % 4
            self._switch_view(nxt_view)
            self.search_focused = nxt_view == VIEW_SEARCH
            return
        if key == curses.KEY_BTAB:
            prv_view = (self.active_view - 1) % 4
            self._switch_view(prv_view)
            self.search_focused = prv_view == VIEW_SEARCH
            return

        # Global playback controls
        if key == " ":
            if self.queue_mgr.current_track is None:
                if self.queue_mgr.tracks:
                    t = self.queue_mgr.select(0)
                    if t:
                        self._play_track(t)
                else:
                    self._set_status("No hay pistas en la cola.", is_error=True)
            else:
                paused = self.player.toggle_pause()
                self._set_status("Pausado" if paused else "Reproduciendo", duration=1.2)
            return
        if key in ("n", ">"):
            nxt = self.queue_mgr.next_track(manual=True)
            if nxt is not None:
                self._play_track(nxt)
            else:
                self._set_status("Fin de la cola.", duration=1.5)
            return
        if key == "<" or (key == "p" and self.active_view != VIEW_LIBRARY):
            self._action_previous()
            return
        if key in ("+", "="):
            vol = self.player.adjust_volume(5)
            self._set_status(f"Volumen: {vol}%", duration=1.2)
            return
        if key in ("-", "_"):
            vol = self.player.adjust_volume(-5)
            self._set_status(f"Volumen: {vol}%", duration=1.2)
            return
        if key == "s":
            enabled = self.queue_mgr.toggle_shuffle()
            self.queue_cursor = max(0, self.queue_mgr.current_index)
            self._set_status("Shuffle activado" if enabled else "Shuffle desactivado", duration=1.5)
            return
        if key == "r":
            mode = self.queue_mgr.cycle_repeat()
            self._set_status(f"Repeat: {mode.label}", duration=1.5)
            return

        if self.active_view == VIEW_NOW_PLAYING:
            self._handle_now_playing_key(key)
        elif self.active_view == VIEW_QUEUE:
            self._handle_queue_key(key)
        elif self.active_view == VIEW_LIBRARY:
            self._handle_library_key(key)
        elif self.active_view == VIEW_SEARCH:
            self._handle_search_browse_key(key)

    def _action_previous(self) -> None:
        snap = self.player.snapshot()
        action, track = self.queue_mgr.prev_track(current_position=snap.position)
        if action == "restart" and track is not None:
            self.player.seek_absolute(0.0)
            if self.mpris is not None:
                self.mpris.emit_seeked(0.0)
        elif action == "play" and track is not None:
            self._play_track(track)

    def _handle_now_playing_key(self, key: str | int) -> None:
        if key in (curses.KEY_RIGHT, "l"):
            snap = self.player.snapshot()
            self.player.seek(5.0)
            if self.mpris is not None:
                self.mpris.emit_seeked(snap.position + 5.0)
        elif key in (curses.KEY_LEFT, "h"):
            snap = self.player.snapshot()
            self.player.seek(-5.0)
            if self.mpris is not None:
                self.mpris.emit_seeked(max(0.0, snap.position - 5.0))
        elif key == curses.KEY_UP:
            vol = self.player.adjust_volume(5)
            self._set_status(f"Volumen: {vol}%", duration=1.2)
        elif key == curses.KEY_DOWN:
            vol = self.player.adjust_volume(-5)
            self._set_status(f"Volumen: {vol}%", duration=1.2)

    def _handle_queue_key(self, key: str | int) -> None:
        total = len(self.queue_mgr)
        if key in (curses.KEY_DOWN, "j") and total > 0:
            self.queue_cursor = min(total - 1, self.queue_cursor + 1)
        elif key in (curses.KEY_UP, "k") and total > 0:
            self.queue_cursor = max(0, self.queue_cursor - 1)
        elif key in ("\n", "\r", curses.KEY_ENTER) and total > 0:
            track = self.queue_mgr.select(self.queue_cursor)
            if track is not None:
                self._play_track(track)
        elif key in ("d", curses.KEY_DC) and total > 0:
            was_current = self.queue_cursor == self.queue_mgr.current_index
            self.queue_mgr.remove(self.queue_cursor)
            self.queue_cursor = max(0, min(self.queue_cursor, max(0, len(self.queue_mgr) - 1)))
            if was_current:
                if self.queue_mgr.current_track is not None:
                    self._play_track(self.queue_mgr.current_track)
                else:
                    self.player.stop()
                    self._cover_grid = None
                    self._rendered_cover = None
                    self._current_cover_path = None
                    self._current_lyrics = None
                    self._clear_native_cover()
            self._set_status("Pista eliminada de la cola", duration=1.5)
        elif key == "K" and total > 1:
            self.queue_cursor = self.queue_mgr.move_up(self.queue_cursor)
        elif key == "J" and total > 1:
            self.queue_cursor = self.queue_mgr.move_down(self.queue_cursor)
        elif key == "c" and total > 0:
            self.queue_mgr.clear()
            self.queue_cursor = 0
            self.player.stop()
            self._cover_grid = None
            self._rendered_cover = None
            self._current_cover_path = None
            self._current_lyrics = None
            self._clear_native_cover()
            if self.config.dynamic_theme:
                self.theme_mgr.apply_theme(DEFAULT_THEME)
            self._set_status("Cola limpiada", duration=1.5)

    def _handle_library_key(self, key: str | int) -> None:
        if key == "o":
            self.library_mode = self.library_mode.next_mode()
            self.library_nav_path = []
            self.library_cursor = 0
            self._refresh_library_nodes(keep_selection=False)
            self._persist_library_preferences()
            self._set_status(f"Organización: {self.library_mode.label}", duration=2.0)
            return
        if key == "O":
            self.library_sort = self.library_sort.next_sort()
            self._refresh_library_nodes(keep_selection=True)
            self._persist_library_preferences()
            self._set_status(f"Orden: {self.library_sort.label}", duration=2.0)
            return

        total = len(self.library_nodes)
        if key in (curses.KEY_DOWN, "j") and total > 0:
            self.library_cursor = min(total - 1, self.library_cursor + 1)
        elif key in (curses.KEY_UP, "k") and total > 0:
            self.library_cursor = max(0, self.library_cursor - 1)
        elif key in (curses.KEY_LEFT, curses.KEY_BACKSPACE, "\x7f", "\b", "h"):
            self._library_go_up()
        elif key in ("\n", "\r", curses.KEY_ENTER, curses.KEY_RIGHT, "l") and total > 0:
            node = self.library_nodes[self.library_cursor]
            if node.is_group:
                self.library_nav_path.append(node.key)
                self.library_cursor = 0
                self._refresh_library_nodes(keep_selection=False)
            elif node.track is not None and key not in (curses.KEY_RIGHT, "l"):
                visible_tracks = [n.track for n in self.library_nodes if n.track is not None]
                start_idx = next((i for i, t in enumerate(visible_tracks) if t.path == node.track.path), 0)
                played = self.queue_mgr.replace(visible_tracks, start_index=start_idx)
                if played is not None:
                    self._play_track(played)
                    self._switch_view(VIEW_NOW_PLAYING)
        elif key == "p" and total > 0:
            node = self.library_nodes[self.library_cursor]
            if node.is_group and node.tracks:
                played = self.queue_mgr.replace(node.tracks, start_index=0)
                if played is not None:
                    self._play_track(played)
                    self._switch_view(VIEW_NOW_PLAYING)
            elif node.track is not None:
                visible_tracks = [n.track for n in self.library_nodes if n.track is not None]
                start_idx = next((i for i, t in enumerate(visible_tracks) if t.path == node.track.path), 0)
                played = self.queue_mgr.replace(visible_tracks, start_index=start_idx)
                if played is not None:
                    self._play_track(played)
                    self._switch_view(VIEW_NOW_PLAYING)
        elif key == "a" and total > 0:
            node = self.library_nodes[self.library_cursor]
            if node.tracks:
                was_empty = len(self.queue_mgr) == 0
                added = self.queue_mgr.enqueue(node.tracks)
                self._set_status(f"+ {added} pista(s) añadida(s) a la cola")
                if was_empty and self.queue_mgr.current_track is not None:
                    self._play_track(self.queue_mgr.current_track)

    def _library_go_up(self) -> None:
        if not self.library_nav_path:
            return
        popped_key = self.library_nav_path.pop()
        self._refresh_library_nodes(keep_selection=False, focus_key=popped_key)

    def _handle_search_input_key(self, key: str | int) -> bool:
        """Handle keys while typing in Search view. Returns True if consumed."""
        if key == "\t":
            self.search_focused = False
            return False
        if key == curses.KEY_BTAB:
            self.search_focused = False
            return False
        if key == "\x1b":
            self.search_focused = False
            return True
        if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if self.search_query:
                self.search_query = self.search_query[:-1]
                self._update_search()
            return True
        if key == curses.KEY_DOWN:
            if self.search_results:
                self.search_cursor = min(len(self.search_results) - 1, self.search_cursor + 1)
            return True
        if key == curses.KEY_UP:
            if self.search_results:
                self.search_cursor = max(0, self.search_cursor - 1)
            return True
        if key in ("\n", "\r", curses.KEY_ENTER):
            if self.search_results:
                self._play_search_result(self.search_results[self.search_cursor])
                self.search_focused = False
            return True
        if isinstance(key, str) and key.isprintable():
            self.search_query += key
            self._update_search()
            return True
        return False

    def _handle_search_browse_key(self, key: str | int) -> None:
        total = len(self.search_results)
        if key in (curses.KEY_DOWN, "j") and total > 0:
            self.search_cursor = min(total - 1, self.search_cursor + 1)
        elif key in (curses.KEY_UP, "k") and total > 0:
            self.search_cursor = max(0, self.search_cursor - 1)
        elif key in ("\n", "\r", curses.KEY_ENTER) and total > 0:
            self._play_search_result(self.search_results[self.search_cursor])
        elif key == "a" and total > 0:
            res = self.search_results[self.search_cursor]
            was_empty = len(self.queue_mgr) == 0
            added = self.queue_mgr.enqueue(res.tracks)
            self._set_status(f"+ {added} pista(s) añadida(s) a la cola")
            if was_empty and self.queue_mgr.current_track is not None:
                self._play_track(self.queue_mgr.current_track)
        elif key == "\x1b":
            self.search_query = ""
            self.search_results = []
            self.search_cursor = 0

    def _update_search(self) -> None:
        self.search_results = self.library.search(self.search_query)
        self.search_cursor = 0

    def _play_search_result(self, result: SearchResult) -> None:
        if not result.tracks:
            return
        if result.kind == "track":
            target = result.tracks[0]
            album_tracks = self.library.album_tracks_for(target)
            start_idx = next((i for i, t in enumerate(album_tracks) if t.path == target.path), 0)
            played = self.queue_mgr.replace(album_tracks, start_index=start_idx)
        else:
            played = self.queue_mgr.replace(result.tracks, start_index=0)
        if played is not None:
            self._play_track(played)
            self._switch_view(VIEW_NOW_PLAYING)
