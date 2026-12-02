"""Lossless audio metadata, cover art, and synchronized LRC lyrics editor backend."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from climusic.cover import CoverManager, extract_flac_picture_bytes
from climusic.library import infer_track_from_path, probe_metadata
from climusic.lyrics import (
    _extract_embedded_lyrics_ffprobe,
    _extract_flac_vorbis_lyrics,
    _read_text_with_fallback,
    find_sidecar_lrc,
    parse_lrc,
)


class TaggerError(RuntimeError):
    """Raised when reading or writing audio tags fails."""


@dataclass
class TrackTags:
    """Editable metadata, lyrics, and artwork state for a single audio track."""

    path: Path
    title: str = ""
    artist: str = ""
    album_artist: str = ""
    album: str = ""
    genre: str = ""
    year: str = ""
    track_number: str = ""
    disc_number: str = ""
    lyrics: str = ""
    lyrics_source: str = ""
    duration: float = 0.0
    codec: str = ""
    cover_bytes: bytes | None = None
    cover_ext: str = ""
    has_sidecar_lrc: bool = False

    @property
    def has_synced_lyrics(self) -> bool:
        return parse_lrc(self.lyrics) is not None

    @property
    def synced_line_count(self) -> int:
        parsed = parse_lrc(self.lyrics)
        return len(parsed) if parsed is not None else 0


@dataclass(frozen=True)
class LrcLibCandidate:
    """Lyrics search candidate returned by LRCLIB."""

    track_name: str
    artist_name: str
    album_name: str
    duration: float
    synced_lyrics: str
    plain_lyrics: str

    @property
    def is_synced(self) -> bool:
        return bool(self.synced_lyrics.strip())

    @property
    def best_lyrics(self) -> str:
        return self.synced_lyrics.strip() or self.plain_lyrics.strip()


def _extract_embedded_cover_bytes(audio_path: Path) -> tuple[bytes | None, str]:
    """Read raw embedded cover bytes without touching folder cover.jpg files."""
    resolved = audio_path.resolve()
    if resolved.suffix.lower() == ".flac":
        pic = extract_flac_picture_bytes(resolved)
        if pic is not None:
            return pic[0], pic[1]

    with tempfile.TemporaryDirectory(prefix="climusic-tagger-cov-") as tmp:
        mgr = CoverManager(cache_dir=Path(tmp))
        extracted = mgr.extract_embedded_cover(resolved)
        if extracted is not None and extracted.exists():
            try:
                return extracted.read_bytes(), extracted.suffix.lower()
            except OSError:
                return None, ""
    return None, ""


def read_track_tags(audio_path: Path) -> TrackTags:
    """Read metadata tags, embedded cover art, and lyrics (embedded or sidecar .lrc)."""
    resolved = audio_path.expanduser().resolve()
    inferred = infer_track_from_path(resolved, resolved.parent)
    meta = probe_metadata(resolved) or {}

    title = str(meta.get("title") or inferred.title or resolved.stem)
    artist = str(meta.get("artist") or "")
    album_artist = str(meta.get("album_artist") or "")
    album = str(meta.get("album") or "")
    genre = str(meta.get("genre") or "")

    year_val = meta.get("year")
    year = str(year_val) if isinstance(year_val, int) and year_val > 0 else ""

    tn_val = meta.get("track_number")
    track_number = str(tn_val) if isinstance(tn_val, int) and tn_val > 0 else ""

    dn_val = meta.get("disc_number")
    disc_number = str(dn_val) if isinstance(dn_val, int) and dn_val > 0 else ""

    dur_val = meta.get("duration")
    duration = float(dur_val) if isinstance(dur_val, (int, float)) and dur_val > 0 else 0.0
    codec = str(meta.get("codec") or resolved.suffix.lstrip("."))

    # Lyrics resolution: prefer embedded lyrics when editing, fallback to sidecar .lrc
    lyrics = ""
    lyrics_source = ""
    sidecar = find_sidecar_lrc(resolved)
    has_sidecar = sidecar is not None

    if resolved.suffix.lower() == ".flac":
        emb = _extract_flac_vorbis_lyrics(resolved)
        if emb:
            lyrics = emb
            lyrics_source = "embebida (FLAC)"

    if not lyrics:
        emb = _extract_embedded_lyrics_ffprobe(resolved)
        if emb:
            lyrics = emb
            lyrics_source = "embebida"

    if not lyrics and sidecar is not None:
        raw_lrc = _read_text_with_fallback(sidecar)
        if raw_lrc:
            lyrics = raw_lrc
            lyrics_source = f"archivo {sidecar.name}"

    cover_bytes, cover_ext = _extract_embedded_cover_bytes(resolved)

    return TrackTags(
        path=resolved,
        title=title,
        artist=artist,
        album_artist=album_artist,
        album=album,
        genre=genre,
        year=year,
        track_number=track_number,
        disc_number=disc_number,
        lyrics=lyrics,
        lyrics_source=lyrics_source,
        duration=duration,
        codec=codec,
        cover_bytes=cover_bytes,
        cover_ext=cover_ext,
        has_sidecar_lrc=has_sidecar,
    )


def _write_flac_tags(
    audio_path: Path,
    tags: TrackTags,
    *,
    new_cover_path: Path | None,
    remove_cover: bool,
    embed_lyrics: bool,
) -> None:
    if shutil.which("metaflac") is None:
        raise TaggerError("No se encontró 'metaflac' para editar archivos FLAC.")

    remove_keys = [
        "TITLE",
        "ARTIST",
        "ALBUMARTIST",
        "ALBUM_ARTIST",
        "ALBUM",
        "GENRE",
        "DATE",
        "YEAR",
        "TRACKNUMBER",
        "DISCNUMBER",
    ]
    if embed_lyrics:
        remove_keys.extend(["LYRICS", "SYNCEDLYRICS", "UNSYNCEDLYRICS"])

    cmd: list[str] = ["metaflac"]
    for key in remove_keys:
        cmd.append(f"--remove-tag={key}")

    tag_pairs = [
        ("TITLE", tags.title.strip()),
        ("ARTIST", tags.artist.strip()),
        ("ALBUMARTIST", tags.album_artist.strip()),
        ("ALBUM", tags.album.strip()),
        ("GENRE", tags.genre.strip()),
        ("DATE", tags.year.strip()),
        ("TRACKNUMBER", tags.track_number.strip()),
        ("DISCNUMBER", tags.disc_number.strip()),
    ]
    for key, val in tag_pairs:
        if val:
            cmd.append(f"--set-tag={key}={val}")

    tmp_lyrics_file: Path | None = None
    try:
        if embed_lyrics and tags.lyrics.strip():
            fd, tmp_name = tempfile.mkstemp(prefix="climusic-lrc-", suffix=".txt")
            os.close(fd)
            tmp_lyrics_file = Path(tmp_name)
            tmp_lyrics_file.write_text(tags.lyrics.rstrip() + "\n", encoding="utf-8")
            cmd.append(f"--set-tag-from-file=LYRICS={tmp_lyrics_file}")

        cmd.append(str(audio_path))
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise TaggerError(f"Error al escribir metadatos FLAC: {proc.stderr.strip() or proc.stdout.strip()}")

        if remove_cover or new_cover_path is not None:
            proc_rm = subprocess.run(
                ["metaflac", "--remove", "--block-type=PICTURE", "--dont-use-padding", str(audio_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc_rm.returncode != 0:
                raise TaggerError(f"Error al limpiar carátula FLAC: {proc_rm.stderr.strip()}")

        if new_cover_path is not None:
            # Spec format: TYPE|MIME|DESCRIPTION|DIMENSIONS|FILE -> 3 = Front Cover
            spec = f"3||||{new_cover_path.resolve()}"
            proc_add = subprocess.run(
                ["metaflac", f"--import-picture-from={spec}", str(audio_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc_add.returncode != 0:
                raise TaggerError(f"Error al insertar carátula FLAC: {proc_add.stderr.strip()}")
    finally:
        if tmp_lyrics_file is not None and tmp_lyrics_file.exists():
            try:
                tmp_lyrics_file.unlink()
            except OSError:
                pass


def _write_ffmpeg_tags(
    audio_path: Path,
    tags: TrackTags,
    *,
    new_cover_path: Path | None,
    remove_cover: bool,
    embed_lyrics: bool,
) -> None:
    if shutil.which("ffmpeg") is None:
        raise TaggerError("No se encontró 'ffmpeg' para editar este formato de audio.")

    ext = audio_path.suffix.lower()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{audio_path.stem}.",
        suffix=audio_path.suffix,
        dir=str(audio_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        cmd: list[str] = ["ffmpeg", "-v", "error", "-y", "-i", str(audio_path)]

        if new_cover_path is not None:
            cmd.extend(["-i", str(new_cover_path.resolve())])
            cmd.extend(["-map", "0:a", "-map", "1:v:0", "-c:a", "copy", "-c:v", "copy"])
            cmd.extend(["-disposition:v:0", "attached_pic"])
        elif remove_cover:
            cmd.extend(["-map", "0:a", "-c:a", "copy"])
        else:
            cmd.extend(["-map", "0", "-c", "copy"])

        if ext == ".mp3":
            cmd.extend(["-id3v2_version", "3"])

        meta_map = [
            ("title", tags.title.strip()),
            ("artist", tags.artist.strip()),
            ("album_artist", tags.album_artist.strip()),
            ("album", tags.album.strip()),
            ("genre", tags.genre.strip()),
            ("date", tags.year.strip()),
            ("track", tags.track_number.strip()),
            ("disc", tags.disc_number.strip()),
        ]
        for key, val in meta_map:
            cmd.extend(["-metadata", f"{key}={val}"])

        if embed_lyrics:
            lrc_clean = tags.lyrics.rstrip()
            if ext == ".mp3":
                # USLT (lyrics-eng) + TXXX LYRICS for maximum compatibility
                cmd.extend(["-metadata", f"lyrics-eng={lrc_clean}"])
                cmd.extend(["-metadata", f"LYRICS={lrc_clean}"])
            else:
                cmd.extend(["-metadata", f"lyrics={lrc_clean}"])

        cmd.append(str(tmp_path))
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            raise TaggerError(f"Error al escribir metadatos con ffmpeg: {proc.stderr.strip()}")

        os.replace(tmp_path, audio_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def write_track_tags(
    tags: TrackTags,
    *,
    new_cover_path: Path | None = None,
    remove_cover: bool = False,
    embed_lyrics: bool = True,
    save_sidecar_lrc: bool = False,
) -> None:
    """Persist metadata, optional cover art, and lyrics without re-encoding audio."""
    audio_path = tags.path.expanduser().resolve()
    if not audio_path.is_file():
        raise TaggerError(f"El archivo no existe: {audio_path}")

    if new_cover_path is not None and not new_cover_path.is_file():
        raise TaggerError(f"La imagen de carátula no existe: {new_cover_path}")

    if audio_path.suffix.lower() == ".flac":
        _write_flac_tags(
            audio_path,
            tags,
            new_cover_path=new_cover_path,
            remove_cover=remove_cover,
            embed_lyrics=embed_lyrics,
        )
    else:
        _write_ffmpeg_tags(
            audio_path,
            tags,
            new_cover_path=new_cover_path,
            remove_cover=remove_cover,
            embed_lyrics=embed_lyrics,
        )

    if save_sidecar_lrc:
        lrc_path = audio_path.with_suffix(".lrc")
        cleaned = tags.lyrics.rstrip()
        if cleaned:
            lrc_path.write_text(cleaned + "\n", encoding="utf-8")


def fetch_lrclib_lyrics(
    title: str,
    artist: str,
    album: str = "",
    duration: float = 0.0,
    timeout: float = 8.0,
) -> list[LrcLibCandidate]:
    """Query LRCLIB (free, no API key) for synchronized LRC lyrics."""
    clean_title = title.strip()
    clean_artist = artist.strip()
    if not clean_title:
        return []

    headers = {"User-Agent": "climusic-tagger/0.1 (https://github.com/climusic)"}
    candidates: list[LrcLibCandidate] = []

    def _to_candidate(item: dict[str, object]) -> LrcLibCandidate | None:
        synced = str(item.get("syncedLyrics") or "")
        plain = str(item.get("plainLyrics") or "")
        if not synced.strip() and not plain.strip():
            return None
        raw_dur = item.get("duration")
        dur = float(raw_dur) if isinstance(raw_dur, (int, float)) else 0.0
        return LrcLibCandidate(
            track_name=str(item.get("trackName") or clean_title),
            artist_name=str(item.get("artistName") or clean_artist),
            album_name=str(item.get("albumName") or ""),
            duration=dur,
            synced_lyrics=synced,
            plain_lyrics=plain,
        )

    # 1. Try exact match endpoint first when artist is provided
    if clean_artist:
        params: dict[str, str] = {"track_name": clean_title, "artist_name": clean_artist}
        if album.strip():
            params["album_name"] = album.strip()
        if duration > 1.0:
            params["duration"] = str(int(round(duration)))
        url = f"https://lrclib.net/api/get?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    cand = _to_candidate(data)
                    if cand is not None:
                        candidates.append(cand)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            pass

    # 2. Search endpoint to get broader candidates (especially if exact match didn't return synced)
    if not any(c.is_synced for c in candidates):
        query_params: dict[str, str] = {"track_name": clean_title}
        if clean_artist:
            query_params["artist_name"] = clean_artist
        url = f"https://lrclib.net/api/search?{urllib.parse.urlencode(query_params)}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, list):
                    for item in data[:12]:
                        if isinstance(item, dict):
                            cand = _to_candidate(item)
                            if cand is not None:
                                candidates.append(cand)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            pass

    # Deduplicate and rank synced lyrics first (closest duration if available)
    seen: set[tuple[str, str, str]] = set()
    unique: list[LrcLibCandidate] = []
    for c in candidates:
        key = (c.track_name.lower(), c.artist_name.lower(), c.synced_lyrics[:80] or c.plain_lyrics[:80])
        if key not in seen:
            seen.add(key)
            unique.append(c)

    unique.sort(
        key=lambda c: (
            0 if c.is_synced else 1,
            abs(c.duration - duration) if (duration > 0 and c.duration > 0) else 999.0,
        )
    )
    return unique
