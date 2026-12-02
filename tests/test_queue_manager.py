"""Unit tests for QueueManager."""

from __future__ import annotations

import random
import unittest
from pathlib import Path

from climusic.models import RepeatMode, Track
from climusic.queue_manager import QueueManager


def _make_tracks(count: int) -> list[Track]:
    return [Track(path=Path(f"/music/track_{i}.mp3"), title=f"Track {i}") for i in range(1, count + 1)]


class TestQueueManager(unittest.TestCase):
    def test_replace_and_advance_repeat_off(self) -> None:
        qm = QueueManager()
        tracks = _make_tracks(3)
        first = qm.replace(tracks, start_index=0)
        self.assertEqual(first, tracks[0])
        self.assertEqual(qm.up_next, tracks[1])

        self.assertEqual(qm.next_track(), tracks[1])
        self.assertEqual(qm.next_track(), tracks[2])
        self.assertIsNone(qm.next_track())

    def test_repeat_all_and_repeat_one(self) -> None:
        qm = QueueManager()
        tracks = _make_tracks(2)
        qm.replace(tracks, start_index=0)

        self.assertEqual(qm.cycle_repeat(), RepeatMode.ALL)
        self.assertEqual(qm.next_track(), tracks[1])
        self.assertEqual(qm.next_track(), tracks[0])

        self.assertEqual(qm.cycle_repeat(), RepeatMode.ONE)
        # Automatic EOF replays same track
        self.assertEqual(qm.next_track(manual=False), tracks[0])
        # Manual skip moves forward
        self.assertEqual(qm.next_track(manual=True), tracks[1])

    def test_prev_track_restart_threshold(self) -> None:
        qm = QueueManager()
        tracks = _make_tracks(3)
        qm.replace(tracks, start_index=1)

        action, track = qm.prev_track(current_position=5.2)
        self.assertEqual(action, "restart")
        self.assertEqual(track, tracks[1])

        action, track = qm.prev_track(current_position=1.0)
        self.assertEqual(action, "play")
        self.assertEqual(track, tracks[0])

    def test_non_destructive_shuffle_preserves_current_track(self) -> None:
        qm = QueueManager(rng=random.Random(42))
        tracks = _make_tracks(6)
        qm.replace(tracks, start_index=2)
        current = qm.current_track
        self.assertEqual(current, tracks[2])

        self.assertTrue(qm.toggle_shuffle())
        self.assertEqual(qm.current_track, tracks[2])
        self.assertEqual(qm.current_index, 0)
        self.assertEqual({t.path for t in qm.tracks}, {t.path for t in tracks})

        # Unshuffle restores original order and keeps current track pointed accurately
        self.assertFalse(qm.toggle_shuffle())
        self.assertEqual(qm.tracks, tracks)
        self.assertEqual(qm.current_index, 2)
        self.assertEqual(qm.current_track, tracks[2])

    def test_move_and_remove_keep_current_index_valid(self) -> None:
        qm = QueueManager()
        tracks = _make_tracks(4)
        qm.replace(tracks, start_index=1)

        new_idx = qm.move_down(1)
        self.assertEqual(new_idx, 2)
        self.assertEqual(qm.current_index, 2)
        self.assertEqual(qm.current_track, tracks[1])

        new_idx = qm.move_up(2)
        self.assertEqual(new_idx, 1)
        self.assertEqual(qm.current_index, 1)

        self.assertTrue(qm.remove(0))
        self.assertEqual(qm.current_index, 0)
        self.assertEqual(qm.current_track, tracks[1])


if __name__ == "__main__":
    unittest.main()
