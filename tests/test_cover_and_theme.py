"""Tests for album cover discovery, chafa rendering, and dynamic theme extraction."""

from __future__ import annotations

import base64
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from climusic.cover import (
    CoverManager,
    detect_cover_protocol,
    encode_kitty_graphics,
    extract_dominant_colors_from_rgb,
    extract_flac_picture_bytes,
    find_folder_cover,
    kitty_delete_sequence,
    rgb_to_xterm256,
)
from climusic.models import CoverProtocol
from climusic.ui.ansi_art import parse_ansi_art


class TestCoverAndTheme(unittest.TestCase):
    def test_detect_cover_protocol(self) -> None:
        self.assertEqual(detect_cover_protocol(CoverProtocol.AUTO, {"KITTY_WINDOW_ID": "1"}), "kitty")
        self.assertEqual(detect_cover_protocol(CoverProtocol.AUTO, {"KONSOLE_VERSION": "240800"}), "sixel")
        self.assertEqual(
            detect_cover_protocol(CoverProtocol.AUTO, {"KITTY_WINDOW_ID": "1", "TMUX": "/tmp/tmux"}),
            "symbols",
        )
        self.assertEqual(detect_cover_protocol(CoverProtocol.KITTY, {"TMUX": "/tmp/tmux"}), "kitty")

    def test_encode_kitty_graphics_chunking(self) -> None:
        payload = encode_kitty_graphics(b"\x89PNG" + b"A" * 5000, cols=30, rows=15)
        self.assertTrue(payload.startswith("\x1b_Ga=T,f=100,i=42,c=30,r=15,C=1,q=2,m=1;"))
        self.assertIn("\x1b_Gm=0;", payload)
        self.assertTrue(payload.endswith("\x1b\\"))
        self.assertIn("a=d", kitty_delete_sequence())

    def test_rgb_to_xterm256_primaries(self) -> None:
        self.assertEqual(rgb_to_xterm256(255, 0, 0), 196)
        self.assertEqual(rgb_to_xterm256(0, 255, 0), 46)
        self.assertEqual(rgb_to_xterm256(0, 0, 255), 21)

    def test_find_folder_cover_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            album = Path(tmp)
            (album / "random.png").write_bytes(b"x")
            (album / "folder.jpg").write_bytes(b"x")
            (album / "cover.png").write_bytes(b"x")
            self.assertEqual(find_folder_cover(album), album / "cover.png")

    def test_extract_dominant_colors_from_rgb_buffers(self) -> None:
        red_buf = bytes([230, 30, 30]) * 64
        red_theme = extract_dominant_colors_from_rgb(red_buf)
        self.assertTrue(red_theme.is_dynamic)
        self.assertGreater(red_theme.accent_rgb[0], red_theme.accent_rgb[1] + 80)
        self.assertGreater(red_theme.accent_rgb[0], red_theme.accent_rgb[2] + 80)

        cyan_buf = bytes([20, 210, 220]) * 64
        cyan_theme = extract_dominant_colors_from_rgb(cyan_buf)
        self.assertTrue(cyan_theme.is_dynamic)
        self.assertGreater(cyan_theme.accent_rgb[2], cyan_theme.accent_rgb[0] + 80)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("chafa"), "Requires ffmpeg and chafa")
    def test_embedded_cover_chafa_and_dynamic_theme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cover_png = root / "src_cover.png"
            audio_mp3 = root / "track.mp3"
            cache_dir = root / "cache"

            # Generate a solid vivid magenta image
            r1 = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0xee22aa:s=64x64",
                    "-frames:v",
                    "1",
                    str(cover_png),
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr.decode(errors="replace"))

            # Embed image into an mp3 inside an isolated subdir without folder cover
            isolated = root / "album_no_folder_img"
            isolated.mkdir()
            audio_mp3 = isolated / "song.mp3"
            r2 = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=330:duration=1",
                    "-i",
                    str(cover_png),
                    "-map",
                    "0:a",
                    "-map",
                    "1:v",
                    "-c:a",
                    "libmp3lame",
                    "-c:v",
                    "mjpeg",
                    "-id3v2_version",
                    "3",
                    str(audio_mp3),
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr.decode(errors="replace"))

            mgr = CoverManager(cache_dir=cache_dir)
            found = mgr.find_cover(audio_mp3)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertTrue(found.exists())

            ansi = mgr.render_ansi(found, width=16, height=8)
            self.assertIsNotNone(ansi)
            assert ansi is not None
            grid = parse_ansi_art(ansi)
            self.assertGreaterEqual(len(grid), 4)
            self.assertGreaterEqual(len(grid[0]), 8)

            theme = mgr.extract_theme(found)
            self.assertTrue(theme.is_dynamic)
            # Magenta has high R and B, lower G
            self.assertGreater(theme.accent_rgb[0], theme.accent_rgb[1] + 50)
            self.assertGreater(theme.accent_rgb[2], theme.accent_rgb[1] + 20)

            # Verify all three high-res render protocols
            kitty_res = mgr.render_cover(found, width=24, height=12, protocol="kitty")
            self.assertIsNotNone(kitty_res)
            assert kitty_res is not None
            self.assertEqual(kitty_res.protocol, "kitty")
            self.assertTrue(kitty_res.payload.startswith("\x1b_Ga=T,f=100"))

            sixel_res = mgr.render_cover(found, width=24, height=12, protocol="sixel")
            self.assertIsNotNone(sixel_res)
            assert sixel_res is not None
            self.assertEqual(sixel_res.protocol, "sixel")
            self.assertIn("\x1bP", sixel_res.payload)

            sym_res = mgr.render_cover(found, width=24, height=12, protocol="symbols")
            self.assertIsNotNone(sym_res)
            assert sym_res is not None
            self.assertEqual(sym_res.protocol, "symbols")
            self.assertGreaterEqual(len(parse_ansi_art(sym_res.payload)), 8)

    def test_flac_embedded_cover_all_variants(self) -> None:
        fake_png = b"\x89PNG\r\n\x1a\n" + b"PNGBODY123456"
        fake_jpg = b"\xff\xd8\xff\xe0" + b"JPGBODY123456"

        def _make_pic_payload(pic_type: int, mime: bytes, img: bytes) -> bytes:
            return (
                struct.pack(">II", pic_type, len(mime))
                + mime
                + struct.pack(">I", 0)
                + struct.pack(">IIII", 100, 100, 24, 0)
                + struct.pack(">I", len(img))
                + img
            )

        def _make_flac_block(blk_type: int, payload: bytes, is_last: bool) -> bytes:
            hdr0 = (0x80 if is_last else 0x00) | (blk_type & 0x7F)
            length = len(payload)
            return bytes([hdr0, (length >> 16) & 0xFF, (length >> 8) & 0xFF, length & 0xFF]) + payload

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache"
            mgr = CoverManager(cache_dir=cache)

            # 1. Native FLAC PICTURE blocks (Back Cover + Front Cover -> must pick Front Cover PNG!)
            pic_back = _make_pic_payload(4, b"image/jpeg", fake_jpg)
            pic_front = _make_pic_payload(3, b"image/png", fake_png)
            flac1 = root / "native_pic.flac"
            flac1.write_bytes(
                b"fLaC"
                + _make_flac_block(0, b"\x00" * 34, False)
                + _make_flac_block(6, pic_back, False)
                + _make_flac_block(6, pic_front, True)
            )
            extracted1 = mgr.extract_embedded_cover(flac1)
            self.assertIsNotNone(extracted1)
            assert extracted1 is not None
            self.assertEqual(extracted1.suffix, ".png")
            self.assertEqual(extracted1.read_bytes(), fake_png)

            # 2. FLAC with Vorbis Comment METADATA_BLOCK_PICTURE (base64)
            b64_pic = base64.b64encode(_make_pic_payload(3, b"image/jpeg", fake_jpg))
            comment = b"METADATA_BLOCK_PICTURE=" + b64_pic
            vendor = b"climusic"
            vc_payload = (
                struct.pack("<I", len(vendor))
                + vendor
                + struct.pack("<I", 1)
                + struct.pack("<I", len(comment))
                + comment
            )
            flac2 = root / "vorbis_comment_pic.flac"
            flac2.write_bytes(
                b"fLaC"
                + _make_flac_block(0, b"\x00" * 34, False)
                + _make_flac_block(4, vc_payload, True)
            )
            extracted2 = mgr.extract_embedded_cover(flac2)
            self.assertIsNotNone(extracted2)
            assert extracted2 is not None
            self.assertEqual(extracted2.suffix, ".jpg")
            self.assertEqual(extracted2.read_bytes(), fake_jpg)

            # 3. FLAC with prepended ID3v2 header + COVERART Vorbis Comment
            b64_art = base64.b64encode(fake_png)
            comment3 = b"COVERART=" + b64_art
            vc3 = (
                struct.pack("<I", len(vendor))
                + vendor
                + struct.pack("<I", 1)
                + struct.pack("<I", len(comment3))
                + comment3
            )
            id3_hdr = b"ID3\x03\x00\x00\x00\x00\x00\x04" + b"\x00\x00\x00\x00"
            flac3 = root / "id3_prefixed.flac"
            flac3.write_bytes(id3_hdr + b"fLaC" + _make_flac_block(4, vc3, True))
            raw3 = extract_flac_picture_bytes(flac3)
            self.assertEqual(raw3, (fake_png, ".png"))


if __name__ == "__main__":
    unittest.main()
