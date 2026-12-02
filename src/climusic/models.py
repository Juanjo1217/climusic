"""Core data models for climusic."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class RepeatMode(Enum):
    """Playback repeat behavior."""

    OFF = "off"
    ALL = "all"
    ONE = "one"

    def next_mode(self) -> RepeatMode:
        order = (RepeatMode.OFF, RepeatMode.ALL, RepeatMode.ONE)
        return order[(order.index(self) + 1) % len(order)]

    @property
    def label(self) -> str:
        return {
            RepeatMode.OFF: "OFF",
            RepeatMode.ALL: "ALL",
            RepeatMode.ONE: "ONE",
        }[self]


class LibraryMode(Enum):
    """How the library browser organizes tracks."""

    ARTIST_ALBUM = "artist_album"
    ALBUM = "album"
    ARTIST = "artist"
    GENRE = "genre"
    FOLDER = "folder"

    @classmethod
    def from_str(cls, value: str | None) -> LibraryMode:
        if not value:
            return cls.ARTIST_ALBUM
        norm = value.strip().lower()
        for member in cls:
            if member.value == norm:
                return member
        return cls.ARTIST_ALBUM

    def next_mode(self) -> LibraryMode:
        order = tuple(LibraryMode)
        return order[(order.index(self) + 1) % len(order)]

    @property
    def label(self) -> str:
        return {
            LibraryMode.ARTIST_ALBUM: "Artista/Álbum",
            LibraryMode.ALBUM: "Álbumes",
            LibraryMode.ARTIST: "Artistas",
            LibraryMode.GENRE: "Géneros",
            LibraryMode.FOLDER: "Carpetas",
        }[self]


class LibrarySort(Enum):
    """Sort order for library groups."""

    NAME = "name"
    YEAR = "year"
    TRACKS = "tracks"

    @classmethod
    def from_str(cls, value: str | None) -> LibrarySort:
        if not value:
            return cls.NAME
        norm = value.strip().lower()
        for member in cls:
            if member.value == norm:
                return member
        return cls.NAME

    def next_sort(self) -> LibrarySort:
        order = tuple(LibrarySort)
        return order[(order.index(self) + 1) % len(order)]

    @property
    def label(self) -> str:
        return {
            LibrarySort.NAME: "Nombre",
            LibrarySort.YEAR: "Año",
            LibrarySort.TRACKS: "Pistas",
        }[self]


class CoverProtocol(Enum):
    """Terminal rendering protocol for album cover art."""

    AUTO = "auto"
    KITTY = "kitty"
    SIXEL = "sixel"
    SYMBOLS = "symbols"

    @classmethod
    def from_str(cls, value: str | None) -> CoverProtocol:
        if not value:
            return cls.AUTO
        norm = value.strip().lower()
        for member in cls:
            if member.value == norm:
                return member
        return cls.AUTO


@dataclass
class Track:
    """Represents a single audio file and its metadata."""

    path: Path
    title: str
    artist: str = "Artista desconocido"
    album: str = "Álbum desconocido"
    album_artist: str = ""
    genre: str = ""
    year: int = 0
    disc_number: int = 0
    track_number: int = 0
    duration: float = 0.0
    codec: str = ""
    bitrate: int = 0
    sample_rate: int = 0
    metadata_loaded: bool = False

    @property
    def display_title(self) -> str:
        return self.title or self.path.stem

    @property
    def group_artist(self) -> str:
        return self.album_artist or self.artist or "Artista desconocido"

    @property
    def display_genre(self) -> str:
        return self.genre or "Sin género"

    @property
    def audio_info(self) -> str:
        parts: list[str] = []
        ext = self.codec.upper() if self.codec else self.path.suffix.lstrip(".").upper()
        if ext:
            parts.append(ext)
        if self.sample_rate > 0:
            khz = self.sample_rate / 1000.0
            parts.append(f"{khz:.1f} kHz" if khz % 1 else f"{int(khz)} kHz")
        if self.bitrate > 0:
            kbps = self.bitrate // 1000
            if kbps > 0:
                parts.append(f"{kbps} kbps")
        return " • ".join(parts)


@dataclass
class Album:
    """Represents a metadata-based album grouping of tracks."""

    name: str
    artist: str
    directory: Path
    tracks: list[Track] = field(default_factory=list)
    year: int = 0
    cover_path: Path | None = None


@dataclass(frozen=True)
class ThemeColors:
    """Dynamic or default theme color indices in xterm-256 space."""

    accent_rgb: tuple[int, int, int] = (137, 180, 250)
    accent_256: int = 111
    secondary_256: int = 147
    muted_256: int = 244
    is_dynamic: bool = False


@dataclass
class PlaybackSnapshot:
    """Thread-safe snapshot of current mpv playback state."""

    is_playing: bool = False
    is_paused: bool = False
    position: float = 0.0
    duration: float = 0.0
    volume: int = 80
    current_path: Path | None = None
