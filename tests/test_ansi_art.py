"""Unit tests for ANSI SGR art parser."""

from __future__ import annotations

import unittest

from climusic.ui.ansi_art import parse_ansi_art


class TestAnsiArt(unittest.TestCase):
    def test_parse_256_color_and_reset(self) -> None:
        sample = "\x1b[38;5;196;48;5;232m▀\x1b[0mA"
        grid = parse_ansi_art(sample)
        self.assertEqual(len(grid), 1)
        self.assertEqual(grid[0][0], ("▀", 196, 232))
        self.assertEqual(grid[0][1], ("A", -1, -1))

    def test_parse_reverse_video_and_truecolor(self) -> None:
        sample = "\x1b[38;2;255;0;0;48;5;16;7m▄\x1b[27m█"
        grid = parse_ansi_art(sample)
        # Red (255,0,0) maps to xterm-256 index 196; reverse swaps fg/bg
        self.assertEqual(grid[0][0], ("▄", 16, 196))
        self.assertEqual(grid[0][1], ("█", 196, 16))

    def test_strips_non_sgr_csi_sequences(self) -> None:
        sample = "\x1b[?25l\x1b[32mX\x1b[0m\x1b[?25h"
        grid = parse_ansi_art(sample)
        self.assertEqual(grid[0], [("X", 2, -1)])


if __name__ == "__main__":
    unittest.main()
