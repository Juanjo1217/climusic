"""Synchronized LRC lyrics parser and loader (sidecar .lrc files and embedded tags)."""

from __future__ import annotations

import bisect
import json
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Matches [hh:mm:ss.xx], [mm:ss.xx], [mm:ss.xxx], [mm:ss:xx], or [mm:ss] unambiguously
_TIMESTAMP_RE = re.compile(
    r"\[(?:"
    r"(?:(?P<h>\d{1,2}):)?(?P<m1>\d{1,3}):(?P<s1>\d{2})\.(?P<f1>\d{1,3})"
    r"|(?P<m2>\d{1,3}):(?P<s2>\d{2})(?::(?P<f2>\d{1,3}))?"
    r")\]"
)
# Matches [offset:+500] or [offset:-250]
_OFFSET_RE = re.compile(r"^\s*\[offset\s*:\s*([+-]?\d+)\s*\]\s*$", re.IGNORECASE)
# Matches inline enhanced LRC word timestamps like <00:12.34>
_ENHANCED_WORD_TS_RE = re.compile(r"<\d{1,2}:\d{2}(?:[.:]\d{1,3})?>")


@dataclass(frozen=True)
class LyricLine:
    """Single timestamped lyric entry."""

    timestamp: float
    text: str


class SyncedLyrics:
    """Chronologically ordered synchronized lyrics with O(log N) lookup."""

    def __init__(self, lines: list[LyricLine], source: str = "") -> None:
        ordered = sorted(lines, key=lambda item: item.timestamp)
        self.lines: list[LyricLine] = ordered
        self._timestamps: list[float] = [item.timestamp for item in ordered]
        self.source: str = source

    def __bool__(self) -> bool:
        return bool(self.lines)

    def __len__(self) -> int:
        return len(self.lines)

    def active_index(self, position: float) -> int:
        """Return index of active line at playback position, or -1 before the first line."""
        if not self._timestamps:
            return -1
        return bisect.bisect_right(self._timestamps, max(0.0, position)) - 1

    def window_at(self, position: float) -> tuple[str, str, str]:
        """Return (previous_line, active_center_line, next_line) for 3-line display."""
        if not self.lines:
            return ("", "", "")

        idx = self.active_index(position)
        if idx < 0:
            return ("", "", self.lines[0].text)

        prev_text = self.lines[idx - 1].text if idx > 0 else ""
        curr_text = self.lines[idx].text
        next_text = self.lines[idx + 1].text if idx + 1 < len(self.lines) else ""
        return (prev_text, curr_text, next_text)


def _parse_timestamp_match(match: re.Match[str]) -> float:
    gd = match.groupdict()
    if gd["m1"] is not None:
        hours = int(gd["h"]) if gd["h"] else 0
        mins = int(gd["m1"])
        secs = int(gd["s1"])
        frac_s = gd["f1"]
    else:
        hours = 0
        mins = int(gd["m2"])
        secs = int(gd["s2"])
        frac_s = gd["f2"]
    frac = 0.0
    if frac_s:
        if len(frac_s) == 1:
            frac = int(frac_s) / 10.0
        elif len(frac_s) == 2:
            frac = int(frac_s) / 100.0
        else:
            frac = int(frac_s[:3]) / 1000.0
    return hours * 3600.0 + mins * 60.0 + secs + frac


def parse_lrc(raw_text: str, source: str = "") -> SyncedLyrics | None:
    """Parse standard and enhanced LRC text into SyncedLyrics, or None if unsynced."""
    if not raw_text or "[" not in raw_text:
        return None

    offset_ms = 0
    raw_entries: list[tuple[float, str]] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        offset_match = _OFFSET_RE.match(line)
        if offset_match:
            try:
                offset_ms = int(offset_match.group(1))
            except ValueError:
                pass
            continue

        matches = list(_TIMESTAMP_RE.finditer(line))
        if not matches:
            continue

        # Text comes after the last leading timestamp tag on the line
        text_part = _TIMESTAMP_RE.sub("", line)
        text_part = _ENHANCED_WORD_TS_RE.sub("", text_part)
        text_part = " ".join(text_part.split())

        for m in matches:
            ts = _parse_timestamp_match(m)
            raw_entries.append((ts, text_part))

    if not raw_entries:
        return None

    # In LRC spec, positive [offset:+ms] shifts lyrics earlier
    shift = offset_ms / 1000.0
    entries = [
        LyricLine(timestamp=max(0.0, ts - shift), text=txt)
        for ts, txt in raw_entries
    ]
    return SyncedLyrics(entries, source=source)


def _read_text_with_fallback(path: Path) -> str | None:
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
        except OSError:
            return None
    return None


def find_sidecar_lrc(audio_path: Path) -> Path | None:
    """Find a sidecar .lrc file alongside audio_path (exact stem, case-insensitive)."""
    direct = audio_path.with_suffix(".lrc")
    if direct.is_file():
        return direct

    parent = audio_path.parent
    if not parent.is_dir():
        return None

    target_stem = audio_path.stem.lower()
    try:
        for child in parent.iterdir():
            if child.is_file() and child.suffix.lower() == ".lrc" and child.stem.lower() == target_stem:
                return child
    except OSError:
        return None
    return None


def _extract_flac_vorbis_lyrics(flac_path: Path) -> str | None:
    """Fast pure-Python reader for LYRICS/SYNCEDLYRICS tags inside FLAC Vorbis comments."""
    try:
        with flac_path.open("rb") as fh:
            head = fh.read(4)
            if head[:3] == b"ID3":
                rest = fh.read(6)
                if len(rest) < 6:
                    return None
                sz = rest[2:6]
                id3_size = ((sz[0] & 0x7F) << 21) | ((sz[1] & 0x7F) << 14) | ((sz[2] & 0x7F) << 7) | (sz[3] & 0x7F)
                fh.seek(id3_size, os.SEEK_CUR)
                head = fh.read(4)
            if head != b"fLaC":
                return None

            while True:
                blk_hdr = fh.read(4)
                if len(blk_hdr) < 4:
                    break
                is_last = bool(blk_hdr[0] & 0x80)
                blk_type = blk_hdr[0] & 0x7F
                blk_len = (blk_hdr[1] << 16) | (blk_hdr[2] << 8) | blk_hdr[3]
                if blk_type == 4:  # VORBIS_COMMENT
                    payload = fh.read(blk_len)
                    if len(payload) == blk_len:
                        found = _scan_vorbis_comments_for_lyrics(payload)
                        if found:
                            return found
                else:
                    fh.seek(blk_len, os.SEEK_CUR)
                if is_last:
                    break
    except OSError:
        return None
    return None


def _scan_vorbis_comments_for_lyrics(payload: bytes) -> str | None:
    if len(payload) < 8:
        return None
    offset = 0
    candidates: list[tuple[int, str]] = []
    try:
        (vendor_len,) = struct.unpack_from("<I", payload, offset)
        offset += 4 + vendor_len
        if offset + 4 > len(payload):
            return None
        (count,) = struct.unpack_from("<I", payload, offset)
        offset += 4
        for _ in range(count):
            if offset + 4 > len(payload):
                break
            (item_len,) = struct.unpack_from("<I", payload, offset)
            offset += 4
            if offset + item_len > len(payload):
                break
            raw = payload[offset : offset + item_len]
            offset += item_len
            eq = raw.find(b"=")
            if eq <= 0:
                continue
            key = raw[:eq].decode("ascii", errors="ignore").lower()
            if "lyric" in key or key in ("uslt", "sylt"):
                text = raw[eq + 1 :].decode("utf-8", errors="replace")
                prio = 0 if "sync" in key else 1
                candidates.append((prio, text))
    except struct.error:
        return None

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    for _, text in candidates:
        if _TIMESTAMP_RE.search(text):
            return text
    return None


def _extract_embedded_lyrics_ffprobe(audio_path: Path) -> str | None:
    """Extract embedded synced lyrics from tags via ffprobe (MP3, M4A, OGG, OPUS, etc.)."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(audio_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        payload = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None

    tag_dicts: list[dict[str, object]] = []
    fmt_tags = (payload.get("format") or {}).get("tags")
    if isinstance(fmt_tags, dict):
        tag_dicts.append(fmt_tags)
    for stream in payload.get("streams") or []:
        st_tags = stream.get("tags")
        if isinstance(st_tags, dict):
            tag_dicts.append(st_tags)

    candidates: list[tuple[int, str]] = []
    for tags in tag_dicts:
        for k, v in tags.items():
            if not isinstance(v, str) or not v.strip():
                continue
            kl = str(k).lower()
            if "lyric" in kl or kl in ("uslt", "sylt", "©lyr"):
                prio = 0 if "sync" in kl else 1
                candidates.append((prio, v))

    candidates.sort(key=lambda item: item[0])
    for _, text in candidates:
        if _TIMESTAMP_RE.search(text):
            return text
    return None


class LyricsManager:
    """Loads and caches synchronized LRC lyrics from sidecar files and embedded tags."""

    def __init__(self) -> None:
        self._cache: dict[Path, SyncedLyrics | None] = {}

    def get_lyrics(self, audio_path: Path) -> SyncedLyrics | None:
        """Resolve synchronized lyrics for audio_path (.lrc sidecar first, then embedded tags)."""
        resolved = audio_path.resolve()
        if resolved in self._cache:
            return self._cache[resolved]

        lyrics: SyncedLyrics | None = None

        # 1. Sidecar .lrc file next to the audio file
        lrc_file = find_sidecar_lrc(resolved)
        if lrc_file is not None:
            raw = _read_text_with_fallback(lrc_file)
            if raw:
                lyrics = parse_lrc(raw, source=str(lrc_file))

        # 2. Fast native FLAC embedded lyrics tag
        if lyrics is None and resolved.suffix.lower() == ".flac":
            raw = _extract_flac_vorbis_lyrics(resolved)
            if raw:
                lyrics = parse_lrc(raw, source="embedded:flac")

        # 3. Embedded lyrics tag via ffprobe (MP3 USLT/lyrics-xxx, M4A, OGG, OPUS, etc.)
        if lyrics is None:
            raw = _extract_embedded_lyrics_ffprobe(resolved)
            if raw:
                lyrics = parse_lrc(raw, source="embedded:tag")

        self._cache[resolved] = lyrics
        return lyrics
