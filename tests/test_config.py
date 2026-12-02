"""Unit tests for configuration persistence and default music folder detection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from climusic.config import AppConfig, detect_default_music_dir


class TestConfig(unittest.TestCase):
    def test_detect_default_music_dir_prefers_spanish_then_english(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "Music").mkdir()
            self.assertEqual(detect_default_music_dir(home=home), (home / "Music").resolve())

            (home / "Música").mkdir()
            self.assertEqual(detect_default_music_dir(home=home), (home / "Música").resolve())

    def test_save_and_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            music_dir = Path(tmp) / "Mis Canciones"
            cache_dir = Path(tmp) / "cache"

            original = AppConfig(
                music_dir=music_dir,
                volume=65,
                show_cover=False,
                dynamic_theme=True,
                library_mode="genre",
                library_sort="year",
                cache_dir=cache_dir,
            )
            original.save(cfg_file)

            loaded = AppConfig.load(cfg_file)
            self.assertEqual(loaded.music_dir, music_dir)
            self.assertEqual(loaded.volume, 65)
            self.assertFalse(loaded.show_cover)
            self.assertTrue(loaded.dynamic_theme)
            self.assertEqual(loaded.library_mode, "genre")
            self.assertEqual(loaded.library_sort, "year")
            self.assertEqual(loaded.cache_dir, cache_dir)

    def test_volume_clamping_on_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            cfg_file.write_text('volume = 250\nmusic_dir = "/tmp"\n', encoding="utf-8")
            loaded = AppConfig.load(cfg_file)
            self.assertEqual(loaded.volume, 100)


if __name__ == "__main__":
    unittest.main()
