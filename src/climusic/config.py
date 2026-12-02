"""Configuration persistence and default music directory detection."""

from __future__ import annotations

import os
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from climusic.models import CoverProtocol, LibraryMode, LibrarySort

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "cli-music"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "cli-music"
DEFAULT_CONFIG_FILE = DEFAULT_CONFIG_DIR / "config.toml"


def detect_default_music_dir(home: Path | None = None) -> Path:
    """Detect the user's default music directory via XDG or common folder names."""
    base_home = (home or Path.home()).resolve()

    if home is None:
        try:
            proc = subprocess.run(
                ["xdg-user-dir", "MUSIC"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode == 0:
                candidate = Path(proc.stdout.strip()).expanduser()
                if candidate.exists() and candidate.is_dir() and candidate.resolve() != base_home:
                    return candidate.resolve()
        except (OSError, subprocess.SubprocessError):
            pass

    for name in ("Música", "Music"):
        candidate = base_home / name
        if candidate.exists() and candidate.is_dir():
            return candidate.resolve()

    return base_home / "Music"


@dataclass
class AppConfig:
    """Application settings loaded from config.toml."""

    music_dir: Path
    volume: int = 80
    show_cover: bool = True
    cover_protocol: str = CoverProtocol.AUTO.value
    dynamic_theme: bool = True
    mpris_enabled: bool = True
    library_mode: str = LibraryMode.ARTIST_ALBUM.value
    library_sort: str = LibrarySort.NAME.value
    cache_dir: Path = DEFAULT_CACHE_DIR

    @property
    def parsed_library_mode(self) -> LibraryMode:
        return LibraryMode.from_str(self.library_mode)

    @property
    def parsed_library_sort(self) -> LibrarySort:
        return LibrarySort.from_str(self.library_sort)

    @property
    def parsed_cover_protocol(self) -> CoverProtocol:
        return CoverProtocol.from_str(self.cover_protocol)

    @classmethod
    def load(cls, config_path: Path | None = None) -> AppConfig:
        """Load configuration from TOML file, falling back to sensible defaults."""
        path = config_path or DEFAULT_CONFIG_FILE
        default_music = detect_default_music_dir()
        data: dict[str, object] = {}

        if path.exists() and path.is_file():
            try:
                with path.open("rb") as fh:
                    data = tomllib.load(fh)
            except (OSError, tomllib.TOMLDecodeError):
                data = {}

        raw_music = data.get("music_dir")
        if isinstance(raw_music, str) and raw_music.strip():
            music_dir = Path(os.path.expanduser(raw_music.strip()))
        else:
            music_dir = default_music

        raw_volume = data.get("volume", 80)
        volume = int(raw_volume) if isinstance(raw_volume, (int, float)) else 80
        volume = max(0, min(100, volume))

        raw_cover = data.get("show_cover", True)
        show_cover = bool(raw_cover) if isinstance(raw_cover, bool) else True

        raw_proto = data.get("cover_protocol")
        cover_protocol = CoverProtocol.from_str(raw_proto if isinstance(raw_proto, str) else None).value

        raw_theme = data.get("dynamic_theme", True)
        dynamic_theme = bool(raw_theme) if isinstance(raw_theme, bool) else True

        raw_mpris = data.get("mpris_enabled", True)
        mpris_enabled = bool(raw_mpris) if isinstance(raw_mpris, bool) else True

        raw_mode = data.get("library_mode")
        library_mode = LibraryMode.from_str(raw_mode if isinstance(raw_mode, str) else None).value

        raw_sort = data.get("library_sort")
        library_sort = LibrarySort.from_str(raw_sort if isinstance(raw_sort, str) else None).value

        raw_cache = data.get("cache_dir")
        if isinstance(raw_cache, str) and raw_cache.strip():
            cache_dir = Path(os.path.expanduser(raw_cache.strip()))
        else:
            cache_dir = DEFAULT_CACHE_DIR

        return cls(
            music_dir=music_dir,
            volume=volume,
            show_cover=show_cover,
            cover_protocol=cover_protocol,
            dynamic_theme=dynamic_theme,
            mpris_enabled=mpris_enabled,
            library_mode=library_mode,
            library_sort=library_sort,
            cache_dir=cache_dir,
        )

    def save(self, config_path: Path | None = None) -> Path:
        """Persist configuration to TOML file."""
        path = config_path or DEFAULT_CONFIG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)

        def _escape_toml(value: str) -> str:
            return value.replace("\\", "\\\\").replace('"', '\\"')

        mode = LibraryMode.from_str(self.library_mode).value
        sort = LibrarySort.from_str(self.library_sort).value
        proto = CoverProtocol.from_str(self.cover_protocol).value

        lines = [
            "# Configuración de climusic",
            f'music_dir = "{_escape_toml(str(self.music_dir))}"',
            f"volume = {max(0, min(100, int(self.volume)))}",
            f"show_cover = {'true' if self.show_cover else 'false'}",
            "# Protocolo de carátula: auto, kitty, sixel, symbols",
            f'cover_protocol = "{proto}"',
            f"dynamic_theme = {'true' if self.dynamic_theme else 'false'}",
            f"mpris_enabled = {'true' if self.mpris_enabled else 'false'}",
            "# Modos disponibles: artist_album, album, artist, genre, folder",
            f'library_mode = "{mode}"',
            "# Orden disponible: name, year, tracks",
            f'library_sort = "{sort}"',
            f'cache_dir = "{_escape_toml(str(self.cache_dir))}"',
            "",
        ]
        path.write_text("\n".join(lines), encoding="utf-8")
        return path
