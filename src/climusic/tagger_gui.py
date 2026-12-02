"""Native KDE/Qt6 GUI for editing audio metadata, embedded covers, and synchronized LRC lyrics."""

from __future__ import annotations

import argparse
import os
import sys
import threading
from pathlib import Path
from typing import Sequence

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QAction, QCloseEvent, QDragEnterEvent, QDropEvent, QFont, QKeySequence, QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStatusBar,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from climusic.config import AppConfig
from climusic.cover import IMAGE_EXTENSIONS
from climusic.library import (
    AUDIO_EXTENSIONS,
    MusicLibrary,
    infer_track_from_path,
    is_audio_file,
    natural_sort_key,
    normalize_text,
)
from climusic.lyrics import parse_lrc
from climusic.models import LibraryMode, LibrarySort, Track
from climusic.tagger import (
    LrcLibCandidate,
    TaggerError,
    TrackTags,
    fetch_lrclib_lyrics,
    read_track_tags,
    write_track_tags,
)

ROLE_KIND = Qt.ItemDataRole.UserRole
ROLE_TRACKS = Qt.ItemDataRole.UserRole + 1
ROLE_PATH = Qt.ItemDataRole.UserRole + 2

TAGGER_MODES: tuple[tuple[str, str], ...] = (
    (LibraryMode.ARTIST_ALBUM.value, "Artista → Álbum"),
    (LibraryMode.ALBUM.value, "Álbumes"),
    (LibraryMode.ARTIST.value, "Artistas"),
    (LibraryMode.GENRE.value, "Géneros"),
    ("all_tracks", "Todas las pistas (metadatos)"),
    (LibraryMode.FOLDER.value, "Carpetas"),
)


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    m, s = divmod(total, 60)
    return f"{m:02d}:{s:02d}"


def _track_matches_query(track: Track, tokens: list[str]) -> bool:
    if not tokens:
        return True
    year_str = str(track.year) if track.year > 0 else ""
    haystack = normalize_text(
        f"{track.title} {track.artist} {track.album_artist} {track.album} {track.genre} {year_str}"
    )
    return all(tok in haystack for tok in tokens)


class CoverDropLabel(QLabel):
    """Square cover art preview widget accepting drag-and-drop image files."""

    image_dropped = pyqtSignal(Path)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(184, 184)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setWordWrap(True)
        self.clear_cover()

    def clear_cover(self) -> None:
        self.setPixmap(QPixmap())
        self.setText("Sin carátula\n\nArrastra una imagen\no pulsa Cambiar")

    def set_cover_bytes(self, data: bytes | None) -> None:
        if not data:
            self.clear_cover()
            return
        pix = QPixmap()
        if pix.loadFromData(data):
            scaled = pix.scaled(
                180,
                180,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.setText("")
            self.setPixmap(scaled)
        else:
            self.clear_cover()

    def set_cover_path(self, path: Path) -> None:
        try:
            self.set_cover_bytes(path.read_bytes())
        except OSError:
            self.clear_cover()

    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:  # noqa: N802
        if event is None or not event.mimeData().hasUrls():
            return
        for url in event.mimeData().urls():
            if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in IMAGE_EXTENSIONS:
                event.acceptProposedAction()
                return

    def dropEvent(self, event: QDropEvent | None) -> None:  # noqa: N802
        if event is None or not event.mimeData().hasUrls():
            return
        for url in event.mimeData().urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if path.suffix.lower() in IMAGE_EXTENSIONS and path.is_file():
                    self.image_dropped.emit(path)
                    event.acceptProposedAction()
                    return


class LrcDropTextEdit(QPlainTextEdit):
    """Monospace LRC editor supporting dropping .lrc files directly."""

    lrc_file_dropped = pyqtSignal(Path)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:  # noqa: N802
        if event is not None and event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in (".lrc", ".txt"):
                    event.acceptProposedAction()
                    return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent | None) -> None:  # noqa: N802
        if event is not None and event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    path = Path(url.toLocalFile())
                    if path.suffix.lower() in (".lrc", ".txt") and path.is_file():
                        self.lrc_file_dropped.emit(path)
                        event.acceptProposedAction()
                        return
        super().dropEvent(event)


class LibraryIndexWorker(QThread):
    """Background worker enriching ffprobe metadata into the shared MusicLibrary cache."""

    progress = pyqtSignal(int, int)
    completed = pyqtSignal()

    def __init__(self, library: MusicLibrary) -> None:
        super().__init__()
        self._library = library
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        self._library.enrich_tracks_background(
            self._library.tracks,
            stop_event=self._stop_event,
            on_progress=lambda done, total: self.progress.emit(done, total),
        )
        self.completed.emit()


class LrcLibWorker(QThread):
    """Background thread querying LRCLIB so the GUI stays completely responsive."""

    finished_results = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, title: str, artist: str, album: str, duration: float) -> None:
        super().__init__()
        self._title = title
        self._artist = artist
        self._album = album
        self._duration = duration

    def run(self) -> None:
        try:
            results = fetch_lrclib_lyrics(
                self._title,
                self._artist,
                album=self._album,
                duration=self._duration,
            )
            self.finished_results.emit(results)
        except Exception as exc:
            self.failed.emit(str(exc))


class LrcLibPickerDialog(QDialog):
    """Dialog letting the user preview and pick an LRCLIB result."""

    def __init__(self, candidates: list[LrcLibCandidate], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Resultados de LRCLIB")
        self.resize(680, 440)
        self._candidates = candidates

        layout = QVBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        self.list_widget = QListWidget()
        for cand in candidates:
            badge = "[Sincronizada]" if cand.is_synced else "[Texto plano]"
            dur = _format_mmss(cand.duration) if cand.duration > 0 else "--:--"
            album_part = f" · {cand.album_name}" if cand.album_name else ""
            item = QListWidgetItem(f"{badge} {cand.track_name} — {cand.artist_name}{album_part} ({dur})")
            self.list_widget.addItem(item)

        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        mono = QFont("Monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.preview.setFont(mono)

        splitter.addWidget(self.list_widget)
        splitter.addWidget(self.preview)
        splitter.setSizes([320, 340])
        layout.addWidget(splitter)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.list_widget.currentRowChanged.connect(self._on_row_changed)
        if candidates:
            self.list_widget.setCurrentRow(0)

    def _on_row_changed(self, row: int) -> None:
        if 0 <= row < len(self._candidates):
            self.preview.setPlainText(self._candidates[row].best_lyrics)

    def selected_lyrics(self) -> str:
        row = self.list_widget.currentRow()
        if 0 <= row < len(self._candidates):
            return self._candidates[row].best_lyrics
        return ""


class TaggerMainWindow(QMainWindow):
    """Main window for climusic-tagger with metadata-organized browser and search."""

    def __init__(
        self,
        initial_paths: Sequence[Path] | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("climusic-tagger — Editor de Metadatos y Letras LRC")
        self.resize(1160, 740)
        self.setAcceptDrops(True)

        self._config = AppConfig.load()
        self._cache_dir = cache_dir if cache_dir is not None else self._config.cache_dir
        self._library: MusicLibrary | None = None
        self._index_worker: LibraryIndexWorker | None = None
        self._current_tags: TrackTags | None = None
        self._pending_cover_path: Path | None = None
        self._pending_remove_cover = False
        self._lrclib_worker: LrcLibWorker | None = None

        self._build_ui()
        self._build_toolbar()
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)

        # Select initial organization mode matching climusic config
        cfg_mode = self._config.parsed_library_mode.value
        for idx in range(self.mode_combo.count()):
            if self.mode_combo.itemData(idx) == cfg_mode:
                self.mode_combo.setCurrentIndex(idx)
                break

        if initial_paths:
            self.load_paths(initial_paths)
        elif self._config.music_dir.is_dir():
            self.load_paths([self._config.music_dir])

    def closeEvent(self, event: QCloseEvent | None) -> None:  # noqa: N802
        self._stop_index_worker()
        if self._library is not None:
            self._library.save_cache()
        super().closeEvent(event)

    def _stop_index_worker(self) -> None:
        if self._index_worker is not None and self._index_worker.isRunning():
            self._index_worker.stop()
            self._index_worker.wait(2000)
        self._index_worker = None

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Acciones")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        act_open_dir = QAction("Abrir carpeta…", self)
        act_open_dir.setShortcut(QKeySequence("Ctrl+O"))
        act_open_dir.triggered.connect(self._choose_folder)
        toolbar.addAction(act_open_dir)

        act_open_files = QAction("Abrir archivos…", self)
        act_open_files.triggered.connect(self._choose_files)
        toolbar.addAction(act_open_files)

        toolbar.addSeparator()

        self.act_save = QAction("Guardar pista", self)
        self.act_save.setShortcut(QKeySequence("Ctrl+S"))
        self.act_save.triggered.connect(self._save_current)
        toolbar.addAction(self.act_save)

        self.act_save_next = QAction("Guardar y siguiente", self)
        self.act_save_next.setShortcut(QKeySequence("Ctrl+Return"))
        self.act_save_next.triggered.connect(self._save_and_next)
        toolbar.addAction(self.act_save_next)

        self.act_batch = QAction("Aplicar lote a selección", self)
        self.act_batch.setEnabled(False)
        self.act_batch.setToolTip(
            "Aplica Artista, Artista del álbum, Álbum, Género, Año y Carátula "
            "a un álbum/artista o a varias pistas seleccionadas"
        )
        self.act_batch.triggered.connect(self._apply_batch_to_selection)
        toolbar.addAction(self.act_batch)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QHBoxLayout(central)

        main_splitter = QSplitter(Qt.Orientation.Horizontal)
        root_layout.addWidget(main_splitter)

        # Left pane: organization mode + metadata search + metadata tree
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Organizar:"))
        self.mode_combo = QComboBox()
        for value, label in TAGGER_MODES:
            self.mode_combo.addItem(label, value)
        self.mode_combo.currentIndexChanged.connect(self._rebuild_tree)
        mode_row.addWidget(self.mode_combo, stretch=1)
        left_layout.addLayout(mode_row)

        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText("Buscar por título, artista, álbum, género o año…")
        self.filter_input.setClearButtonEnabled(True)
        self.filter_input.textChanged.connect(self._rebuild_tree)
        left_layout.addWidget(self.filter_input)

        self.track_tree = QTreeWidget()
        self.track_tree.setHeaderHidden(True)
        self.track_tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.track_tree.setExpandsOnDoubleClick(True)
        self.track_tree.currentItemChanged.connect(self._on_tree_item_selected)
        self.track_tree.itemSelectionChanged.connect(self._on_selection_changed)
        left_layout.addWidget(self.track_tree)

        self.count_label = QLabel("0 pistas cargadas")
        left_layout.addWidget(self.count_label)

        main_splitter.addWidget(left_panel)

        # Right pane: vertical splitter (top metadata + cover, bottom LRC lyrics)
        right_splitter = QSplitter(Qt.Orientation.Vertical)

        meta_panel = QWidget()
        meta_layout = QHBoxLayout(meta_panel)

        cover_col = QVBoxLayout()
        self.cover_preview = CoverDropLabel()
        self.cover_preview.image_dropped.connect(self._set_new_cover)
        cover_col.addWidget(self.cover_preview, alignment=Qt.AlignmentFlag.AlignTop)

        cover_btns = QHBoxLayout()
        self.btn_change_cover = QPushButton("Cambiar…")
        self.btn_change_cover.clicked.connect(self._choose_cover)
        self.btn_remove_cover = QPushButton("Quitar")
        self.btn_remove_cover.clicked.connect(self._mark_remove_cover)
        cover_btns.addWidget(self.btn_change_cover)
        cover_btns.addWidget(self.btn_remove_cover)
        cover_col.addLayout(cover_btns)
        cover_col.addStretch(1)
        meta_layout.addLayout(cover_col)

        form_layout = QFormLayout()
        self.ed_title = QLineEdit()
        self.ed_artist = QLineEdit()
        self.ed_album_artist = QLineEdit()
        self.ed_album = QLineEdit()
        self.ed_genre = QLineEdit()
        self.ed_year = QLineEdit()
        self.ed_year.setMaximumWidth(100)
        self.ed_track_num = QLineEdit()
        self.ed_track_num.setMaximumWidth(80)
        self.ed_disc_num = QLineEdit()
        self.ed_disc_num.setMaximumWidth(80)

        form_layout.addRow("Título:", self.ed_title)
        form_layout.addRow("Artista:", self.ed_artist)
        form_layout.addRow("Artista álbum:", self.ed_album_artist)
        form_layout.addRow("Álbum:", self.ed_album)

        row_gy = QHBoxLayout()
        row_gy.addWidget(self.ed_genre)
        row_gy.addWidget(QLabel("Año:"))
        row_gy.addWidget(self.ed_year)
        form_layout.addRow("Género:", row_gy)

        row_td = QHBoxLayout()
        row_td.addWidget(self.ed_track_num)
        row_td.addWidget(QLabel("Disco:"))
        row_td.addWidget(self.ed_disc_num)
        row_td.addStretch(1)
        form_layout.addRow("Pista #:", row_td)

        self.lbl_file_info = QLabel("")
        self.lbl_file_info.setWordWrap(True)
        form_layout.addRow("Archivo:", self.lbl_file_info)

        meta_layout.addLayout(form_layout, stretch=1)
        right_splitter.addWidget(meta_panel)

        # Bottom right: LRC lyrics editor
        lyrics_panel = QWidget()
        lyrics_layout = QVBoxLayout(lyrics_panel)

        lyrics_header = QHBoxLayout()
        lyrics_title = QLabel("<b>Letras Sincronizadas (LRC)</b>")
        self.lbl_lrc_status = QLabel("Sin letra")
        lyrics_header.addWidget(lyrics_title)
        lyrics_header.addSpacing(12)
        lyrics_header.addWidget(self.lbl_lrc_status)
        lyrics_header.addStretch(1)

        self.btn_import_lrc = QPushButton("Importar .lrc…")
        self.btn_import_lrc.clicked.connect(self._import_lrc_file)
        self.btn_fetch_lrclib = QPushButton("Buscar en LRCLIB")
        self.btn_fetch_lrclib.clicked.connect(self._fetch_from_lrclib)
        self.btn_clear_lyrics = QPushButton("Limpiar")
        self.btn_clear_lyrics.clicked.connect(lambda: self.lyrics_edit.clear())

        lyrics_header.addWidget(self.btn_import_lrc)
        lyrics_header.addWidget(self.btn_fetch_lrclib)
        lyrics_header.addWidget(self.btn_clear_lyrics)
        lyrics_layout.addLayout(lyrics_header)

        self.lyrics_edit = LrcDropTextEdit()
        mono = QFont("Monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(10)
        self.lyrics_edit.setFont(mono)
        self.lyrics_edit.setPlaceholderText(
            "[00:12.50] Pega o importa tus letras sincronizadas aquí...\n"
            "[00:16.80] También puedes arrastrar un archivo .lrc o usar 'Buscar en LRCLIB'"
        )
        self.lyrics_edit.textChanged.connect(self._update_lrc_status)
        self.lyrics_edit.lrc_file_dropped.connect(self._load_lrc_from_path)
        lyrics_layout.addWidget(self.lyrics_edit)

        save_row = QHBoxLayout()
        self.chk_embed_lyrics = QCheckBox("Embeber letra en el archivo de audio")
        self.chk_embed_lyrics.setChecked(True)
        self.chk_save_sidecar = QCheckBox("Guardar también archivo .lrc junto a la pista")
        self.chk_save_sidecar.setChecked(False)
        save_row.addWidget(self.chk_embed_lyrics)
        save_row.addWidget(self.chk_save_sidecar)
        save_row.addStretch(1)

        self.btn_save = QPushButton("Guardar pista (Ctrl+S)")
        self.btn_save.clicked.connect(self._save_current)
        self.btn_save_next = QPushButton("Guardar y siguiente")
        self.btn_save_next.clicked.connect(self._save_and_next)
        save_row.addWidget(self.btn_save)
        save_row.addWidget(self.btn_save_next)
        lyrics_layout.addLayout(save_row)

        right_splitter.addWidget(lyrics_panel)
        right_splitter.setSizes([260, 410])

        main_splitter.addWidget(right_splitter)
        main_splitter.setSizes([380, 760])

    # ---- Drag & Drop audio files/folders onto main window ----
    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:  # noqa: N802
        if event is not None and event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.is_dir() or is_audio_file(p):
                        event.acceptProposedAction()
                        return

    def dropEvent(self, event: QDropEvent | None) -> None:  # noqa: N802
        if event is None or not event.mimeData().hasUrls():
            return
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.load_paths(paths)
            event.acceptProposedAction()

    # ---- Loading tracks & parallel metadata indexing ----
    def _choose_folder(self) -> None:
        start = str(self._library.root) if self._library else str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, "Seleccionar carpeta de música", start)
        if folder:
            self.load_paths([Path(folder)])

    def _choose_files(self) -> None:
        start = str(self._library.root) if self._library else str(Path.home())
        ext_filter = "Audio (" + " ".join(f"*{ext}" for ext in sorted(AUDIO_EXTENSIONS)) + ")"
        files, _ = QFileDialog.getOpenFileNames(self, "Seleccionar canciones", start, ext_filter)
        if files:
            self.load_paths([Path(f) for f in files])

    def load_paths(self, paths: Sequence[Path], sync_index: bool = False) -> None:
        """Scan folders/files recursively and index them strictly by real audio metadata."""
        self._stop_index_worker()
        resolved_inputs = [p.expanduser().resolve() for p in paths if p.expanduser().exists()]
        if not resolved_inputs:
            return

        if len(resolved_inputs) == 1 and resolved_inputs[0].is_dir():
            lib = MusicLibrary(resolved_inputs[0], cache_dir=self._cache_dir)
            lib.scan()
        else:
            # Build a MusicLibrary spanning arbitrary selected files/folders
            parents = [p if p.is_dir() else p.parent for p in resolved_inputs]
            try:
                common_root = Path(os.path.commonpath([str(p) for p in parents]))
            except ValueError:
                common_root = parents[0]
            lib = MusicLibrary(common_root, cache_dir=self._cache_dir)
            found: list[Track] = []
            seen: set[Path] = set()
            for item in resolved_inputs:
                if item.is_file() and is_audio_file(item):
                    if item not in seen:
                        seen.add(item)
                        tr = infer_track_from_path(item, common_root)
                        lib._apply_cached_metadata(tr)
                        found.append(tr)
                elif item.is_dir():
                    sub = MusicLibrary(item, cache_dir=self._cache_dir)
                    for tr in sub.scan():
                        if tr.path not in seen:
                            seen.add(tr.path)
                            found.append(tr)
            lib.tracks = found
            lib.tracks_by_path = {t.path: t for t in found}
            lib.rebuild_index()

        self._library = lib

        if sync_index:
            lib.enrich_tracks_background(lib.tracks)
            self._rebuild_tree()
            self._select_first_track()
            return

        self._rebuild_tree()
        self._select_first_track()

        pending = sum(1 for t in lib.tracks if not t.metadata_loaded)
        if pending > 0:
            self._status_bar.showMessage(f"Indexando metadatos de {pending} pista(s)…")
            worker = LibraryIndexWorker(lib)
            worker.progress.connect(self._on_index_progress)
            worker.completed.connect(self._on_index_completed)
            self._index_worker = worker
            worker.start()
        else:
            self._status_bar.showMessage(f"{len(lib.tracks)} pista(s) listas (desde caché de metadatos)", 3000)

    def _on_index_progress(self, done: int, total: int) -> None:
        if total > 0 and done < total:
            self._status_bar.showMessage(f"Indexando metadatos {done}/{total}…")
            self._rebuild_tree()

    def _on_index_completed(self) -> None:
        self._rebuild_tree()
        if self._library is not None:
            self._status_bar.showMessage(
                f"✓ {len(self._library.tracks)} pista(s) indexadas por metadatos",
                3500,
            )

    # ---- Metadata-based tree construction & search ----
    def _filtered_tracks(self) -> list[Track]:
        if self._library is None:
            return []
        norm_q = normalize_text(self.filter_input.text())
        tokens = norm_q.split() if norm_q else []
        return [t for t in self._library.tracks if _track_matches_query(t, tokens)]

    def _rebuild_tree(self) -> None:
        selected_path = self._current_tags.path if self._current_tags else None
        mode_val = self.mode_combo.currentData() or LibraryMode.ARTIST_ALBUM.value
        query_active = bool(self.filter_input.text().strip())

        self.track_tree.blockSignals(True)
        self.track_tree.clear()

        if self._library is None:
            self.count_label.setText("0 pistas cargadas")
            self.track_tree.blockSignals(False)
            return

        tracks = self._filtered_tracks()
        total_all = len(self._library.tracks)
        self.count_label.setText(f"{len(tracks)} de {total_all} pistas")

        if mode_val == "all_tracks":
            sorted_tracks = sorted(
                tracks,
                key=lambda t: (natural_sort_key(t.display_title), natural_sort_key(t.artist)),
            )
            for track in sorted_tracks:
                item = self._make_track_item(track, show_artist=True, show_album=True)
                self.track_tree.addTopLevelItem(item)
        elif mode_val == LibraryMode.FOLDER.value:
            self._populate_folder_tree(tracks, query_active)
        else:
            mode = LibraryMode.from_str(str(mode_val))
            self._populate_metadata_tree(tracks, mode, query_active)

        self.track_tree.blockSignals(False)

        if selected_path is not None:
            self._select_track_by_path(selected_path, load_form=False)

    def _make_group_item(self, label: str, tracks: Sequence[Track]) -> QTreeWidgetItem:
        item = QTreeWidgetItem([label])
        item.setData(0, ROLE_KIND, "group")
        item.setData(0, ROLE_TRACKS, list(tracks))
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        return item

    def _make_track_item(
        self,
        track: Track,
        *,
        show_artist: bool = False,
        show_album: bool = False,
    ) -> QTreeWidgetItem:
        num = f"{track.track_number:02d}. " if (track.track_number > 0 and not show_artist) else ""
        disc = f"D{track.disc_number}-" if (track.disc_number > 1 and not show_artist) else ""
        parts = [f"♪ {disc}{num}{track.display_title}"]
        extra: list[str] = []
        if show_artist and track.artist:
            extra.append(track.artist)
        if show_album and track.album:
            extra.append(track.album)
        if extra:
            parts.append(" — " + " · ".join(extra))
        label = "".join(parts)

        item = QTreeWidgetItem([label])
        item.setData(0, ROLE_KIND, "track")
        item.setData(0, ROLE_TRACKS, [track])
        item.setData(0, ROLE_PATH, track.path)
        item.setToolTip(0, f"{track.display_title}\n{track.artist} — {track.album}\n{track.path}")
        return item

    @staticmethod
    def _track_sort_key(track: Track) -> tuple[int, int, list[int | str]]:
        disc = track.disc_number if track.disc_number > 0 else 1
        num = track.track_number if track.track_number > 0 else 9999
        return (disc, num, natural_sort_key(track.display_title))

    def _populate_metadata_tree(self, tracks: list[Track], mode: LibraryMode, expand_all: bool) -> None:
        if mode == LibraryMode.ARTIST_ALBUM:
            self._add_artist_album_nodes(self.track_tree, tracks, expand_all)
        elif mode == LibraryMode.ALBUM:
            by_album: dict[tuple[str, str], list[Track]] = {}
            for t in tracks:
                key = (normalize_text(t.album), normalize_text(t.group_artist))
                by_album.setdefault(key, []).append(t)

            album_entries = sorted(
                by_album.values(),
                key=lambda grp: (natural_sort_key(grp[0].album), natural_sort_key(grp[0].group_artist)),
            )
            for grp in album_entries:
                grp.sort(key=self._track_sort_key)
                years = [t.year for t in grp if t.year > 0]
                yr = f"[{min(years)}] " if years else ""
                alb_item = self._make_group_item(
                    f"▸ {yr}{grp[0].album} — {grp[0].group_artist} ({len(grp)})",
                    grp,
                )
                for t in grp:
                    alb_item.addChild(self._make_track_item(t))
                self.track_tree.addTopLevelItem(alb_item)
                if expand_all or len(album_entries) == 1:
                    alb_item.setExpanded(True)
        elif mode == LibraryMode.ARTIST:
            by_artist: dict[str, list[Track]] = {}
            for t in tracks:
                by_artist.setdefault(normalize_text(t.group_artist), []).append(t)

            artist_groups = sorted(by_artist.values(), key=lambda g: natural_sort_key(g[0].group_artist))
            for grp in artist_groups:
                grp.sort(key=lambda t: (t.year or 9999, natural_sort_key(t.album), self._track_sort_key(t)))
                art_item = self._make_group_item(f"▸ {grp[0].group_artist} ({len(grp)})", grp)
                for t in grp:
                    art_item.addChild(self._make_track_item(t, show_album=True))
                self.track_tree.addTopLevelItem(art_item)
                if expand_all or len(artist_groups) == 1:
                    art_item.setExpanded(True)
        elif mode == LibraryMode.GENRE:
            by_genre: dict[str, list[Track]] = {}
            for t in tracks:
                by_genre.setdefault(normalize_text(t.display_genre), []).append(t)

            genre_groups = sorted(by_genre.values(), key=lambda g: natural_sort_key(g[0].display_genre))
            for grp in genre_groups:
                g_item = self._make_group_item(f"▸ {grp[0].display_genre} ({len(grp)})", grp)
                self._add_artist_album_nodes(g_item, grp, expand_all)
                self.track_tree.addTopLevelItem(g_item)
                if expand_all or len(genre_groups) == 1:
                    g_item.setExpanded(True)

    def _add_artist_album_nodes(
        self,
        parent: QTreeWidget | QTreeWidgetItem,
        tracks: list[Track],
        expand_all: bool,
    ) -> None:
        by_artist: dict[str, list[Track]] = {}
        for t in tracks:
            by_artist.setdefault(normalize_text(t.group_artist), []).append(t)

        artist_groups = sorted(by_artist.values(), key=lambda g: natural_sort_key(g[0].group_artist))
        for atracks in artist_groups:
            by_album: dict[str, list[Track]] = {}
            for t in atracks:
                by_album.setdefault(normalize_text(t.album), []).append(t)

            alb_word = "álbum" if len(by_album) == 1 else "álbumes"
            art_item = self._make_group_item(
                f"▸ {atracks[0].group_artist} ({len(by_album)} {alb_word} · {len(atracks)})",
                atracks,
            )

            album_groups = sorted(
                by_album.values(),
                key=lambda g: (min((t.year for t in g if t.year > 0), default=9999), natural_sort_key(g[0].album)),
            )
            for btracks in album_groups:
                btracks.sort(key=self._track_sort_key)
                years = [t.year for t in btracks if t.year > 0]
                yr = f"[{min(years)}] " if years else ""
                alb_item = self._make_group_item(f"▸ {yr}{btracks[0].album} ({len(btracks)})", btracks)
                for t in btracks:
                    alb_item.addChild(self._make_track_item(t))
                art_item.addChild(alb_item)
                if expand_all or (len(artist_groups) == 1 and len(album_groups) == 1):
                    alb_item.setExpanded(True)

            if isinstance(parent, QTreeWidget):
                parent.addTopLevelItem(art_item)
            else:
                parent.addChild(art_item)

            if expand_all or len(artist_groups) == 1:
                art_item.setExpanded(True)

    def _populate_folder_tree(self, tracks: list[Track], expand_all: bool) -> None:
        root = self._library.root if self._library else Path("/")
        by_dir: dict[Path, list[Track]] = {}
        for t in tracks:
            by_dir.setdefault(t.path.parent, []).append(t)

        for directory in sorted(by_dir.keys(), key=lambda p: natural_sort_key(str(p))):
            dtracks = sorted(by_dir[directory], key=self._track_sort_key)
            try:
                rel = directory.relative_to(root).as_posix()
                label = directory.name if rel == "." else rel
            except ValueError:
                label = str(directory)
            dir_item = self._make_group_item(f"▸ {label}/ ({len(dtracks)})", dtracks)
            for t in dtracks:
                dir_item.addChild(self._make_track_item(t))
            self.track_tree.addTopLevelItem(dir_item)
            if expand_all or len(by_dir) == 1:
                dir_item.setExpanded(True)

    def _iter_track_items(self) -> list[QTreeWidgetItem]:
        """Return all leaf track items in visual tree order."""
        result: list[QTreeWidgetItem] = []

        def _walk(item: QTreeWidgetItem) -> None:
            if item.data(0, ROLE_KIND) == "track":
                result.append(item)
            else:
                for idx in range(item.childCount()):
                    child = item.child(idx)
                    if child is not None:
                        _walk(child)

        for i in range(self.track_tree.topLevelItemCount()):
            top = self.track_tree.topLevelItem(i)
            if top is not None:
                _walk(top)
        return result

    def _select_first_track(self) -> None:
        leaves = self._iter_track_items()
        if leaves:
            self._focus_tree_item(leaves[0], load_form=True)

    def _select_track_by_path(self, target_path: Path, load_form: bool = True) -> bool:
        for leaf in self._iter_track_items():
            if leaf.data(0, ROLE_PATH) == target_path:
                self._focus_tree_item(leaf, load_form=load_form)
                return True
        return False

    def _focus_tree_item(self, item: QTreeWidgetItem, load_form: bool = True) -> None:
        parent = item.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()
        if not load_form:
            self.track_tree.blockSignals(True)
        self.track_tree.setCurrentItem(item)
        if not load_form:
            self.track_tree.blockSignals(False)

    def _selected_track_paths(self) -> list[Path]:
        paths: list[Path] = []
        seen: set[Path] = set()
        for item in self.track_tree.selectedItems():
            tracks = item.data(0, ROLE_TRACKS)
            if isinstance(tracks, list):
                for tr in tracks:
                    if isinstance(tr, Track) and tr.path not in seen:
                        seen.add(tr.path)
                        paths.append(tr.path)
        return paths

    def _on_selection_changed(self) -> None:
        paths = self._selected_track_paths()
        count = len(paths)
        self.act_batch.setEnabled(count > 1)
        self.act_batch.setText(f"Aplicar lote ({count})" if count > 1 else "Aplicar lote a selección")

    def _on_tree_item_selected(
        self,
        current: QTreeWidgetItem | None,
        _previous: QTreeWidgetItem | None,
    ) -> None:
        if current is None:
            return
        kind = current.data(0, ROLE_KIND)
        if kind == "track":
            path = current.data(0, ROLE_PATH)
            if isinstance(path, Path):
                self._load_track_into_form(path)
        elif kind == "group":
            # Preview first track's album metadata so user can immediately batch-edit the group
            tracks = current.data(0, ROLE_TRACKS)
            if isinstance(tracks, list) and tracks and isinstance(tracks[0], Track):
                self._load_track_into_form(tracks[0].path)

    def _load_track_into_form(self, path: Path) -> None:
        tags = read_track_tags(path)
        self._current_tags = tags
        self._pending_cover_path = None
        self._pending_remove_cover = False

        self.ed_title.setText(tags.title)
        self.ed_artist.setText(tags.artist)
        self.ed_album_artist.setText(tags.album_artist)
        self.ed_album.setText(tags.album)
        self.ed_genre.setText(tags.genre)
        self.ed_year.setText(tags.year)
        self.ed_track_num.setText(tags.track_number)
        self.ed_disc_num.setText(tags.disc_number)

        dur_str = _format_mmss(tags.duration) if tags.duration > 0 else "--:--"
        src_note = f" · Letra: {tags.lyrics_source}" if tags.lyrics_source else ""
        self.lbl_file_info.setText(f"{tags.path.name}  ({tags.codec.upper()} · {dur_str}{src_note})")

        self.cover_preview.set_cover_bytes(tags.cover_bytes)
        self.lyrics_edit.setPlainText(tags.lyrics)
        self._update_lrc_status()

    def _update_lrc_status(self) -> None:
        text = self.lyrics_edit.toPlainText().strip()
        if not text:
            self.lbl_lrc_status.setText("Sin letra")
            self.lbl_lrc_status.setStyleSheet("")
            return
        parsed = parse_lrc(text)
        if parsed is not None:
            self.lbl_lrc_status.setText(f"✓ {len(parsed)} líneas sincronizadas (LRC)")
            self.lbl_lrc_status.setStyleSheet("color: #22c55e; font-weight: bold;")
        else:
            self.lbl_lrc_status.setText("Texto sin marcas [mm:ss.xx]")
            self.lbl_lrc_status.setStyleSheet("color: #f59e0b;")

    # ---- Cover actions ----
    def _choose_cover(self) -> None:
        start = str(self._current_tags.path.parent) if self._current_tags else str(Path.home())
        img, _ = QFileDialog.getOpenFileName(
            self,
            "Seleccionar imagen de carátula",
            start,
            "Imágenes (*.jpg *.jpeg *.png *.webp *.bmp)",
        )
        if img:
            self._set_new_cover(Path(img))

    def _set_new_cover(self, path: Path) -> None:
        self._pending_cover_path = path
        self._pending_remove_cover = False
        self.cover_preview.set_cover_path(path)
        self._status_bar.showMessage(f"Nueva carátula lista para guardar: {path.name}", 3000)

    def _mark_remove_cover(self) -> None:
        self._pending_cover_path = None
        self._pending_remove_cover = True
        self.cover_preview.clear_cover()
        self._status_bar.showMessage("Carátula marcada para eliminar al guardar", 3000)

    # ---- Lyrics actions ----
    def _import_lrc_file(self) -> None:
        start = str(self._current_tags.path.parent) if self._current_tags else str(Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Importar archivo de letras (.lrc)",
            start,
            "Letras LRC (*.lrc *.txt);;Todos (*)",
        )
        if file_path:
            self._load_lrc_from_path(Path(file_path))

    def _load_lrc_from_path(self, path: Path) -> None:
        try:
            content = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            content = path.read_text(encoding="latin-1", errors="replace")
        except OSError as exc:
            QMessageBox.warning(self, "Error", f"No se pudo leer {path.name}: {exc}")
            return
        self.lyrics_edit.setPlainText(content)
        self._status_bar.showMessage(f"Letra importada desde {path.name}", 3000)

    def _fetch_from_lrclib(self) -> None:
        title = self.ed_title.text().strip()
        artist = self.ed_artist.text().strip()
        album = self.ed_album.text().strip()
        duration = self._current_tags.duration if self._current_tags else 0.0

        if not title:
            QMessageBox.information(self, "LRCLIB", "Escribe al menos el título de la canción para buscar letras.")
            return

        self.btn_fetch_lrclib.setEnabled(False)
        self.btn_fetch_lrclib.setText("Buscando…")
        self._status_bar.showMessage(f"Buscando «{title}» en LRCLIB…")

        self._lrclib_worker = LrcLibWorker(title, artist, album, duration)
        self._lrclib_worker.finished_results.connect(self._on_lrclib_results)
        self._lrclib_worker.failed.connect(self._on_lrclib_failed)
        self._lrclib_worker.start()

    def _on_lrclib_results(self, results: list[LrcLibCandidate]) -> None:
        self.btn_fetch_lrclib.setEnabled(True)
        self.btn_fetch_lrclib.setText("Buscar en LRCLIB")

        if not results:
            self._status_bar.showMessage("No se encontraron letras en LRCLIB.", 4000)
            QMessageBox.information(
                self,
                "LRCLIB",
                "No se encontraron resultados en LRCLIB. Revisa el título y artista e inténtalo de nuevo.",
            )
            return

        if len(results) == 1:
            self.lyrics_edit.setPlainText(results[0].best_lyrics)
            self._status_bar.showMessage("✓ Letra descargada desde LRCLIB (recuerda pulsar Guardar)", 4000)
            return

        dlg = LrcLibPickerDialog(results, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            chosen = dlg.selected_lyrics()
            if chosen:
                self.lyrics_edit.setPlainText(chosen)
                self._status_bar.showMessage("✓ Letra aplicada desde LRCLIB (recuerda pulsar Guardar)", 4000)

    def _on_lrclib_failed(self, error_msg: str) -> None:
        self.btn_fetch_lrclib.setEnabled(True)
        self.btn_fetch_lrclib.setText("Buscar en LRCLIB")
        self._status_bar.showMessage(f"Error al consultar LRCLIB: {error_msg}", 5000)

    # ---- Saving & refreshing shared metadata library ----
    def _collect_current_tags(self) -> TrackTags | None:
        if self._current_tags is None:
            return None
        return TrackTags(
            path=self._current_tags.path,
            title=self.ed_title.text().strip(),
            artist=self.ed_artist.text().strip(),
            album_artist=self.ed_album_artist.text().strip(),
            album=self.ed_album.text().strip(),
            genre=self.ed_genre.text().strip(),
            year=self.ed_year.text().strip(),
            track_number=self.ed_track_num.text().strip(),
            disc_number=self.ed_disc_num.text().strip(),
            lyrics=self.lyrics_edit.toPlainText(),
            duration=self._current_tags.duration,
            codec=self._current_tags.codec,
        )

    def _refresh_library_tracks(self, paths: Sequence[Path]) -> None:
        if self._library is None:
            return
        for path in paths:
            tr = self._library.tracks_by_path.get(path.resolve())
            if tr is not None:
                tr.metadata_loaded = False
                self._library.enrich_track(tr)
        self._library.rebuild_index()
        self._library.save_cache()
        self._rebuild_tree()

    def _save_current(self) -> bool:
        tags = self._collect_current_tags()
        if tags is None:
            return False
        try:
            write_track_tags(
                tags,
                new_cover_path=self._pending_cover_path,
                remove_cover=self._pending_remove_cover,
                embed_lyrics=self.chk_embed_lyrics.isChecked(),
                save_sidecar_lrc=self.chk_save_sidecar.isChecked(),
            )
        except TaggerError as exc:
            QMessageBox.critical(self, "Error al guardar", str(exc))
            return False

        self._refresh_library_tracks([tags.path])
        self._load_track_into_form(tags.path)
        self._select_track_by_path(tags.path, load_form=False)
        self._status_bar.showMessage(f"✓ Guardado: {tags.title or tags.path.name}", 3500)
        return True

    def _save_and_next(self) -> None:
        current_path = self._current_tags.path if self._current_tags else None
        if not self._save_current() or current_path is None:
            return
        leaves = self._iter_track_items()
        for idx, leaf in enumerate(leaves):
            if leaf.data(0, ROLE_PATH) == current_path and idx + 1 < len(leaves):
                self._focus_tree_item(leaves[idx + 1], load_form=True)
                return

    def _apply_batch_to_selection(self) -> None:
        paths = self._selected_track_paths()
        if len(paths) < 2:
            return

        artist = self.ed_artist.text().strip()
        album_artist = self.ed_album_artist.text().strip()
        album = self.ed_album.text().strip()
        genre = self.ed_genre.text().strip()
        year = self.ed_year.text().strip()

        reply = QMessageBox.question(
            self,
            "Aplicar en lote",
            f"¿Aplicar los campos comunes rellenados (Artista, Artista álbum, Álbum, Género, Año"
            f"{', Carátula' if (self._pending_cover_path or self._pending_remove_cover) else ''}) "
            f"a las {len(paths)} pistas seleccionadas?\n\n"
            "El título, número de pista y letras individuales de cada canción se conservarán intactos.",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        errors: list[str] = []
        updated_paths: list[Path] = []
        for path in paths:
            try:
                existing = read_track_tags(path)
                if artist:
                    existing.artist = artist
                if album_artist:
                    existing.album_artist = album_artist
                if album:
                    existing.album = album
                if genre:
                    existing.genre = genre
                if year:
                    existing.year = year
                write_track_tags(
                    existing,
                    new_cover_path=self._pending_cover_path,
                    remove_cover=self._pending_remove_cover,
                    embed_lyrics=False,
                    save_sidecar_lrc=False,
                )
                updated_paths.append(path)
            except TaggerError as exc:
                errors.append(f"{path.name}: {exc}")

        if updated_paths:
            self._refresh_library_tracks(updated_paths)

        if self._current_tags is not None:
            self._load_track_into_form(self._current_tags.path)

        if errors:
            QMessageBox.warning(
                self,
                "Lote completado con errores",
                f"Actualizadas {len(updated_paths)}/{len(paths)} pistas.\n\nErrores:\n" + "\n".join(errors[:8]),
            )
        else:
            self._status_bar.showMessage(f"✓ Lote aplicado correctamente a {len(updated_paths)} pistas", 4000)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="climusic-tagger",
        description="Editor gráfico KDE/Qt6 de metadatos, carátulas y letras sincronizadas LRC.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Archivos o carpetas de música a abrir al iniciar.",
    )
    args = parser.parse_args(argv)

    app = QApplication([sys.argv[0]])
    app.setApplicationName("climusic-tagger")
    app.setApplicationDisplayName("climusic-tagger")

    initial = [Path(os.path.expanduser(p)) for p in args.paths] if args.paths else None
    window = TaggerMainWindow(initial_paths=initial)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
