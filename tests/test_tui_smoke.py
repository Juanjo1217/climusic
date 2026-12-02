"""End-to-end PTY smoke test for the curses TUI."""

from __future__ import annotations

import fcntl
import os
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path


@unittest.skipUnless(
    shutil.which("mpv") and shutil.which("ffmpeg") and shutil.which("chafa"),
    "Requires mpv, ffmpeg, and chafa",
)
class TestTuiSmoke(unittest.TestCase):
    def test_tui_renders_all_views_and_exits_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            cache_dir = Path(tmp) / "cache"
            album = root / "Demo Artist" / "Neon Album"
            album.mkdir(parents=True)
            cover = album / "cover.png"
            song = album / "01 - Glow.mp3"
            lrc = album / "01 - Glow.lrc"
            lrc.write_text("[00:00.00] Verso sincronizado\n[00:05.00] Siguiente verso\n", encoding="utf-8")

            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0x22ccff:s=64x64",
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
                    "sine=frequency=440:duration=3",
                    "-metadata",
                    "title=Glow",
                    "-metadata",
                    "artist=Demo Artist",
                    "-metadata",
                    "album=Neon Album",
                    str(song),
                ],
                check=True,
            )

            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            env = dict(os.environ, TERM="xterm-256color")
            src_path = str((Path(__file__).resolve().parent.parent / "src").resolve())
            env["PYTHONPATH"] = src_path

            runner_code = (
                "import sys\n"
                "from pathlib import Path\n"
                "from climusic.config import AppConfig\n"
                "from climusic.library import MusicLibrary\n"
                "from climusic.ui.app import MusicApp\n"
                f"cfg = AppConfig(music_dir=Path({str(root)!r}), cache_dir=Path({str(cache_dir)!r}))\n"
                "lib = MusicLibrary(cfg.music_dir, cache_dir=cfg.cache_dir)\n"
                "tracks = lib.scan()\n"
                "app = MusicApp(cfg, lib, initial_tracks=tracks, audio_output='null')\n"
                "sys.exit(app.run())\n"
            )

            proc = subprocess.Popen(
                [sys.executable, "-c", runner_code],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
            )
            os.close(slave)

            output = bytearray()

            def _drain(duration: float = 0.2) -> None:
                deadline = time.monotonic() + duration
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], 0.04)
                    if ready:
                        try:
                            chunk = os.read(master, 4096)
                            if not chunk:
                                break
                            output.extend(chunk)
                        except OSError:
                            break

            try:
                _drain(0.6)
                for key in (b" ", b"2", b"3", b"o", b"O", b"/", b"g", b"l", b"\x1b", b"?", b"?", b"1", b"q"):
                    os.write(master, key)
                    _drain(0.15)
                rc = proc.wait(timeout=5.0)
            finally:
                os.close(master)
                if proc.poll() is None:
                    proc.kill()

            decoded = output.decode("utf-8", errors="replace")
            self.assertEqual(rc, 0, decoded[-600:])
            self.assertNotIn("Traceback", decoded)
            self.assertIn("Reproduciendo", decoded)
            self.assertIn("Biblioteca", decoded)
            self.assertIn("Glow", decoded)
            self.assertIn("Verso sincronizado", decoded)

    def test_tui_closes_mpv_cleanly_on_terminal_sighup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            cache_dir = Path(tmp) / "cache"
            root.mkdir(parents=True)
            pid_file = Path(tmp) / "mpv.pid"

            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 90, 0, 0))
            env = dict(os.environ, TERM="xterm-256color")
            src_path = str((Path(__file__).resolve().parent.parent / "src").resolve())
            env["PYTHONPATH"] = src_path

            runner_code = (
                "import sys\n"
                "from pathlib import Path\n"
                "from climusic.config import AppConfig\n"
                "from climusic.library import MusicLibrary\n"
                "from climusic.ui.app import MusicApp\n"
                f"cfg = AppConfig(music_dir=Path({str(root)!r}), cache_dir=Path({str(cache_dir)!r}))\n"
                "lib = MusicLibrary(cfg.music_dir, cache_dir=cfg.cache_dir)\n"
                "lib.scan()\n"
                "app = MusicApp(cfg, lib, audio_output='null')\n"
                "orig_start = app.player.start\n"
                "def _wrapped_start():\n"
                "    orig_start()\n"
                f"    Path({str(pid_file)!r}).write_text(str(app.player.pid))\n"
                "app.player.start = _wrapped_start\n"
                "sys.exit(app.run())\n"
            )

            proc = subprocess.Popen(
                [sys.executable, "-c", runner_code],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
                start_new_session=True,
            )
            os.close(slave)

            mpv_pid = None
            try:
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and not pid_file.exists():
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists(), "Expected mpv pid file to be written")
                mpv_pid = int(pid_file.read_text().strip())

                # Simulate closing the terminal window (closing PTY master triggers POLLHUP/SIGHUP)
                os.close(master)
                master = -1
                proc.wait(timeout=4.0)

                deadline = time.monotonic() + 3.0
                alive = True
                while time.monotonic() < deadline:
                    status_file = Path(f"/proc/{mpv_pid}/status")
                    if not status_file.exists():
                        alive = False
                        break
                    try:
                        if "Z (zombie)" in status_file.read_text(encoding="utf-8", errors="replace"):
                            alive = False
                            break
                    except OSError:
                        alive = False
                        break
                    time.sleep(0.05)
                self.assertFalse(alive, f"mpv process {mpv_pid} survived terminal close (SIGHUP/POLLHUP)!")
            finally:
                if master >= 0:
                    os.close(master)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
