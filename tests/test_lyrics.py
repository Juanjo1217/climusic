"""Unit and integration tests for synchronized LRC lyrics parsing and loading."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from climusic.lyrics import LyricsManager, parse_lrc


class TestLyrics(unittest.TestCase):
    def test_parse_lrc_formats_multi_timestamps_offset_and_enhanced(self) -> None:
        raw = """
        [ar:Pink Floyd]
        [ti:Time]
        [offset:500]
        [00:05.50][00:20.00] Ticking away the moments
        [00:10.000] <00:10.00>Fritter <00:10.50>and waste the hours
        [00:15:25] In an offhand way
        [00:18.00]
        """
        synced = parse_lrc(raw)
        self.assertIsNotNone(synced)
        assert synced is not None
        self.assertEqual(len(synced), 5)

        # Positive offset 500ms shifts timestamps earlier by 0.5s
        self.assertAlmostEqual(synced.lines[0].timestamp, 5.0, places=2)
        self.assertEqual(synced.lines[0].text, "Ticking away the moments")
        self.assertAlmostEqual(synced.lines[1].timestamp, 9.5, places=2)
        self.assertEqual(synced.lines[1].text, "Fritter and waste the hours")
        self.assertAlmostEqual(synced.lines[2].timestamp, 14.75, places=2)
        self.assertEqual(synced.lines[2].text, "In an offhand way")
        # Instrumental break empty line
        self.assertAlmostEqual(synced.lines[3].timestamp, 17.5, places=2)
        self.assertEqual(synced.lines[3].text, "")
        # Expanded second timestamp of repeated line
        self.assertAlmostEqual(synced.lines[4].timestamp, 19.5, places=2)
        self.assertEqual(synced.lines[4].text, "Ticking away the moments")

    def test_three_line_window_sliding(self) -> None:
        raw = """
        [00:02.00] Line one
        [00:05.00] Line two
        [00:08.00] Line three
        """
        synced = parse_lrc(raw)
        assert synced is not None

        # Before first line: preview first line on bottom row
        self.assertEqual(synced.window_at(0.5), ("", "", "Line one"))
        # On first line
        self.assertEqual(synced.window_at(2.5), ("", "Line one", "Line two"))
        # On middle line (all 3 lines populated, center active)
        self.assertEqual(synced.window_at(6.0), ("Line one", "Line two", "Line three"))
        # On last line
        self.assertEqual(synced.window_at(12.0), ("Line two", "Line three", ""))

    def test_sidecar_lrc_loading_and_caching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "01 - Track.flac"
            audio.write_bytes(b"fake")
            lrc = root / "01 - Track.LRC"
            lrc.write_text("[00:01.00] Hola mundo\n[00:04.00] Segunda línea\n", encoding="utf-8")

            mgr = LyricsManager()
            synced = mgr.get_lyrics(audio)
            self.assertIsNotNone(synced)
            assert synced is not None
            self.assertEqual(synced.window_at(1.5), ("", "Hola mundo", "Segunda línea"))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires ffmpeg and ffprobe")
    def test_embedded_synced_lyrics_in_flac_and_mp3(self) -> None:
        lrc_text = "[00:00.50] Primera frase\n[00:02.00] Segunda frase\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flac = root / "song.flac"
            mp3 = root / "song.mp3"

            r1 = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1",
                    "-c:a",
                    "flac",
                    "-metadata",
                    f"LYRICS={lrc_text}",
                    str(flac),
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr.decode(errors="replace"))

            r2 = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1",
                    "-c:a",
                    "libmp3lame",
                    "-metadata",
                    f"lyrics-eng={lrc_text}",
                    str(mp3),
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr.decode(errors="replace"))

            mgr = LyricsManager()
            flac_lyrics = mgr.get_lyrics(flac)
            self.assertIsNotNone(flac_lyrics)
            assert flac_lyrics is not None
            self.assertEqual(flac_lyrics.source, "embedded:flac")
            self.assertEqual(flac_lyrics.window_at(0.8), ("", "Primera frase", "Segunda frase"))

            mp3_lyrics = mgr.get_lyrics(mp3)
            self.assertIsNotNone(mp3_lyrics)
            assert mp3_lyrics is not None
            self.assertEqual(mp3_lyrics.window_at(2.5), ("Primera frase", "Segunda frase", ""))


if __name__ == "__main__":
    unittest.main()
