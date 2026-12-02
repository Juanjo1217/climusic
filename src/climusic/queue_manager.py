"""Playback queue manager with non-destructive shuffle and repeat modes."""

from __future__ import annotations

import random
from typing import Sequence

from climusic.models import RepeatMode, Track

PREV_RESTART_THRESHOLD_SECONDS = 3.0


class QueueManager:
    """Manages active playback queue, shuffle order, and repeat state."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng or random.Random()
        self._tracks: list[Track] = []
        self._original_tracks: list[Track] = []
        self._current_index: int = -1
        self.shuffle: bool = False
        self.repeat: RepeatMode = RepeatMode.OFF

    @property
    def tracks(self) -> list[Track]:
        return list(self._tracks)

    @property
    def current_index(self) -> int:
        return self._current_index

    @property
    def current_track(self) -> Track | None:
        if 0 <= self._current_index < len(self._tracks):
            return self._tracks[self._current_index]
        return None

    @property
    def up_next(self) -> Track | None:
        if not self._tracks or self._current_index < 0:
            return None
        if self.repeat == RepeatMode.ONE:
            return self.current_track
        nxt = self._current_index + 1
        if nxt < len(self._tracks):
            return self._tracks[nxt]
        if self.repeat == RepeatMode.ALL:
            return self._tracks[0]
        return None

    def __len__(self) -> int:
        return len(self._tracks)

    def clear(self) -> None:
        self._tracks.clear()
        self._original_tracks.clear()
        self._current_index = -1

    def replace(self, tracks: Sequence[Track], start_index: int = 0) -> Track | None:
        """Replace queue contents and select start_index (respecting shuffle)."""
        self._original_tracks = list(tracks)
        if not self._original_tracks:
            self._tracks = []
            self._current_index = -1
            return None

        clamped = max(0, min(start_index, len(self._original_tracks) - 1))
        if self.shuffle:
            chosen = self._original_tracks[clamped]
            rest = [t for idx, t in enumerate(self._original_tracks) if idx != clamped]
            self._rng.shuffle(rest)
            self._tracks = [chosen, *rest]
            self._current_index = 0
        else:
            self._tracks = list(self._original_tracks)
            self._current_index = clamped
        return self.current_track

    def enqueue(self, tracks: Sequence[Track]) -> int:
        """Append tracks to the end of the queue. Returns number added."""
        items = list(tracks)
        if not items:
            return 0
        self._tracks.extend(items)
        self._original_tracks.extend(items)
        if self._current_index < 0:
            self._current_index = 0
        return len(items)

    def enqueue_next(self, tracks: Sequence[Track]) -> int:
        """Insert tracks immediately after the current track."""
        items = list(tracks)
        if not items:
            return 0
        if self._current_index < 0:
            return self.enqueue(items)
        insert_at = self._current_index + 1
        self._tracks[insert_at:insert_at] = items
        self._original_tracks.extend(items)
        return len(items)

    def select(self, index: int) -> Track | None:
        """Jump to a specific index in the queue."""
        if 0 <= index < len(self._tracks):
            self._current_index = index
            return self._tracks[index]
        return None

    def remove(self, index: int) -> bool:
        """Remove a track by queue index, keeping current_index consistent."""
        if not (0 <= index < len(self._tracks)):
            return False
        removed = self._tracks.pop(index)
        for orig_idx, item in enumerate(self._original_tracks):
            if item.path == removed.path:
                self._original_tracks.pop(orig_idx)
                break

        if not self._tracks:
            self._current_index = -1
        elif index < self._current_index:
            self._current_index -= 1
        elif index == self._current_index:
            self._current_index = min(self._current_index, len(self._tracks) - 1)
        return True

    def move_up(self, index: int) -> int:
        """Move item at index one position up. Returns new index."""
        if index <= 0 or index >= len(self._tracks):
            return index
        self._tracks[index - 1], self._tracks[index] = self._tracks[index], self._tracks[index - 1]
        if self._current_index == index:
            self._current_index = index - 1
        elif self._current_index == index - 1:
            self._current_index = index
        if not self.shuffle:
            self._original_tracks = list(self._tracks)
        return index - 1

    def move_down(self, index: int) -> int:
        """Move item at index one position down. Returns new index."""
        if index < 0 or index >= len(self._tracks) - 1:
            return index
        self._tracks[index + 1], self._tracks[index] = self._tracks[index], self._tracks[index + 1]
        if self._current_index == index:
            self._current_index = index + 1
        elif self._current_index == index + 1:
            self._current_index = index
        if not self.shuffle:
            self._original_tracks = list(self._tracks)
        return index + 1

    def toggle_shuffle(self) -> bool:
        """Toggle shuffle without losing the currently playing track."""
        self.shuffle = not self.shuffle
        if not self._tracks:
            return self.shuffle

        current = self.current_track
        if self.shuffle:
            if current is not None:
                others = [t for idx, t in enumerate(self._tracks) if idx != self._current_index]
                self._rng.shuffle(others)
                self._tracks = [current, *others]
                self._current_index = 0
            else:
                self._rng.shuffle(self._tracks)
        else:
            self._tracks = list(self._original_tracks)
            if current is not None:
                for idx, item in enumerate(self._tracks):
                    if item.path == current.path:
                        self._current_index = idx
                        break
                else:
                    self._current_index = 0 if self._tracks else -1
        return self.shuffle

    def cycle_repeat(self) -> RepeatMode:
        """Cycle repeat mode: OFF -> ALL -> ONE -> OFF."""
        self.repeat = self.repeat.next_mode()
        return self.repeat

    def next_track(self, manual: bool = False) -> Track | None:
        """Advance to the next track according to repeat and shuffle modes."""
        if not self._tracks:
            return None

        if self._current_index < 0:
            self._current_index = 0
            return self._tracks[0]

        if self.repeat == RepeatMode.ONE and not manual:
            return self._tracks[self._current_index]

        if self._current_index + 1 < len(self._tracks):
            self._current_index += 1
            return self._tracks[self._current_index]

        if self.repeat == RepeatMode.ALL:
            if self.shuffle and len(self._tracks) > 1:
                self._rng.shuffle(self._tracks)
            self._current_index = 0
            return self._tracks[0]

        return None

    def prev_track(self, current_position: float = 0.0) -> tuple[str, Track | None]:
        """Return ('restart', track) if past threshold, else ('play', prev_track)."""
        if not self._tracks:
            return ("none", None)

        if self._current_index < 0:
            self._current_index = 0
            return ("play", self._tracks[0])

        if current_position > PREV_RESTART_THRESHOLD_SECONDS:
            return ("restart", self._tracks[self._current_index])

        if self._current_index > 0:
            self._current_index -= 1
            return ("play", self._tracks[self._current_index])

        if self.repeat == RepeatMode.ALL:
            self._current_index = len(self._tracks) - 1
            return ("play", self._tracks[self._current_index])

        return ("restart", self._tracks[0])
