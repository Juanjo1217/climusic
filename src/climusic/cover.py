"""Album cover discovery, original-resolution extraction, high-res rendering (Kitty/Sixel/Sextants), and dynamic colors."""

from __future__ import annotations

import base64
import colorsys
import hashlib
import json
import os
import shutil
import struct
import subprocess
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from climusic.models import CoverProtocol, ThemeColors

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp"})
PRIORITY_COVER_NAMES = ("cover", "folder", "front", "album", "artwork", "thumb")
KITTY_IMAGE_ID = 42


def _sniff_image_ext(data: bytes) -> str | None:
    """Detect image file extension from raw magic bytes."""
    if len(data) < 4:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return None


def _parse_flac_picture_block(payload: bytes) -> tuple[int, bytes, str] | None:
    """Parse a FLAC METADATA_BLOCK_PICTURE payload into (picture_type, raw_image_bytes, ext)."""
    if len(payload) < 32:
        return None
    offset = 0
    try:
        (pic_type, mime_len) = struct.unpack_from(">II", payload, offset)
        offset += 8 + mime_len
        if offset + 4 > len(payload):
            return None
        (desc_len,) = struct.unpack_from(">I", payload, offset)
        offset += 4 + desc_len
        # Skip width, height, color depth, indexed color count (4 * 4 bytes)
        offset += 16
        if offset + 4 > len(payload):
            return None
        (data_len,) = struct.unpack_from(">I", payload, offset)
        offset += 4
        if data_len <= 0 or offset + data_len > len(payload):
            return None
        img_bytes = payload[offset : offset + data_len]
    except struct.error:
        return None

    ext = _sniff_image_ext(img_bytes)
    if ext is None:
        return None
    return pic_type, img_bytes, ext


def _parse_vorbis_comment_pictures(payload: bytes) -> list[tuple[int, bytes, str]]:
    """Extract embedded pictures from Vorbis comments (METADATA_BLOCK_PICTURE / COVERART)."""
    pictures: list[tuple[int, bytes, str]] = []
    if len(payload) < 8:
        return pictures
    offset = 0
    try:
        (vendor_len,) = struct.unpack_from("<I", payload, offset)
        offset += 4 + vendor_len
        if offset + 4 > len(payload):
            return pictures
        (comment_count,) = struct.unpack_from("<I", payload, offset)
        offset += 4
        for _ in range(comment_count):
            if offset + 4 > len(payload):
                break
            (item_len,) = struct.unpack_from("<I", payload, offset)
            offset += 4
            if offset + item_len > len(payload):
                break
            raw_comment = payload[offset : offset + item_len]
            offset += item_len
            eq_idx = raw_comment.find(b"=")
            if eq_idx <= 0:
                continue
            key = raw_comment[:eq_idx].decode("ascii", errors="ignore").upper()
            val = raw_comment[eq_idx + 1 :]
            if key == "METADATA_BLOCK_PICTURE":
                try:
                    decoded = base64.b64decode(val)
                except Exception:
                    continue
                parsed = _parse_flac_picture_block(decoded)
                if parsed is not None:
                    pictures.append(parsed)
            elif key == "COVERART":
                try:
                    decoded = base64.b64decode(val)
                except Exception:
                    continue
                ext = _sniff_image_ext(decoded)
                if ext is not None:
                    pictures.append((3, decoded, ext))
    except struct.error:
        return pictures
    return pictures


def extract_flac_picture_bytes(flac_path: Path) -> tuple[bytes, str] | None:
    """Read native FLAC PICTURE (type 6) or Vorbis Comment cover directly without ffmpeg."""
    pictures: list[tuple[int, bytes, str]] = []
    try:
        with flac_path.open("rb") as fh:
            head = fh.read(4)
            # Skip optional prepended ID3v2 tag if present on non-standard FLAC files
            if head[:3] == b"ID3":
                rest_hdr = fh.read(6)
                if len(rest_hdr) < 6:
                    return None
                size_bytes = rest_hdr[2:6]
                id3_size = (
                    ((size_bytes[0] & 0x7F) << 21)
                    | ((size_bytes[1] & 0x7F) << 14)
                    | ((size_bytes[2] & 0x7F) << 7)
                    | (size_bytes[3] & 0x7F)
                )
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

                if blk_type == 6:  # PICTURE block
                    payload = fh.read(blk_len)
                    if len(payload) == blk_len:
                        parsed = _parse_flac_picture_block(payload)
                        if parsed is not None:
                            pictures.append(parsed)
                elif blk_type == 4:  # VORBIS_COMMENT block
                    payload = fh.read(blk_len)
                    if len(payload) == blk_len:
                        pictures.extend(_parse_vorbis_comment_pictures(payload))
                else:
                    fh.seek(blk_len, os.SEEK_CUR)

                if is_last:
                    break
    except OSError:
        return None

    if not pictures:
        return None

    # Prefer picture type 3 (Front Cover), then type 0 (Other), then any other
    def _priority(item: tuple[int, bytes, str]) -> int:
        pic_type = item[0]
        if pic_type == 3:
            return 0
        if pic_type == 0:
            return 1
        return 2

    pictures.sort(key=_priority)
    _, img_bytes, ext = pictures[0]
    return img_bytes, ext

DEFAULT_THEME = ThemeColors(
    accent_rgb=(137, 180, 250),
    accent_256=111,
    secondary_256=147,
    muted_256=244,
    is_dynamic=False,
)

_CUBE_LEVELS = (0, 95, 135, 175, 215, 255)


@dataclass(frozen=True)
class RenderedCover:
    """Rendered cover payload ready for terminal display."""

    protocol: str  # "kitty", "sixel", or "symbols"
    payload: str
    width: int
    height: int
    source_path: Path


def detect_cover_protocol(
    configured: CoverProtocol = CoverProtocol.AUTO,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the best supported cover rendering protocol for the active terminal."""
    if configured != CoverProtocol.AUTO:
        return configured.value

    environ = env if env is not None else os.environ
    # Inside tmux/screen without explicit passthrough, high-res Unicode symbols are safest
    if environ.get("TMUX") or environ.get("STY"):
        return CoverProtocol.SYMBOLS.value

    term = environ.get("TERM", "").lower()
    term_program = environ.get("TERM_PROGRAM", "").lower()

    if environ.get("KITTY_WINDOW_ID") or "kitty" in term or term_program in ("wezterm", "ghostty"):
        return CoverProtocol.KITTY.value

    if (
        environ.get("KONSOLE_VERSION")
        or environ.get("KONSOLE_DBUS_SESSION")
        or "foot" in term
        or "sixel" in term
        or "mlterm" in term
    ):
        return CoverProtocol.SIXEL.value

    return CoverProtocol.SYMBOLS.value


def encode_kitty_graphics(
    png_bytes: bytes,
    cols: int,
    rows: int,
    image_id: int = KITTY_IMAGE_ID,
) -> str:
    """Encode PNG bytes as a chunked Kitty Graphics Protocol APC sequence (quiet mode q=2)."""
    if not png_bytes or cols < 1 or rows < 1:
        return ""
    b64 = base64.standard_b64encode(png_bytes).decode("ascii")
    chunk_size = 4096
    chunks = [b64[i : i + chunk_size] for i in range(0, len(b64), chunk_size)]
    parts: list[str] = []
    total = len(chunks)
    for idx, chunk in enumerate(chunks):
        more = 1 if idx < total - 1 else 0
        if idx == 0:
            header = f"a=T,f=100,i={image_id},c={cols},r={rows},C=1,q=2,m={more}"
        else:
            header = f"m={more}"
        parts.append(f"\x1b_G{header};{chunk}\x1b\\")
    return "".join(parts)


def kitty_delete_sequence(image_id: int = KITTY_IMAGE_ID) -> str:
    """Return Kitty Graphics Protocol sequence to delete a placed image cleanly."""
    return f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\"


def rgb_to_xterm256(r: int, g: int, b: int) -> int:
    """Map an (r, g, b) triple (0..255) to the nearest xterm-256 palette index (16..255)."""
    r = max(0, min(255, int(r)))
    g = max(0, min(255, int(g)))
    b = max(0, min(255, int(b)))

    def _nearest_cube_idx(val: int) -> int:
        best_i = 0
        best_d = 999
        for i, lvl in enumerate(_CUBE_LEVELS):
            d = abs(val - lvl)
            if d < best_d:
                best_d = d
                best_i = i
        return best_i

    ri = _nearest_cube_idx(r)
    gi = _nearest_cube_idx(g)
    bi = _nearest_cube_idx(b)
    cr, cg, cb = _CUBE_LEVELS[ri], _CUBE_LEVELS[gi], _CUBE_LEVELS[bi]
    cube_index = 16 + 36 * ri + 6 * gi + bi
    cube_dist = (r - cr) ** 2 + (g - cg) ** 2 + (b - cb) ** 2

    gray_avg = (r + g + b) / 3.0
    gray_step = max(0, min(23, int(round((gray_avg - 8.0) / 10.0))))
    gv = 8 + gray_step * 10
    gray_index = 232 + gray_step
    gray_dist = (r - gv) ** 2 + (g - gv) ** 2 + (b - gv) ** 2

    return gray_index if gray_dist < cube_dist else cube_index


def find_folder_cover(directory: Path) -> Path | None:
    """Look for a cover image file in the track's album directory."""
    if not directory.is_dir():
        return None
    try:
        candidates = [
            p for p in directory.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS and not p.name.startswith(".")
        ]
    except OSError:
        return None

    if not candidates:
        return None

    by_stem = {p.stem.lower(): p for p in candidates}
    for name in PRIORITY_COVER_NAMES:
        if name in by_stem:
            return by_stem[name]
    for name in PRIORITY_COVER_NAMES:
        for stem, path in by_stem.items():
            if name in stem:
                return path

    candidates.sort(key=lambda p: p.name.lower())
    return candidates[0]


def extract_dominant_colors_from_rgb(raw_rgb: bytes) -> ThemeColors:
    """Analyze raw RGB24 pixel bytes and compute vibrant dynamic ThemeColors."""
    total_pixels = len(raw_rgb) // 3
    if total_pixels == 0:
        return DEFAULT_THEME

    buckets: dict[int, list[float]] = {}
    fallback_r = 0.0
    fallback_g = 0.0
    fallback_b = 0.0
    fallback_count = 0

    for idx in range(0, total_pixels * 3, 3):
        r = raw_rgb[idx]
        g = raw_rgb[idx + 1]
        b = raw_rgb[idx + 2]
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)

        if v > 0.15:
            fallback_r += r
            fallback_g += g
            fallback_b += b
            fallback_count += 1

        if v < 0.18 or (v > 0.94 and s < 0.18) or s < 0.22:
            continue

        weight = (s ** 1.4) * (1.0 - abs(v - 0.68) * 0.7)
        bucket_id = int(h * 18) % 18
        entry = buckets.get(bucket_id)
        if entry is None:
            buckets[bucket_id] = [weight, r * weight, g * weight, b * weight]
        else:
            entry[0] += weight
            entry[1] += r * weight
            entry[2] += g * weight
            entry[3] += b * weight

    if buckets:
        best = max(buckets.values(), key=lambda item: item[0])
        w = best[0]
        r_avg = best[1] / w
        g_avg = best[2] / w
        b_avg = best[3] / w
    elif fallback_count > 0:
        r_avg = fallback_r / fallback_count
        g_avg = fallback_g / fallback_count
        b_avg = fallback_b / fallback_count
    else:
        return DEFAULT_THEME

    h, s, v = colorsys.rgb_to_hsv(r_avg / 255.0, g_avg / 255.0, b_avg / 255.0)
    v_readable = max(0.62, min(0.95, v))
    s_readable = max(0.35, min(0.88, s)) if buckets else max(0.15, s)
    ar, ag, ab = colorsys.hsv_to_rgb(h, s_readable, v_readable)
    accent_rgb = (int(round(ar * 255)), int(round(ag * 255)), int(round(ab * 255)))

    sec_h = (h + 0.08) % 1.0
    sr, sg, sb = colorsys.hsv_to_rgb(sec_h, max(0.25, s_readable * 0.65), min(0.92, v_readable + 0.06))
    secondary_rgb = (int(round(sr * 255)), int(round(sg * 255)), int(round(sb * 255)))

    accent_256 = rgb_to_xterm256(*accent_rgb)
    secondary_256 = rgb_to_xterm256(*secondary_rgb)
    if secondary_256 == accent_256:
        secondary_256 = rgb_to_xterm256(
            min(255, accent_rgb[0] + 40),
            min(255, accent_rgb[1] + 40),
            min(255, accent_rgb[2] + 40),
        )

    return ThemeColors(
        accent_rgb=accent_rgb,
        accent_256=accent_256,
        secondary_256=secondary_256,
        muted_256=244,
        is_dynamic=True,
    )


class CoverManager:
    """Resolves original-resolution covers, caches Kitty/Sixel/Sextant renders, and extracts dynamic colors."""

    def __init__(self, cache_dir: Path | None = None, max_render_cache: int = 32) -> None:
        self.cache_dir = (cache_dir / "covers") if cache_dir else None
        self._max_render_cache = max_render_cache
        self._render_cache: OrderedDict[tuple[Path, str, int, int], RenderedCover] = OrderedDict()
        self._theme_cache: dict[Path, ThemeColors] = {}
        self._no_embedded: set[Path] = set()
        self._has_chafa = shutil.which("chafa") is not None
        self._has_ffmpeg = shutil.which("ffmpeg") is not None
        self._has_ffprobe = shutil.which("ffprobe") is not None

    def find_cover(self, audio_path: Path) -> Path | None:
        """Find folder cover or extract embedded artwork in original resolution."""
        folder_cover = find_folder_cover(audio_path.parent)
        if folder_cover is not None:
            return folder_cover
        return self.extract_embedded_cover(audio_path)

    def _detect_embedded_image_ext(self, audio_path: Path) -> str:
        """Inspect embedded cover stream codec so we can copy it losslessly without re-encoding."""
        if not self._has_ffprobe:
            return ".jpg"
        try:
            proc = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(audio_path),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            codec = proc.stdout.strip().lower()
            if codec == "png":
                return ".png"
            if codec == "webp":
                return ".webp"
            if codec == "bmp":
                return ".bmp"
        except (OSError, subprocess.SubprocessError):
            pass
        return ".jpg"

    def _extract_vorbis_tag_cover(self, audio_path: Path) -> tuple[bytes, str] | None:
        """Fallback for OGG/OPUS/Vorbis containers carrying base64 METADATA_BLOCK_PICTURE or COVERART."""
        if not self._has_ffprobe:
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

        for tags in tag_dicts:
            for k, v in tags.items():
                if not isinstance(v, str) or not v.strip():
                    continue
                ku = str(k).upper()
                if ku == "METADATA_BLOCK_PICTURE":
                    try:
                        decoded = base64.b64decode(v)
                    except Exception:
                        continue
                    parsed = _parse_flac_picture_block(decoded)
                    if parsed is not None:
                        return parsed[1], parsed[2]
                elif ku == "COVERART":
                    try:
                        decoded = base64.b64decode(v)
                    except Exception:
                        continue
                    ext = _sniff_image_ext(decoded)
                    if ext is not None:
                        return decoded, ext
        return None

    def extract_embedded_cover(self, audio_path: Path) -> Path | None:
        """Extract embedded album artwork in original resolution into cache directory."""
        if self.cache_dir is None:
            return None
        resolved = audio_path.resolve()
        if resolved in self._no_embedded:
            return None
        try:
            st = resolved.stat()
        except OSError:
            return None

        key_src = f"orig2:{resolved}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8")
        digest = hashlib.sha1(key_src).hexdigest()[:16]

        for ext in (".png", ".jpg", ".webp", ".bmp", ".gif"):
            existing = self.cache_dir / f"{digest}{ext}"
            if existing.exists() and existing.stat().st_size > 0:
                return existing

        # 1. Native fast bit-exact parser for FLAC (handles block type 6 PICTURE,
        #    Vorbis Comment METADATA_BLOCK_PICTURE, COVERART, and ID3v2-prefixed FLACs)
        if resolved.suffix.lower() == ".flac":
            flac_pic = extract_flac_picture_bytes(resolved)
            if flac_pic is not None:
                img_bytes, ext = flac_pic
                try:
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    target = self.cache_dir / f"{digest}{ext}"
                    target.write_bytes(img_bytes)
                    return target
                except OSError:
                    pass

        # 2. ffmpeg video/attached_pic stream extraction (MP3, M4A, WMA, AIFF, fallback FLAC)
        if self._has_ffmpeg:
            ext = self._detect_embedded_image_ext(resolved)
            target = self.cache_dir / f"{digest}{ext}"
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                proc = subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-y",
                        "-i",
                        str(resolved),
                        "-an",
                        "-map",
                        "0:v:0",
                        "-c:v",
                        "copy",
                        "-f",
                        "image2",
                        "-update",
                        "1",
                        "-frames:v",
                        "1",
                        str(target),
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
                if proc.returncode != 0 or not target.exists() or target.stat().st_size == 0:
                    try:
                        if target.exists():
                            target.unlink()
                    except OSError:
                        pass
                    target = self.cache_dir / f"{digest}.jpg"
                    proc = subprocess.run(
                        [
                            "ffmpeg",
                            "-v",
                            "error",
                            "-y",
                            "-i",
                            str(resolved),
                            "-an",
                            "-map",
                            "0:v:0",
                            "-f",
                            "image2",
                            "-update",
                            "1",
                            "-frames:v",
                            "1",
                            "-q:v",
                            "1",
                            str(target),
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=8.0,
                        check=False,
                    )
                if proc.returncode == 0 and target.exists() and target.stat().st_size > 0:
                    # Verify real magic bytes match extension
                    sniffed = _sniff_image_ext(target.read_bytes()[:16])
                    if sniffed and sniffed != target.suffix:
                        renamed = self.cache_dir / f"{digest}{sniffed}"
                        target.replace(renamed)
                        return renamed
                    return target
                if target.exists():
                    target.unlink()
            except (OSError, subprocess.SubprocessError):
                try:
                    if target.exists():
                        target.unlink()
                except OSError:
                    pass

        # 3. Vorbis comment fallback via ffprobe (for OGG / OPUS / unusual containers)
        tag_pic = self._extract_vorbis_tag_cover(resolved)
        if tag_pic is not None:
            img_bytes, ext = tag_pic
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                target = self.cache_dir / f"{digest}{ext}"
                target.write_bytes(img_bytes)
                return target
            except OSError:
                pass

        self._no_embedded.add(resolved)
        return None

    def render_cover(
        self,
        image_path: Path,
        width: int,
        height: int,
        protocol: str = "symbols",
    ) -> RenderedCover | None:
        """Render cover art using Kitty graphics, Sixel graphics, or high-res sextant symbols."""
        if width < 4 or height < 2:
            return None
        resolved = image_path.resolve()
        cache_key = (resolved, protocol, width, height)
        if cache_key in self._render_cache:
            self._render_cache.move_to_end(cache_key)
            return self._render_cache[cache_key]

        rendered: RenderedCover | None = None
        if protocol == CoverProtocol.KITTY.value:
            rendered = self._render_kitty(resolved, width, height)
        elif protocol == CoverProtocol.SIXEL.value:
            rendered = self._render_sixel(resolved, width, height)

        if rendered is None:
            ansi = self.render_ansi(resolved, width, height)
            if ansi:
                rendered = RenderedCover(
                    protocol=CoverProtocol.SYMBOLS.value,
                    payload=ansi,
                    width=width,
                    height=height,
                    source_path=resolved,
                )

        if rendered is not None:
            self._render_cache[cache_key] = rendered
            while len(self._render_cache) > self._max_render_cache:
                self._render_cache.popitem(last=False)
        return rendered

    def _render_kitty(self, image_path: Path, width: int, height: int) -> RenderedCover | None:
        """Prepare a crisp HiDPI PNG (up to 720px) and encode for Kitty Graphics Protocol."""
        png_bytes: bytes | None = None
        if self._has_ffmpeg:
            # Square/aspect-preserved high-res PNG scaled cleanly with Lanczos
            target_px = min(768, max(360, height * 32))
            try:
                proc = subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-i",
                        str(image_path),
                        "-vf",
                        f"scale='min({target_px},iw)':'min({target_px},ih)':force_original_aspect_ratio=decrease:flags=lanczos",
                        "-frames:v",
                        "1",
                        "-f",
                        "image2pipe",
                        "-vcodec",
                        "png",
                        "-",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    png_bytes = proc.stdout
            except (OSError, subprocess.SubprocessError):
                png_bytes = None
        elif image_path.suffix.lower() == ".png":
            try:
                png_bytes = image_path.read_bytes()
            except OSError:
                png_bytes = None

        if not png_bytes:
            return None

        seq = encode_kitty_graphics(png_bytes, cols=width, rows=height)
        if not seq:
            return None
        return RenderedCover(
            protocol=CoverProtocol.KITTY.value,
            payload=seq,
            width=width,
            height=height,
            source_path=image_path,
        )

    def _render_sixel(self, image_path: Path, width: int, height: int) -> RenderedCover | None:
        """Render pixel-accurate Sixel graphics via chafa for Konsole/Foot/Sixel terminals."""
        if not self._has_chafa:
            return None
        cmd = [
            "chafa",
            "--probe=off",
            "-f",
            "sixels",
            "--animate=off",
            "--work=9",
            f"--size={width}x{height}",
            str(image_path),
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

        if proc.returncode != 0 or not proc.stdout:
            return None
        return RenderedCover(
            protocol=CoverProtocol.SIXEL.value,
            payload=proc.stdout,
            width=width,
            height=height,
            source_path=image_path,
        )

    def render_ansi(self, image_path: Path, width: int, height: int) -> str | None:
        """Render image_path to high-res ANSI-256 sextant/quad/half-block art using chafa."""
        if not self._has_chafa or width < 4 or height < 2:
            return None
        resolved = image_path.resolve()
        cmd = [
            "chafa",
            "--probe=off",
            "-f",
            "symbols",
            "-c",
            "256",
            "--color-space=din99d",
            "--symbols=sextant+quad+half+block+space",
            "--work=9",
            "--animate=off",
            f"--size={width}x{height}",
            str(resolved),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=4.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        if proc.returncode != 0 or not proc.stdout:
            return None

        return proc.stdout.rstrip("\n")

    def extract_theme(self, image_path: Path | None) -> ThemeColors:
        """Extract dominant dynamic colors from cover image via ffmpeg RGB downscale."""
        if image_path is None or not self._has_ffmpeg:
            return DEFAULT_THEME
        resolved = image_path.resolve()
        if resolved in self._theme_cache:
            return self._theme_cache[resolved]

        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(resolved),
                    "-vf",
                    "scale=32:32",
                    "-frames:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=4.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return DEFAULT_THEME

        if proc.returncode != 0 or len(proc.stdout) < 3:
            return DEFAULT_THEME

        theme = extract_dominant_colors_from_rgb(proc.stdout)
        self._theme_cache[resolved] = theme
        return theme
