"""Music library scanner, metadata cache (ffprobe), metadata-based organization, and fast search."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

from climusic.models import Album, LibraryMode, LibrarySort, Track

AUDIO_EXTENSIONS = frozenset(
    {
        ".mp3",
        ".flac",
        ".ogg",
        ".opus",
        ".m4a",
        ".aac",
        ".wav",
        ".wma",
        ".aiff",
        ".aif",
        ".alac",
        ".wv",
    }
)

CACHE_VERSION = 2

_TRACK_PREFIX_RE = re.compile(r"^\s*(\d{1,3})\s*[-._)\]]+\s*(.+)$")
_NATURAL_SPLIT_RE = re.compile(r"(\d+)")
_YEAR_RE = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b")


def normalize_text(text: str) -> str:
    """Lowercase and strip diacritics for accent-insensitive matching."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.lower().split())


def natural_sort_key(text: str) -> list[int | str]:
    """Sort strings naturally so '2 - Song' precedes '10 - Song'."""
    parts = _NATURAL_SPLIT_RE.split(text.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def is_audio_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS


def infer_track_from_path(path: Path, root: Path | None = None) -> Track:
    """Quickly infer track metadata from filename and parent directories."""
    stem = path.stem
    track_num = 0
    title = stem

    match = _TRACK_PREFIX_RE.match(stem)
    if match:
        track_num = int(match.group(1))
        title = match.group(2).strip() or stem

    title = title.replace("_", " ").strip()
    album = "Álbum desconocido"
    artist = "Artista desconocido"

    rel_parts: tuple[str, ...] = ()
    if root is not None:
        try:
            rel_parts = path.resolve().relative_to(root.resolve()).parts
        except ValueError:
            rel_parts = ()

    if len(rel_parts) >= 3:
        artist = rel_parts[-3]
        album = rel_parts[-2]
    elif len(rel_parts) == 2:
        album = rel_parts[-2]
    elif path.parent.name:
        album = path.parent.name

    return Track(
        path=path.resolve(),
        title=title,
        artist=artist,
        album=album,
        track_number=track_num,
        metadata_loaded=False,
    )


def _parse_int_tag(raw: object) -> int:
    if raw is None:
        return 0
    text = str(raw).strip()
    if "/" in text:
        text = text.split("/", 1)[0]
    try:
        return int(text)
    except ValueError:
        return 0


def _parse_year_tag(raw: object) -> int:
    if raw is None:
        return 0
    match = _YEAR_RE.search(str(raw))
    if match:
        return int(match.group(1))
    return 0


def _track_order_key(track: Track) -> tuple[int, int, list[int | str]]:
    disc = track.disc_number if track.disc_number > 0 else 1
    num = track.track_number if track.track_number > 0 else 9999
    return (disc, num, natural_sort_key(track.display_title))


def probe_metadata(path: Path) -> dict[str, object] | None:
    """Extract tags and audio stream info using ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None

    fmt = payload.get("format") or {}
    raw_tags = fmt.get("tags") or {}
    tags = {str(k).lower(): str(v).strip() for k, v in raw_tags.items() if v is not None}

    audio_stream: dict[str, object] = {}
    for stream in payload.get("streams") or []:
        if stream.get("codec_type") == "audio":
            audio_stream = stream
            stream_tags = stream.get("tags") or {}
            for k, v in stream_tags.items():
                lk = str(k).lower()
                if lk not in tags and v is not None:
                    tags[lk] = str(v).strip()
            break

    duration = 0.0
    for candidate in (fmt.get("duration"), audio_stream.get("duration")):
        if candidate is not None:
            try:
                duration = float(candidate)
                if duration > 0:
                    break
            except (TypeError, ValueError):
                pass

    bitrate = 0
    for candidate in (audio_stream.get("bit_rate"), fmt.get("bit_rate")):
        if candidate is not None:
            try:
                bitrate = int(float(candidate))
                if bitrate > 0:
                    break
            except (TypeError, ValueError):
                pass

    sample_rate = 0
    raw_sr = audio_stream.get("sample_rate")
    if raw_sr is not None:
        try:
            sample_rate = int(float(raw_sr))
        except (TypeError, ValueError):
            sample_rate = 0

    album_artist = tags.get("album_artist") or tags.get("albumartist") or tags.get("tpe2") or ""
    artist = tags.get("artist") or album_artist or ""
    genre = tags.get("genre") or tags.get("tcon") or ""
    if ";" in genre:
        genre = genre.split(";", 1)[0].strip()

    year = _parse_year_tag(
        tags.get("date")
        or tags.get("year")
        or tags.get("originaldate")
        or tags.get("tyer")
        or tags.get("tdrc")
    )
    disc_number = _parse_int_tag(tags.get("disc") or tags.get("discnumber") or tags.get("tpos"))

    return {
        "cache_v": CACHE_VERSION,
        "title": tags.get("title", ""),
        "artist": artist,
        "album": tags.get("album", ""),
        "album_artist": album_artist,
        "genre": genre,
        "year": year,
        "disc_number": disc_number,
        "track_number": _parse_int_tag(tags.get("track") or tags.get("tracknumber")),
        "duration": duration,
        "codec": str(audio_stream.get("codec_name") or ""),
        "bitrate": bitrate,
        "sample_rate": sample_rate,
    }


@dataclass(frozen=True)
class BrowserEntry:
    """Entry displayed in folder browser mode."""

    name: str
    path: Path
    is_dir: bool
    track: Track | None = None
    track_count: int = 0


@dataclass(frozen=True)
class LibraryNode:
    """Unified node rendered in the Library view across metadata and folder modes."""

    key: str
    name: str
    is_group: bool
    tracks: tuple[Track, ...]
    subtitle: str = ""
    right_label: str = ""
    track: Track | None = None
    year: int = 0


@dataclass(frozen=True)
class SearchResult:
    """Ranked search match for TUI search and CLI quick-play."""

    kind: str  # "album", "artist", "track"
    label: str
    subtitle: str
    tracks: tuple[Track, ...]
    score: int


class MusicLibrary:
    """Manages recursive scanning, ffprobe metadata caching, dynamic organization, and search."""

    def __init__(self, root: Path, cache_dir: Path | None = None) -> None:
        self.root = root.expanduser().resolve()
        self.cache_dir = cache_dir
        self._cache_file = (cache_dir / "library_cache.json") if cache_dir else None
        self._cache: dict[str, dict[str, object]] = {}
        self._cache_dirty = False
        self._lock = threading.RLock()

        self.tracks: list[Track] = []
        self.tracks_by_path: dict[Path, Track] = {}
        self.albums: list[Album] = []
        self._dir_track_counts: dict[Path, int] = {}

        self._load_cache()

    def _load_cache(self) -> None:
        if not self._cache_file or not self._cache_file.exists():
            return
        try:
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._cache = data
        except (OSError, json.JSONDecodeError):
            self._cache = {}

    def save_cache(self) -> None:
        with self._lock:
            if not self._cache_file or not self._cache_dirty:
                return
            try:
                self._cache_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._cache_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._cache, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self._cache_file)
                self._cache_dirty = False
            except OSError:
                pass

    def _apply_cached_metadata(self, track: Track) -> bool:
        key = str(track.path)
        entry = self._cache.get(key)
        if not isinstance(entry, dict):
            return False
        if entry.get("cache_v") != CACHE_VERSION:
            return False
        try:
            st = track.path.stat()
        except OSError:
            return False
        if entry.get("mtime_ns") != st.st_mtime_ns or entry.get("size") != st.st_size:
            return False

        self._apply_meta_dict(track, entry)
        return True

    @staticmethod
    def _apply_meta_dict(track: Track, meta: dict[str, object]) -> None:
        title = meta.get("title")
        if isinstance(title, str) and title:
            track.title = title
        artist = meta.get("artist")
        if isinstance(artist, str) and artist:
            track.artist = artist
        album = meta.get("album")
        if isinstance(album, str) and album:
            track.album = album
        album_artist = meta.get("album_artist")
        if isinstance(album_artist, str) and album_artist:
            track.album_artist = album_artist
        genre = meta.get("genre")
        if isinstance(genre, str) and genre:
            track.genre = genre
        year = meta.get("year")
        if isinstance(year, int) and year > 0:
            track.year = year
        disc = meta.get("disc_number")
        if isinstance(disc, int) and disc > 0:
            track.disc_number = disc
        tn = meta.get("track_number")
        if isinstance(tn, int) and tn > 0:
            track.track_number = tn
        dur = meta.get("duration")
        if isinstance(dur, (int, float)) and dur > 0:
            track.duration = float(dur)
        codec = meta.get("codec")
        if isinstance(codec, str) and codec:
            track.codec = codec
        br = meta.get("bitrate")
        if isinstance(br, int) and br > 0:
            track.bitrate = br
        sr = meta.get("sample_rate")
        if isinstance(sr, int) and sr > 0:
            track.sample_rate = sr
        track.metadata_loaded = True

    def scan(self) -> list[Track]:
        """Recursively scan root directory for audio files and build metadata index."""
        found: list[Track] = []
        dir_counts: dict[Path, int] = {}

        if self.root.is_file() and is_audio_file(self.root):
            track = infer_track_from_path(self.root, self.root.parent)
            self._apply_cached_metadata(track)
            found.append(track)
            dir_counts[self.root.parent] = 1
        elif self.root.is_dir():
            for dirpath, dirnames, filenames in os.walk(self.root):
                dirnames[:] = sorted(
                    (d for d in dirnames if not d.startswith(".")),
                    key=natural_sort_key,
                )
                current_dir = Path(dirpath).resolve()
                audio_files = sorted(
                    (f for f in filenames if not f.startswith(".") and Path(f).suffix.lower() in AUDIO_EXTENSIONS),
                    key=natural_sort_key,
                )
                if not audio_files:
                    continue

                dir_tracks: list[Track] = []
                for fname in audio_files:
                    fpath = current_dir / fname
                    track = infer_track_from_path(fpath, self.root)
                    self._apply_cached_metadata(track)
                    dir_tracks.append(track)

                dir_tracks.sort(key=_track_order_key)
                found.extend(dir_tracks)

                ancestor = current_dir
                count = len(dir_tracks)
                while True:
                    dir_counts[ancestor] = dir_counts.get(ancestor, 0) + count
                    if ancestor == self.root or ancestor.parent == ancestor:
                        break
                    ancestor = ancestor.parent

        with self._lock:
            self.tracks = found
            self.tracks_by_path = {t.path: t for t in found}
            self._dir_track_counts = dir_counts

        self.rebuild_index()
        return found

    def rebuild_index(self) -> None:
        """Rebuild metadata-grouped album index from current Track tags."""
        with self._lock:
            grouped: dict[tuple[str, str], list[Track]] = {}
            for track in self.tracks:
                album_key = normalize_text(track.album or "Álbum desconocido")
                artist_key = normalize_text(track.group_artist)
                grouped.setdefault((artist_key, album_key), []).append(track)

            albums: list[Album] = []
            for tracks in grouped.values():
                tracks.sort(key=_track_order_key)
                first = tracks[0]
                years = [t.year for t in tracks if t.year > 0]
                album_year = min(years) if years else 0
                albums.append(
                    Album(
                        name=first.album or first.path.parent.name,
                        artist=first.group_artist,
                        directory=first.path.parent,
                        tracks=tracks,
                        year=album_year,
                    )
                )

            albums.sort(key=lambda a: (natural_sort_key(a.artist), a.year or 9999, natural_sort_key(a.name)))
            self.albums = albums

    def enrich_track(self, track: Track) -> Track:
        """Load ffprobe metadata for a single track if not already cached."""
        if track.metadata_loaded:
            return track
        if self._apply_cached_metadata(track):
            return track

        meta = probe_metadata(track.path)
        if meta is None:
            track.metadata_loaded = True
            return track

        try:
            st = track.path.stat()
            cache_record = dict(meta)
            cache_record["mtime_ns"] = st.st_mtime_ns
            cache_record["size"] = st.st_size
            with self._lock:
                self._apply_meta_dict(track, meta)
                self._cache[str(track.path)] = cache_record
                self._cache_dirty = True
        except OSError:
            self._apply_meta_dict(track, meta)

        return track

    def enrich_tracks_background(
        self,
        tracks: Iterable[Track],
        stop_event: threading.Event | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        """Enrich uncached tracks in parallel and rebuild metadata index incrementally."""
        pending = [t for t in tracks if not t.metadata_loaded]
        total = len(pending)
        if total == 0:
            if on_progress is not None:
                on_progress(0, 0)
            return

        workers = min(6, max(2, os.cpu_count() or 4))
        done = 0
        if on_progress is not None:
            on_progress(0, total)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.enrich_track, track) for track in pending]
            for fut in concurrent.futures.as_completed(futures):
                if stop_event is not None and stop_event.is_set():
                    for remaining in futures:
                        remaining.cancel()
                    break
                try:
                    fut.result()
                except Exception:
                    pass
                done += 1
                if done % 10 == 0 or done == total:
                    self.rebuild_index()
                    if on_progress is not None:
                        on_progress(done, total)

        self.rebuild_index()
        self.save_cache()

    def _sort_group_nodes(self, nodes: list[LibraryNode], sort: LibrarySort) -> list[LibraryNode]:
        if sort == LibrarySort.YEAR:
            nodes.sort(key=lambda n: (n.year if n.year > 0 else 9999, natural_sort_key(n.name)))
        elif sort == LibrarySort.TRACKS:
            nodes.sort(key=lambda n: (-len(n.tracks), natural_sort_key(n.name)))
        else:
            nodes.sort(key=lambda n: natural_sort_key(n.name))
        return nodes

    @staticmethod
    def _track_to_node(track: Track, show_album: bool = False) -> LibraryNode:
        num = f"{track.track_number:02d}. " if track.track_number > 0 else ""
        disc = f"D{track.disc_number}-" if track.disc_number > 1 else ""
        subtitle = track.album if show_album else ""
        return LibraryNode(
            key=str(track.path),
            name=f"{disc}{num}{track.display_title}",
            is_group=False,
            tracks=(track,),
            subtitle=subtitle,
            right_label=_format_dur_short(track.duration) if track.duration > 0 else "",
            track=track,
            year=track.year,
        )

    def browse(
        self,
        mode: LibraryMode,
        nav_path: Sequence[str],
        sort: LibrarySort = LibrarySort.NAME,
    ) -> tuple[list[LibraryNode], list[str]]:
        """Browse library hierarchy according to configurable metadata mode or folders."""
        with self._lock:
            tracks_snapshot = list(self.tracks)

        if mode == LibraryMode.FOLDER:
            return self._browse_folder(nav_path, sort)
        if mode == LibraryMode.ALBUM:
            return self._browse_albums(tracks_snapshot, nav_path, sort)
        if mode == LibraryMode.ARTIST:
            return self._browse_artists_flat(tracks_snapshot, nav_path, sort)
        if mode == LibraryMode.GENRE:
            return self._browse_genres(tracks_snapshot, nav_path, sort)
        return self._browse_artist_album(tracks_snapshot, nav_path, sort)

    def _browse_artist_album(
        self,
        tracks: list[Track],
        nav_path: Sequence[str],
        sort: LibrarySort,
    ) -> tuple[list[LibraryNode], list[str]]:
        by_artist: dict[str, list[Track]] = {}
        artist_display: dict[str, str] = {}
        for t in tracks:
            akey = normalize_text(t.group_artist)
            by_artist.setdefault(akey, []).append(t)
            artist_display.setdefault(akey, t.group_artist)

        if not nav_path:
            nodes: list[LibraryNode] = []
            for akey, atracks in by_artist.items():
                album_keys = {normalize_text(t.album) for t in atracks}
                years = [t.year for t in atracks if t.year > 0]
                atracks_sorted = sorted(atracks, key=lambda t: (t.year or 9999, natural_sort_key(t.album), _track_order_key(t)))
                alb_word = "álbum" if len(album_keys) == 1 else "álbumes"
                nodes.append(
                    LibraryNode(
                        key=akey,
                        name=artist_display[akey],
                        is_group=True,
                        tracks=tuple(atracks_sorted),
                        right_label=f"({len(album_keys)} {alb_word} · {len(atracks)})",
                        year=min(years) if years else 0,
                    )
                )
            return self._sort_group_nodes(nodes, sort), []

        artist_key = nav_path[0]
        atracks = by_artist.get(artist_key, [])
        artist_name = artist_display.get(artist_key, artist_key)

        by_album: dict[str, list[Track]] = {}
        album_display: dict[str, str] = {}
        for t in atracks:
            bkey = normalize_text(t.album)
            by_album.setdefault(bkey, []).append(t)
            album_display.setdefault(bkey, t.album)

        if len(nav_path) == 1:
            nodes = []
            for bkey, btracks in by_album.items():
                btracks_sorted = sorted(btracks, key=_track_order_key)
                years = [t.year for t in btracks if t.year > 0]
                year = min(years) if years else 0
                prefix = f"[{year}] " if year > 0 else ""
                nodes.append(
                    LibraryNode(
                        key=bkey,
                        name=f"{prefix}{album_display[bkey]}",
                        is_group=True,
                        tracks=tuple(btracks_sorted),
                        right_label=f"({len(btracks_sorted)})",
                        year=year,
                    )
                )
            return self._sort_group_nodes(nodes, sort), [artist_name]

        album_key = nav_path[1]
        btracks = sorted(by_album.get(album_key, []), key=_track_order_key)
        album_name = album_display.get(album_key, album_key)
        return [self._track_to_node(t) for t in btracks], [artist_name, album_name]

    def _browse_albums(
        self,
        tracks: list[Track],
        nav_path: Sequence[str],
        sort: LibrarySort,
    ) -> tuple[list[LibraryNode], list[str]]:
        by_album: dict[str, list[Track]] = {}
        album_meta: dict[str, tuple[str, str]] = {}
        for t in tracks:
            key = f"{normalize_text(t.group_artist)}::{normalize_text(t.album)}"
            by_album.setdefault(key, []).append(t)
            album_meta.setdefault(key, (t.album, t.group_artist))

        if not nav_path:
            nodes: list[LibraryNode] = []
            for key, btracks in by_album.items():
                btracks_sorted = sorted(btracks, key=_track_order_key)
                alb_name, art_name = album_meta[key]
                years = [t.year for t in btracks if t.year > 0]
                year = min(years) if years else 0
                prefix = f"[{year}] " if year > 0 else ""
                nodes.append(
                    LibraryNode(
                        key=key,
                        name=f"{prefix}{alb_name}",
                        subtitle=art_name,
                        is_group=True,
                        tracks=tuple(btracks_sorted),
                        right_label=f"({len(btracks_sorted)})",
                        year=year,
                    )
                )
            return self._sort_group_nodes(nodes, sort), []

        album_key = nav_path[0]
        btracks = sorted(by_album.get(album_key, []), key=_track_order_key)
        alb_name, art_name = album_meta.get(album_key, (album_key, ""))
        crumb = f"{alb_name} — {art_name}" if art_name else alb_name
        return [self._track_to_node(t) for t in btracks], [crumb]

    def _browse_artists_flat(
        self,
        tracks: list[Track],
        nav_path: Sequence[str],
        sort: LibrarySort,
    ) -> tuple[list[LibraryNode], list[str]]:
        by_artist: dict[str, list[Track]] = {}
        artist_display: dict[str, str] = {}
        for t in tracks:
            akey = normalize_text(t.group_artist)
            by_artist.setdefault(akey, []).append(t)
            artist_display.setdefault(akey, t.group_artist)

        if not nav_path:
            nodes: list[LibraryNode] = []
            for akey, atracks in by_artist.items():
                atracks_sorted = sorted(
                    atracks,
                    key=lambda t: (t.year or 9999, natural_sort_key(t.album), _track_order_key(t)),
                )
                years = [t.year for t in atracks if t.year > 0]
                nodes.append(
                    LibraryNode(
                        key=akey,
                        name=artist_display[akey],
                        is_group=True,
                        tracks=tuple(atracks_sorted),
                        right_label=f"({len(atracks_sorted)})",
                        year=min(years) if years else 0,
                    )
                )
            return self._sort_group_nodes(nodes, sort), []

        artist_key = nav_path[0]
        atracks = sorted(
            by_artist.get(artist_key, []),
            key=lambda t: (t.year or 9999, natural_sort_key(t.album), _track_order_key(t)),
        )
        artist_name = artist_display.get(artist_key, artist_key)
        return [self._track_to_node(t, show_album=True) for t in atracks], [artist_name]

    def _browse_genres(
        self,
        tracks: list[Track],
        nav_path: Sequence[str],
        sort: LibrarySort,
    ) -> tuple[list[LibraryNode], list[str]]:
        by_genre: dict[str, list[Track]] = {}
        genre_display: dict[str, str] = {}
        for t in tracks:
            gkey = normalize_text(t.display_genre)
            by_genre.setdefault(gkey, []).append(t)
            genre_display.setdefault(gkey, t.display_genre)

        if not nav_path:
            nodes: list[LibraryNode] = []
            for gkey, gtracks in by_genre.items():
                gtracks_sorted = sorted(
                    gtracks,
                    key=lambda t: (natural_sort_key(t.group_artist), natural_sort_key(t.album), _track_order_key(t)),
                )
                years = [t.year for t in gtracks if t.year > 0]
                nodes.append(
                    LibraryNode(
                        key=gkey,
                        name=genre_display[gkey],
                        is_group=True,
                        tracks=tuple(gtracks_sorted),
                        right_label=f"({len(gtracks_sorted)})",
                        year=min(years) if years else 0,
                    )
                )
            return self._sort_group_nodes(nodes, sort), []

        genre_key = nav_path[0]
        gtracks = by_genre.get(genre_key, [])
        genre_name = genre_display.get(genre_key, genre_key)
        sub_nodes, sub_crumbs = self._browse_artist_album(gtracks, nav_path[1:], sort)
        return sub_nodes, [genre_name, *sub_crumbs]

    def _browse_folder(
        self,
        nav_path: Sequence[str],
        sort: LibrarySort,
    ) -> tuple[list[LibraryNode], list[str]]:
        base = self.root if self.root.is_dir() else self.root.parent
        current_dir = base
        crumbs: list[str] = []
        for part in nav_path:
            candidate = (current_dir / part).resolve()
            if candidate.is_dir():
                current_dir = candidate
                crumbs.append(part)

        entries = self.list_entries(current_dir)
        dir_nodes: list[LibraryNode] = []
        file_nodes: list[LibraryNode] = []
        for entry in entries:
            if entry.is_dir:
                sub_tracks = self.tracks_in_directory(entry.path)
                years = [t.year for t in sub_tracks if t.year > 0]
                dir_nodes.append(
                    LibraryNode(
                        key=entry.name,
                        name=f"{entry.name}/",
                        is_group=True,
                        tracks=tuple(sub_tracks),
                        right_label=f"({entry.track_count})",
                        year=min(years) if years else 0,
                    )
                )
            elif entry.track is not None:
                file_nodes.append(self._track_to_node(entry.track))

        self._sort_group_nodes(dir_nodes, sort)
        return [*dir_nodes, *file_nodes], crumbs

    def list_entries(self, directory: Path) -> list[BrowserEntry]:
        """List audio-containing subdirectories and audio tracks inside directory."""
        target = directory.resolve()
        if not target.is_dir():
            return []

        entries: list[BrowserEntry] = []
        try:
            children = list(target.iterdir())
        except OSError:
            return []

        subdirs = sorted(
            (c for c in children if c.is_dir() and not c.name.startswith(".")),
            key=lambda p: natural_sort_key(p.name),
        )
        for subdir in subdirs:
            count = self._dir_track_counts.get(subdir.resolve(), 0)
            if count > 0:
                entries.append(
                    BrowserEntry(
                        name=subdir.name,
                        path=subdir.resolve(),
                        is_dir=True,
                        track_count=count,
                    )
                )

        files = [
            self.tracks_by_path[c.resolve()]
            for c in children
            if c.is_file() and c.resolve() in self.tracks_by_path
        ]
        files.sort(key=_track_order_key)
        for track in files:
            entries.append(
                BrowserEntry(
                    name=track.display_title,
                    path=track.path,
                    is_dir=False,
                    track=track,
                    track_count=1,
                )
            )
        return entries

    def tracks_in_directory(self, directory: Path) -> list[Track]:
        """Return all tracks inside directory (recursively), sorted naturally."""
        target = directory.resolve()
        result: list[Track] = []
        for track in self.tracks:
            try:
                track.path.relative_to(target)
                result.append(track)
            except ValueError:
                continue
        return result

    def album_tracks_for(self, track: Track) -> list[Track]:
        """Return all tracks belonging to the same metadata album as track."""
        t_alb = normalize_text(track.album)
        t_art = normalize_text(track.group_artist)
        with self._lock:
            matched = [
                t for t in self.tracks
                if normalize_text(t.album) == t_alb and normalize_text(t.group_artist) == t_art
            ]
        if matched:
            matched.sort(key=_track_order_key)
            return matched
        return self.sibling_tracks(track)

    def sibling_tracks(self, track: Track) -> list[Track]:
        """Return all tracks in the same directory as track."""
        parent = track.path.parent.resolve()
        return [t for t in self.tracks if t.path.parent.resolve() == parent]

    def search(self, query: str, limit: int = 80) -> list[SearchResult]:
        """Search albums, artists, and tracks with accent-insensitive ranking."""
        norm_q = normalize_text(query)
        if not norm_q:
            return []
        tokens = norm_q.split()

        with self._lock:
            albums_snap = list(self.albums)
            tracks_snap = list(self.tracks)

        results: list[SearchResult] = []

        # 1. Search metadata albums
        for album in albums_snap:
            haystack = normalize_text(f"{album.name} {album.artist} {album.directory.name}")
            if all(tok in haystack for tok in tokens):
                name_norm = normalize_text(album.name)
                dir_norm = normalize_text(album.directory.name)
                score = 200
                if norm_q in (name_norm, dir_norm):
                    score += 120
                elif name_norm.startswith(norm_q) or dir_norm.startswith(norm_q):
                    score += 70
                elif norm_q in name_norm or norm_q in dir_norm:
                    score += 40
                year_str = f" ({album.year})" if album.year > 0 else ""
                results.append(
                    SearchResult(
                        kind="album",
                        label=f"{album.name}{year_str}",
                        subtitle=f"{album.artist} • {len(album.tracks)} pistas",
                        tracks=tuple(album.tracks),
                        score=score,
                    )
                )

        # 2. Search artists (grouped)
        artists: dict[str, list[Track]] = {}
        artist_labels: dict[str, str] = {}
        for track in tracks_snap:
            if track.group_artist and track.group_artist != "Artista desconocido":
                akey = normalize_text(track.group_artist)
                artists.setdefault(akey, []).append(track)
                artist_labels.setdefault(akey, track.group_artist)

        for akey, artist_tracks in artists.items():
            artist_name = artist_labels[akey]
            if all(tok in akey for tok in tokens):
                score = 180
                if akey == norm_q:
                    score += 110
                elif akey.startswith(norm_q):
                    score += 60
                results.append(
                    SearchResult(
                        kind="artist",
                        label=artist_name,
                        subtitle=f"Artista • {len(artist_tracks)} pistas",
                        tracks=tuple(artist_tracks),
                        score=score,
                    )
                )

        # 3. Search individual tracks
        for track in tracks_snap:
            haystack = normalize_text(f"{track.title} {track.artist} {track.album} {track.genre} {track.path.stem}")
            if all(tok in haystack for tok in tokens):
                title_norm = normalize_text(track.title)
                score = 120
                if title_norm == norm_q:
                    score += 100
                elif title_norm.startswith(norm_q):
                    score += 60
                elif norm_q in title_norm:
                    score += 35
                results.append(
                    SearchResult(
                        kind="track",
                        label=track.display_title,
                        subtitle=f"{track.artist} — {track.album}",
                        tracks=(track,),
                        score=score,
                    )
                )

        results.sort(key=lambda r: (-r.score, natural_sort_key(r.label)))
        return results[:limit]

    def resolve_cli_query(self, query: str) -> list[Track]:
        """Resolve a Kew-style CLI search query into a list of tracks to play."""
        matches = self.search(query, limit=10)
        if not matches:
            return []
        return list(matches[0].tracks)


def _format_dur_short(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"
