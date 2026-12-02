"""Integration test for MpvPlayer over real mpv JSON IPC using null audio output."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from climusic.player import MpvPlayer


def _is_process_running(pid: int) -> bool:
    """Return True if pid exists and is NOT a zombie."""
    status_file = Path(f"/proc/{pid}/status")
    if status_file.exists():
        try:
            for line in status_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("State:"):
                    return "Z (zombie)" not in line
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@unittest.skipUnless(shutil.which("mpv") and shutil.which("ffmpeg"), "Requires mpv and ffmpeg")
class TestPlayerIPC(unittest.TestCase):
    def test_playback_controls_and_eof_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "tone.wav"
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1.2",
                    str(wav_path),
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))

            eof_event = threading.Event()
            player = MpvPlayer(
                initial_volume=70,
                audio_output="null",
                on_eof=eof_event.set,
            )
            try:
                player.start()
                self.assertTrue(player.is_running)

                player.play(wav_path)
                # Wait briefly for mpv to report duration
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    snap = player.snapshot()
                    if snap.duration > 0.5:
                        break
                    time.sleep(0.05)

                snap = player.snapshot()
                self.assertGreater(snap.duration, 0.5)

                self.assertTrue(player.toggle_pause())
                time.sleep(0.1)
                self.assertTrue(player.snapshot().is_paused)

                self.assertEqual(player.set_volume(55), 55)
                time.sleep(0.1)
                self.assertEqual(player.snapshot().volume, 55)

                self.assertFalse(player.toggle_pause())
                # Seek near end so EOF fires quickly
                player.seek_absolute(0.9)
                self.assertTrue(eof_event.wait(timeout=4.0), "Expected natural EOF callback from mpv")
                self.assertGreaterEqual(player.eof_count, 1)
            finally:
                sock_path = player._socket_path
                player.close()
                self.assertFalse(player.is_running)
                self.assertFalse(sock_path.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "PR_SET_PDEATHSIG is Linux-specific")
    def test_mpv_dies_automatically_when_parent_is_killed(self) -> None:
        src_path = str((Path(__file__).resolve().parent.parent / "src").resolve())
        env = dict(os.environ, PYTHONPATH=src_path)
        helper = (
            "import time\n"
            "from climusic.player import MpvPlayer\n"
            "p = MpvPlayer(audio_output='null')\n"
            "p.start()\n"
            "print(p.pid, flush=True)\n"
            "time.sleep(30)\n"
        )
        parent = subprocess.Popen(
            [sys.executable, "-c", helper],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        mpv_pid = None
        try:
            assert parent.stdout is not None
            line = parent.stdout.readline().strip()
            self.assertTrue(line.isdigit(), f"Expected mpv PID, got: {line!r}")
            mpv_pid = int(line)

            # Abruptly kill parent process (stronger than terminal close / SIGHUP)
            parent.kill()
            parent.wait(timeout=3.0)

            # Kernel PR_SET_PDEATHSIG must terminate mpv promptly
            deadline = time.monotonic() + 3.0
            alive = True
            while time.monotonic() < deadline:
                if not _is_process_running(mpv_pid):
                    alive = False
                    break
                time.sleep(0.05)
            self.assertFalse(alive, f"mpv process {mpv_pid} survived parent death!")
        finally:
            if parent.stdout is not None:
                parent.stdout.close()
            if parent.stderr is not None:
                parent.stderr.close()
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=2.0)
            if mpv_pid is not None and _is_process_running(mpv_pid):
                try:
                    os.kill(mpv_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    unittest.main()
