"""Integration tests for KDE Plasma / MPRIS2 D-Bus service."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from climusic.models import RepeatMode
from climusic.mpris import HAS_GIO_DBUS, mpris_loop_to_repeat, repeat_to_mpris_loop


class TestMpris(unittest.TestCase):
    def test_loop_mode_conversion(self) -> None:
        self.assertEqual(repeat_to_mpris_loop(RepeatMode.OFF), "None")
        self.assertEqual(repeat_to_mpris_loop(RepeatMode.ONE), "Track")
        self.assertEqual(repeat_to_mpris_loop(RepeatMode.ALL), "Playlist")
        self.assertEqual(mpris_loop_to_repeat("None"), RepeatMode.OFF)
        self.assertEqual(mpris_loop_to_repeat("Track"), RepeatMode.ONE)
        self.assertEqual(mpris_loop_to_repeat("Playlist"), RepeatMode.ALL)

    @unittest.skipUnless(
        HAS_GIO_DBUS and shutil.which("dbus-run-session"),
        "Requires PyGObject Gio D-Bus and dbus-run-session",
    )
    def test_mpris_dbus_service_properties_art_url_and_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cover = Path(tmp) / "original_cover.png"
            cover.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            audio = Path(tmp) / "01 - Time.flac"
            audio.write_bytes(b"fake")

            src_path = str((Path(__file__).resolve().parent.parent / "src").resolve())
            env = dict(os.environ, PYTHONPATH=src_path)

            script = f"""
import time
from pathlib import Path
from gi.repository import Gio, GLib
from climusic.models import RepeatMode, Track
from climusic.mpris import MprisService, MPRIS_OBJECT_PATH, MPRIS_PLAYER_IFACE, MPRIS_ROOT_IFACE

actions = []
svc = MprisService(
    on_action=lambda k, v: actions.append((k, v)),
    get_position=lambda: 42.5,
    bus_name="org.mpris.MediaPlayer2.climusic.test",
)
assert svc.start(wait_timeout=3.0), "MprisService did not acquire bus name"

track = Track(
    path=Path({str(audio)!r}),
    title="Time",
    artist="Pink Floyd",
    album="The Dark Side of the Moon",
    genre="Progressive Rock",
    track_number=4,
    duration=413.0,
)
cover_path = Path({str(cover)!r})
svc.update_state(
    is_playing=True,
    is_paused=False,
    volume_pct=75,
    shuffle=True,
    repeat=RepeatMode.ALL,
    track=track,
    queue_index=3,
    duration=413.0,
    cover_path=cover_path,
)
time.sleep(0.1)

bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
root_props = bus.call_sync(
    svc.bus_name,
    MPRIS_OBJECT_PATH,
    "org.freedesktop.DBus.Properties",
    "GetAll",
    GLib.Variant("(s)", (MPRIS_ROOT_IFACE,)),
    GLib.VariantType("(a{{sv}})"),
    Gio.DBusCallFlags.NONE,
    3000,
    None,
).unpack()[0]
assert root_props["Identity"] == "climusic", root_props

player_props = bus.call_sync(
    svc.bus_name,
    MPRIS_OBJECT_PATH,
    "org.freedesktop.DBus.Properties",
    "GetAll",
    GLib.Variant("(s)", (MPRIS_PLAYER_IFACE,)),
    GLib.VariantType("(a{{sv}})"),
    Gio.DBusCallFlags.NONE,
    3000,
    None,
).unpack()[0]
assert player_props["PlaybackStatus"] == "Playing", player_props
assert player_props["LoopStatus"] == "Playlist", player_props
assert player_props["Shuffle"] is True, player_props
assert abs(player_props["Volume"] - 0.75) < 0.01, player_props
assert player_props["Position"] == 42_500_000, player_props

meta = player_props["Metadata"]
assert meta["xesam:title"] == "Time", meta
assert meta["xesam:artist"] == ["Pink Floyd"], meta
assert meta["mpris:artUrl"] == cover_path.resolve().as_uri(), meta
assert meta["mpris:length"] == 413_000_000, meta

# Invoke control methods as KDE Plasma media widget does
for method, sig, val in (
    ("PlayPause", None, None),
    ("Next", None, None),
    ("Previous", None, None),
    ("SetPosition", "(ox)", ("/org/mpris/MediaPlayer2/climusic/track/3", 120_000_000)),
):
    bus.call_sync(
        svc.bus_name,
        MPRIS_OBJECT_PATH,
        MPRIS_PLAYER_IFACE,
        method,
        GLib.Variant(sig, val) if sig else None,
        None,
        Gio.DBusCallFlags.NONE,
        3000,
        None,
    )

# Test writable properties (Shuffle, LoopStatus, Volume)
for prop, vtype, vval in (
    ("Shuffle", "b", False),
    ("LoopStatus", "s", "Track"),
    ("Volume", "d", 0.45),
):
    bus.call_sync(
        svc.bus_name,
        MPRIS_OBJECT_PATH,
        "org.freedesktop.DBus.Properties",
        "Set",
        GLib.Variant("(ssv)", (MPRIS_PLAYER_IFACE, prop, GLib.Variant(vtype, vval))),
        None,
        Gio.DBusCallFlags.NONE,
        3000,
        None,
    )

svc.emit_seeked(120.0)
time.sleep(0.1)
svc.close()

action_names = [a[0] for a in actions]
assert "mpris_play_pause" in action_names, actions
assert "mpris_next" in action_names, actions
assert "mpris_previous" in action_names, actions
assert ("mpris_set_position", 120.0) in actions, actions
assert ("mpris_set_shuffle", False) in actions, actions
assert ("mpris_set_loop", RepeatMode.ONE) in actions, actions
assert ("mpris_set_volume", 45) in actions, actions
print("MPRIS_OK")
"""
            proc = subprocess.run(
                ["dbus-run-session", "--", sys.executable, "-c", script],
                capture_output=True,
                text=True,
                env=env,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("MPRIS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
