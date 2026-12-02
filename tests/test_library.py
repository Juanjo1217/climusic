"""Tests for MusicLibrary scanning, ffprobe metadata cache, and search."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from climusic.library import MusicLibrary, infer_track_from_path, normalize_text
from climusic.models import LibraryMode, LibrarySort


class TestLibrary(unittest.TestCase):
    def test_normalize_text_and_path_inference(self) -> None:
        self.assertEqual(normalize_text("  Soda   Estéreo — Canción  "), "soda estereo — cancion")
        root = Path("/music")
        track = infer_track_from_path(root / "Soda Stereo" / "Signos" / "03 - Persiana_Americana.flac", root)
        self.assertEqual(track.artist, "Soda Stereo")
        self.assertEqual(track.album, "Signos")
        self.assertEqual(track.track_number, 3)
        self.assertEqual(track.title, "Persiana Americana")

    def test_scan_browse_and_accent_insensitive_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album1 = root / "Café Tacvba" / "Re"
            album2 = root / "Pink Floyd" / "Animals"
            album1.mkdir(parents=True)
            album2.mkdir(parents=True)

            (album1 / "01 - La Ingrata.mp3").write_bytes(b"fake")
            (album1 / "02 - El Baile y el Salón.mp3").write_bytes(b"fake")
            (album2 / "01 - Pigs on the Wing.flac").write_bytes(b"fake")
            (album2 / "02 - Dogs.flac").write_bytes(b"fake")
            (root / "EmptyDir").mkdir()

            lib = MusicLibrary(root)
            tracks = lib.scan()
            self.assertEqual(len(tracks), 4)

            # EmptyDir must be excluded from browser entries
            top_entries = lib.list_entries(root)
            self.assertEqual([e.name for e in top_entries], ["Café Tacvba", "Pink Floyd"])

            # Accent-insensitive search
            results = lib.search("cafe salon")
            self.assertTrue(len(results) >= 1)
            self.assertEqual(results[0].tracks[0].title, "El Baile y el Salón")

            # Kew-style CLI query resolves album
            cli_tracks = lib.resolve_cli_query("animals")
            self.assertEqual(len(cli_tracks), 2)
            self.assertEqual(cli_tracks[0].title, "Pigs on the Wing")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires ffmpeg and ffprobe")
    def test_ffprobe_enrichment_and_disk_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            cache_dir = Path(tmp) / "cache"
            album = root / "TestArtist" / "TestAlbum"
            album.mkdir(parents=True)
            audio = album / "01 - rawname.mp3"

            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1",
                    "-metadata",
                    "title=Canción Real",
                    "-metadata",
                    "artist=Artista Real",
                    "-metadata",
                    "album=Álbum Real",
                    "-metadata",
                    "track=7",
                    str(audio),
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))

            lib = MusicLibrary(root, cache_dir=cache_dir)
            tracks = lib.scan()
            self.assertEqual(len(tracks), 1)
            lib.enrich_track(tracks[0])
            lib.save_cache()

            self.assertEqual(tracks[0].title, "Canción Real")
            self.assertEqual(tracks[0].artist, "Artista Real")
            self.assertEqual(tracks[0].album, "Álbum Real")
            self.assertEqual(tracks[0].track_number, 7)
            self.assertGreater(tracks[0].duration, 0.5)

            # Second library instance should load metadata directly from cache during scan
            lib2 = MusicLibrary(root, cache_dir=cache_dir)
            tracks2 = lib2.scan()
            self.assertTrue(tracks2[0].metadata_loaded)
            self.assertEqual(tracks2[0].title, "Canción Real")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires ffmpeg and ffprobe")
    def test_recursive_metadata_reorganization_modes_and_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "messy_music"
            cache_dir = Path(tmp) / "cache"
            # Intentionally scatter files across unrelated nested folders
            (root / "downloads" / "misc").mkdir(parents=True)
            (root / "unsorted").mkdir(parents=True)

            specs = [
                (
                    root / "downloads" / "misc" / "zzz_random_a.mp3",
                    {
                        "title": "Breathe",
                        "artist": "Pink Floyd",
                        "album": "Dark Side",
                        "genre": "Progressive Rock",
                        "date": "1973",
                        "track": "2",
                    },
                ),
                (
                    root / "unsorted" / "aaa_random_b.mp3",
                    {
                        "title": "Speak to Me",
                        "artist": "Pink Floyd",
                        "album": "Dark Side",
                        "genre": "Progressive Rock",
                        "date": "1973",
                        "track": "1",
                    },
                ),
                (
                    root / "unsorted" / "bbb_random_c.mp3",
                    {
                        "title": "Dogs",
                        "artist": "Pink Floyd",
                        "album": "Animals",
                        "genre": "Progressive Rock",
                        "date": "1977",
                        "track": "1",
                    },
                ),
                (
                    root / "downloads" / "ccc_random_d.mp3",
                    {
                        "title": "So What",
                        "artist": "Miles Davis",
                        "album": "Kind of Blue",
                        "genre": "Jazz",
                        "date": "1959",
                        "track": "1",
                    },
                ),
            ]

            for path, tags in specs:
                cmd = [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=0.5",
                ]
                for k, v in tags.items():
                    cmd.extend(["-metadata", f"{k}={v}"])
                cmd.append(str(path))
                proc = subprocess.run(cmd, capture_output=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))

            lib = MusicLibrary(root, cache_dir=cache_dir)
            lib.scan()
            progress_events: list[tuple[int, int]] = []
            lib.enrich_tracks_background(lib.tracks, on_progress=lambda d, t: progress_events.append((d, t)))
            self.assertTrue(progress_events)
            self.assertEqual(progress_events[-1], (4, 4))

            # 1. Artist -> Album -> Tracks (ordered by track number despite messy filenames!)
            artists, crumbs = lib.browse(LibraryMode.ARTIST_ALBUM, [], LibrarySort.NAME)
            self.assertEqual(crumbs, [])
            self.assertEqual([n.name for n in artists], ["Miles Davis", "Pink Floyd"])

            pf_albums, crumbs = lib.browse(LibraryMode.ARTIST_ALBUM, ["pink floyd"], LibrarySort.YEAR)
            self.assertEqual(crumbs, ["Pink Floyd"])
            self.assertEqual([n.name for n in pf_albums], ["[1973] Dark Side", "[1977] Animals"])

            ds_tracks, crumbs = lib.browse(LibraryMode.ARTIST_ALBUM, ["pink floyd", "dark side"], LibrarySort.NAME)
            self.assertEqual(crumbs, ["Pink Floyd", "Dark Side"])
            self.assertEqual([n.track.title for n in ds_tracks if n.track], ["Speak to Me", "Breathe"])

            # 2. Album mode sorted by Year
            albums_by_year, _ = lib.browse(LibraryMode.ALBUM, [], LibrarySort.YEAR)
            self.assertEqual([n.year for n in albums_by_year], [1959, 1973, 1977])

            # 3. Album mode sorted by Track count (Dark Side has 2 tracks)
            albums_by_count, _ = lib.browse(LibraryMode.ALBUM, [], LibrarySort.TRACKS)
            self.assertEqual(len(albums_by_count[0].tracks), 2)

            # 4. Genre mode: Genre -> Artist -> Album -> Tracks
            genres, _ = lib.browse(LibraryMode.GENRE, [], LibrarySort.NAME)
            self.assertEqual([n.name for n in genres], ["Jazz", "Progressive Rock"])
            jazz_artists, g_crumbs = lib.browse(LibraryMode.GENRE, ["jazz"], LibrarySort.NAME)
            self.assertEqual(g_crumbs, ["Jazz"])
            self.assertEqual([n.name for n in jazz_artists], ["Miles Davis"])

            # 5. Folder mode still preserves original filesystem structure
            folders, _ = lib.browse(LibraryMode.FOLDER, [], LibrarySort.NAME)
            self.assertEqual([n.name for n in folders], ["downloads/", "unsorted/"])


if __name__ == "__main__":
    unittest.main()
