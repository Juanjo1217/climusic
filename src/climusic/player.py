"""Headless mpv playback engine controlled over Unix socket JSON IPC."""

from __future__ import annotations

import atexit
import ctypes
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from climusic.models import PlaybackSnapshot

_PR_SET_PDEATHSIG = 1


def _make_pdeathsig_preexec(parent_pid: int) -> Callable[[], None] | None:
    """Return a preexec_fn on Linux so child mpv receives SIGTERM if parent dies."""
    if not sys.platform.startswith("linux"):
        return None

    try:
        libc = ctypes.CDLL("libc.so.6")
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
    except OSError:
        return None

    def _set_pdeathsig() -> None:
        prctl(_PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
        # Close fork race: if parent already died before prctl ran, exit immediately
        if os.getppid() != parent_pid:
            os._exit(1)

    return _set_pdeathsig


class PlayerError(RuntimeError):
    """Raised when mpv cannot be started or controlled."""


class MpvPlayer:
    """Manages a persistent mpv process via newline-delimited JSON IPC."""

    def __init__(
        self,
        initial_volume: int = 80,
        audio_output: str | None = None,
        on_eof: Callable[[], None] | None = None,
    ) -> None:
        self._initial_volume = max(0, min(100, int(initial_volume)))
        self._audio_output = audio_output
        self._on_eof = on_eof

        self._socket_path = Path(tempfile.gettempdir()) / f"climusic-{os.getpid()}-{id(self)}.sock"
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._closing = False
        self._started = False
        self._eof_count = 0

        self._state = PlaybackSnapshot(volume=self._initial_volume)
        atexit.register(self.close)

    @property
    def is_running(self) -> bool:
        return self._started and self._proc is not None and self._proc.poll() is None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def eof_count(self) -> int:
        with self._state_lock:
            return self._eof_count

    def snapshot(self) -> PlaybackSnapshot:
        with self._state_lock:
            return PlaybackSnapshot(
                is_playing=self._state.is_playing,
                is_paused=self._state.is_paused,
                position=self._state.position,
                duration=self._state.duration,
                volume=self._state.volume,
                current_path=self._state.current_path,
            )

    def start(self) -> None:
        """Start the persistent mpv process and connect the IPC socket."""
        if self.is_running:
            return
        if shutil.which("mpv") is None:
            raise PlayerError("No se encontró 'mpv' en el PATH. Instálalo para reproducir audio.")

        self._closing = False
        self._cleanup_socket_file()

        cmd = [
            "mpv",
            "--no-video",
            "--idle=yes",
            "--no-terminal",
            "--audio-display=no",
            "--force-window=no",
            "--keep-open=no",
            f"--volume={self._initial_volume}",
            f"--input-ipc-server={self._socket_path}",
        ]
        if self._audio_output:
            cmd.append(f"--ao={self._audio_output}")

        try:
            preexec = _make_pdeathsig_preexec(os.getpid())
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=preexec,
            )
        except OSError as exc:
            raise PlayerError(f"No se pudo iniciar mpv: {exc}") from exc

        # Wait for Unix socket creation and connect
        deadline = time.monotonic() + 4.0
        sock: socket.socket | None = None
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise PlayerError(f"mpv terminó inesperadamente con código {self._proc.returncode}.")
            if self._socket_path.exists():
                candidate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    candidate.connect(str(self._socket_path))
                    candidate.settimeout(0.5)
                    sock = candidate
                    break
                except OSError:
                    candidate.close()
            time.sleep(0.02)

        if sock is None:
            self.close()
            raise PlayerError("Tiempo de espera agotado al conectar con el socket IPC de mpv.")

        self._sock = sock
        self._started = True

        # Observe key playback properties
        self._send_command(["observe_property", 1, "time-pos"])
        self._send_command(["observe_property", 2, "duration"])
        self._send_command(["observe_property", 3, "pause"])
        self._send_command(["observe_property", 4, "volume"])
        self._send_command(["observe_property", 5, "idle-active"])

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="climusic-mpv-ipc",
            daemon=True,
        )
        self._reader_thread.start()

    def _send_command(self, command: list[object]) -> bool:
        if not self._sock or self._closing:
            return False
        payload = (json.dumps({"command": command}) + "\n").encode("utf-8")
        with self._send_lock:
            try:
                self._sock.sendall(payload)
                return True
            except OSError:
                return False

    def _reader_loop(self) -> None:
        buffer = b""
        while not self._closing and self._sock is not None:
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self._handle_event(msg)

    def _handle_event(self, msg: dict[str, object]) -> None:
        event = msg.get("event")
        if event == "property-change":
            name = msg.get("name")
            data = msg.get("data")
            with self._state_lock:
                if name == "time-pos" and isinstance(data, (int, float)):
                    self._state.position = max(0.0, float(data))
                elif name == "duration" and isinstance(data, (int, float)):
                    self._state.duration = max(0.0, float(data))
                elif name == "pause" and isinstance(data, bool):
                    self._state.is_paused = data
                elif name == "volume" and isinstance(data, (int, float)):
                    self._state.volume = max(0, min(100, int(round(float(data)))))
                elif name == "idle-active" and isinstance(data, bool):
                    if data:
                        self._state.is_playing = False
        elif event == "file-loaded":
            with self._state_lock:
                self._state.is_playing = True
        elif event == "end-file":
            reason = msg.get("reason")
            if reason == "eof":
                with self._state_lock:
                    self._state.is_playing = False
                    self._eof_count += 1
                if self._on_eof is not None and not self._closing:
                    try:
                        self._on_eof()
                    except Exception:
                        pass

    def play(self, path: Path) -> None:
        """Load and play an audio file immediately."""
        if not self.is_running:
            self.start()
        resolved = path.expanduser().resolve()
        with self._state_lock:
            self._state.current_path = resolved
            self._state.position = 0.0
            self._state.duration = 0.0
            self._state.is_playing = True
            self._state.is_paused = False
        self._send_command(["loadfile", str(resolved), "replace"])
        self._send_command(["set_property", "pause", False])

    def pause(self) -> None:
        self._send_command(["set_property", "pause", True])
        with self._state_lock:
            self._state.is_paused = True

    def resume(self) -> None:
        self._send_command(["set_property", "pause", False])
        with self._state_lock:
            self._state.is_paused = False

    def toggle_pause(self) -> bool:
        """Toggle pause state. Returns new paused state."""
        with self._state_lock:
            new_paused = not self._state.is_paused
            self._state.is_paused = new_paused
        self._send_command(["set_property", "pause", new_paused])
        return new_paused

    def seek(self, delta_seconds: float) -> None:
        """Seek relative to current playback position."""
        self._send_command(["seek", float(delta_seconds), "relative"])

    def seek_absolute(self, position_seconds: float) -> None:
        """Seek to an absolute timestamp in seconds."""
        clamped = max(0.0, float(position_seconds))
        self._send_command(["seek", clamped, "absolute"])
        with self._state_lock:
            self._state.position = clamped

    def set_volume(self, volume: int) -> int:
        clamped = max(0, min(100, int(volume)))
        self._send_command(["set_property", "volume", clamped])
        with self._state_lock:
            self._state.volume = clamped
        return clamped

    def adjust_volume(self, delta: int) -> int:
        with self._state_lock:
            target = max(0, min(100, self._state.volume + int(delta)))
        return self.set_volume(target)

    def stop(self) -> None:
        self._send_command(["stop"])
        with self._state_lock:
            self._state.is_playing = False
            self._state.is_paused = False
            self._state.position = 0.0

    def _cleanup_socket_file(self) -> None:
        try:
            if self._socket_path.exists():
                self._socket_path.unlink()
        except OSError:
            pass

    def close(self) -> None:
        """Gracefully terminate mpv and remove temporary IPC socket."""
        if self._closing:
            return
        self._closing = True
        if self._sock is not None:
            try:
                payload = (json.dumps({"command": ["quit"]}) + "\n").encode("utf-8")
                self._sock.sendall(payload)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

        if self._proc is not None:
            try:
                self._proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self._proc = None

        self._started = False
        self._cleanup_socket_file()
