"""Unit and integration tests for climusic-tagger backend and PyQt6 GUI."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from climusic.cover import CoverManager
from climusic.lyrics import LyricsManager
from climusic.tagger import TrackTags, read_track_tags, write_track_tags


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("metaflac"),
    "Requires ffmpeg, ffprobe, and metaflac",
)
class TestTagger(unittest.TestCase):
    def _make_cover_png(self, path: Path) -> None:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=0x44aaee:s=128x128",
                "-frames:v",
                "1",
                str(path),
            ],
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))

    def test_flac_lossless_tags_cover_and_synced_lyrics_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flac = root / "01 - Track.flac"
            cover = root / "art.png"
            cache = root / "cache"
            self._make_cover_png(cover)

            subprocess.run(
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
                    str(flac),
                ],
                check=True,
            )

            lrc_body = "[00:00.50] Primera línea con acentó\n[00:02.25] Segunda línea ñ\n"
            new_tags = TrackTags(
                path=flac,
                title="Canción FLAC",
                artist="Artista Prueba",
                album_artist="Artista Álbum",
                album="Disco Lossless",
                genre="Rock",
                year="1994",
                track_number="3",
                disc_number="1",
                lyrics=lrc_body,
            )
            write_track_tags(
                new_tags,
                new_cover_path=cover,
                embed_lyrics=True,
                save_sidecar_lrc=False,
            )

            loaded = read_track_tags(flac)
            self.assertEqual(loaded.title, "Canción FLAC")
            self.assertEqual(loaded.artist, "Artista Prueba")
            self.assertEqual(loaded.album_artist, "Artista Álbum")
            self.assertEqual(loaded.album, "Disco Lossless")
            self.assertEqual(loaded.genre, "Rock")
            self.assertEqual(loaded.year, "1994")
            self.assertEqual(loaded.track_number, "3")
            self.assertEqual(loaded.disc_number, "1")
            self.assertTrue(loaded.has_synced_lyrics)
            self.assertEqual(loaded.synced_line_count, 2)
            self.assertIsNotNone(loaded.cover_bytes)
            self.assertEqual(loaded.cover_ext, ".png")

            # Verify climusic's CoverManager and LyricsManager read them cleanly
            cov_mgr = CoverManager(cache_dir=cache)
            extracted_cov = cov_mgr.extract_embedded_cover(flac)
            self.assertIsNotNone(extracted_cov)

            lyr_mgr = LyricsManager()
            synced = lyr_mgr.get_lyrics(flac)
            self.assertIsNotNone(synced)
            assert synced is not None
            self.assertEqual(synced.window_at(1.0), ("", "Primera línea con acentó", "Segunda línea ñ"))

            # Verify cover removal works cleanly
            write_track_tags(loaded, remove_cover=True, embed_lyrics=True)
            after_rm = read_track_tags(flac)
            self.assertIsNone(after_rm.cover_bytes)
            self.assertEqual(after_rm.title, "Canción FLAC")

    def test_mp3_tags_cover_embedded_and_sidecar_lrc_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mp3 = root / "02 - Song.mp3"
            cover = root / "art.jpg"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0xee6622:s=128x128",
                    "-frames:v",
                    "1",
                    str(cover),
                ],
                check=True,
            )
            subprocess.run(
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
                    str(mp3),
                ],
                check=True,
            )

            lrc_body = "[00:01.00] Verso uno\n[00:03.50] Verso dos\n"
            write_track_tags(
                TrackTags(
                    path=mp3,
                    title="Canción MP3",
                    artist="Banda MP3",
                    album="Álbum MP3",
                    genre="Indie",
                    year="2020",
                    track_number="2",
                    lyrics=lrc_body,
                ),
                new_cover_path=cover,
                embed_lyrics=True,
                save_sidecar_lrc=True,
            )

            self.assertTrue(mp3.with_suffix(".lrc").exists())
            loaded = read_track_tags(mp3)
            self.assertEqual(loaded.title, "Canción MP3")
            self.assertEqual(loaded.artist, "Banda MP3")
            self.assertEqual(loaded.album, "Álbum MP3")
            self.assertEqual(loaded.year, "2020")
            self.assertTrue(loaded.has_synced_lyrics)
            self.assertIsNotNone(loaded.cover_bytes)

    def test_pyqt6_gui_offscreen_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            cache_dir = Path(tmp) / "cache"
            (root / "unsorted").mkdir(parents=True)
            flac1 = root / "unsorted" / "x88291_raw.flac"
            flac2 = root / "unsorted" / "y11002_raw.flac"
            for fpath, title, artist, album, genre, year in (
                (flac1, "Canción Alfa", "Soda Estéreo", "Signos", "Rock", "1986"),
                (flac2, "Canción Beta", "Miles Davis", "Kind of Blue", "Jazz", "1959"),
            ):
                subprocess.run(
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
                        f"TITLE={title}",
                        "-metadata",
                        f"ARTIST={artist}",
                        "-metadata",
                        f"ALBUM={album}",
                        "-metadata",
                        f"GENRE={genre}",
                        "-metadata",
                        f"DATE={year}",
                        str(fpath),
                    ],
                    check=True,
                )

            src_path = str((Path(__file__).resolve().parent.parent / "src").resolve())
            env = dict(os.environ, PYTHONPATH=src_path, QT_QPA_PLATFORM="offscreen")
            script = f"""
from pathlib import Path
from PyQt6.QtWidgets import QApplication
from climusic.tagger_gui import TaggerMainWindow
from climusic.tagger import read_track_tags

app = QApplication([])
win = TaggerMainWindow(cache_dir=Path({str(cache_dir)!r}))
win.load_paths([Path({str(root)!r})], sync_index=True)

# Tree top-level groups must be organized by Artist metadata, NOT raw folder/filename
top_labels = [win.track_tree.topLevelItem(i).text(0) for i in range(win.track_tree.topLevelItemCount())]
assert any("Miles Davis" in lbl for lbl in top_labels), top_labels
assert any("Soda Estéreo" in lbl for lbl in top_labels), top_labels

# Metadata search (accent-insensitive) finds song by artist/album/genre despite random filename
win.filter_input.setText("soda signos")
leaves = win._iter_track_items()
assert len(leaves) == 1, [l.text(0) for l in leaves]
assert "Canción Alfa" in leaves[0].text(0), leaves[0].text(0)
assert "x88291_raw" not in leaves[0].text(0), leaves[0].text(0)

# Edit metadata + synced lyrics and save
win._focus_tree_item(leaves[0], load_form=True)
win.ed_title.setText("Persiana Americana")
win.lyrics_edit.setPlainText("[00:01.00] Hola GUI\\n[00:04.00] Adiós GUI\\n")
assert "2 líneas sincronizadas" in win.lbl_lrc_status.text()
assert win._save_current() is True

saved = read_track_tags(Path({str(flac1)!r}))
assert saved.title == "Persiana Americana", saved
assert saved.synced_line_count == 2, saved
win.close()
print("GUI_SMOKE_OK")
"""
            proc = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                env=env,
                timeout=12.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("GUI_SMOKE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
