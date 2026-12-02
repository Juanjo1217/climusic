"""MPRIS2 D-Bus service for KDE Plasma media controls, lock screen, and original-res artwork."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from climusic.models import RepeatMode, Track

try:
    from gi.repository import Gio, GLib

    HAS_GIO_DBUS = True
except Exception:  # pragma: no cover - optional system dependency
    Gio = None  # type: ignore[assignment]
    GLib = None  # type: ignore[assignment]
    HAS_GIO_DBUS = False

MPRIS_OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_ROOT_IFACE = "org.mpris.MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
DBUS_PROPS_IFACE = "org.freedesktop.DBus.Properties"

MPRIS_INTROSPECTION_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek">
      <arg name="Offset" type="x" direction="in"/>
    </method>
    <method name="SetPosition">
      <arg name="TrackId" type="o" direction="in"/>
      <arg name="Position" type="x" direction="in"/>
    </method>
    <method name="OpenUri">
      <arg name="Uri" type="s" direction="in"/>
    </method>
    <signal name="Seeked">
      <arg name="Position" type="x"/>
    </signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="LoopStatus" type="s" access="readwrite"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Shuffle" type="b" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""

SUPPORTED_MIME_TYPES = [
    "audio/mpeg",
    "audio/flac",
    "audio/ogg",
    "audio/opus",
    "audio/mp4",
    "audio/x-wav",
    "audio/wav",
    "audio/aac",
]


def repeat_to_mpris_loop(mode: RepeatMode) -> str:
    return {
        RepeatMode.OFF: "None",
        RepeatMode.ONE: "Track",
        RepeatMode.ALL: "Playlist",
    }[mode]


def mpris_loop_to_repeat(value: str) -> RepeatMode:
    norm = value.strip().lower()
    if norm == "track":
        return RepeatMode.ONE
    if norm == "playlist":
        return RepeatMode.ALL
    return RepeatMode.OFF


@dataclass
class MprisState:
    """Thread-safe snapshot published over MPRIS2."""

    playback_status: str = "Stopped"  # "Playing", "Paused", "Stopped"
    loop_status: str = "None"  # "None", "Track", "Playlist"
    shuffle: bool = False
    volume: float = 0.8
    track: Track | None = None
    track_id: str = "/org/mpris/MediaPlayer2/TrackList/NoTrack"
    duration: float = 0.0
    cover_path: Path | None = None


class MprisService:
    """Exposes climusic to KDE Plasma Media Player applet and system media keys via MPRIS2."""

    def __init__(
        self,
        on_action: Callable[[str, object], None],
        get_position: Callable[[], float],
        bus_name: str | None = None,
    ) -> None:
        self._on_action = on_action
        self._get_position = get_position
        self._bus_name = bus_name or f"org.mpris.MediaPlayer2.climusic.instance{os.getpid()}"
        self._lock = threading.RLock()
        self._state = MprisState()

        self._loop: object | None = None
        self._thread: threading.Thread | None = None
        self._conn: object | None = None
        self._owner_id: int = 0
        self._reg_ids: list[int] = []
        self._ready = threading.Event()
        self._closed = False

    @property
    def bus_name(self) -> str:
        return self._bus_name

    @property
    def is_active(self) -> bool:
        return self._conn is not None and not self._closed

    def start(self, wait_timeout: float = 0.0) -> bool:
        """Start the GLib main loop and register MPRIS2 on the session D-Bus."""
        if not HAS_GIO_DBUS:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True

        self._closed = False
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="climusic-mpris",
            daemon=True,
        )
        self._thread.start()
        if wait_timeout > 0:
            return self._ready.wait(timeout=wait_timeout)
        return True

    def _run_loop(self) -> None:
        try:
            node_info = Gio.DBusNodeInfo.new_for_xml(MPRIS_INTROSPECTION_XML)
            root_iface = node_info.lookup_interface(MPRIS_ROOT_IFACE)
            player_iface = node_info.lookup_interface(MPRIS_PLAYER_IFACE)
            self._loop = GLib.MainLoop()

            def _on_bus_acquired(conn: object, _name: str) -> None:
                self._conn = conn
                for iface in (root_iface, player_iface):
                    reg_id = conn.register_object(  # type: ignore[attr-defined]
                        MPRIS_OBJECT_PATH,
                        iface,
                        self._handle_method_call,
                        self._handle_get_property,
                        self._handle_set_property,
                    )
                    if reg_id:
                        self._reg_ids.append(reg_id)

            def _on_name_acquired(_conn: object, _name: str) -> None:
                self._ready.set()

            def _on_name_lost(_conn: object, _name: str) -> None:
                self._ready.set()

            self._owner_id = Gio.bus_own_name(
                Gio.BusType.SESSION,
                self._bus_name,
                Gio.BusNameOwnerFlags.NONE,
                _on_bus_acquired,
                _on_name_acquired,
                _on_name_lost,
            )
            self._loop.run()  # type: ignore[attr-defined]
        except Exception:
            self._ready.set()

    def _build_metadata_dict(self, st: MprisState) -> dict[str, object]:
        if st.track is None:
            return {}
        track = st.track
        meta: dict[str, object] = {
            "mpris:trackid": GLib.Variant("o", st.track_id),
            "xesam:title": GLib.Variant("s", track.display_title),
            "xesam:artist": GLib.Variant("as", [track.artist or "Artista desconocido"]),
            "xesam:album": GLib.Variant("s", track.album or "Álbum desconocido"),
            "xesam:albumArtist": GLib.Variant("as", [track.group_artist]),
            "xesam:url": GLib.Variant("s", track.path.resolve().as_uri()),
        }
        duration = st.duration if st.duration > 0 else track.duration
        if duration > 0:
            meta["mpris:length"] = GLib.Variant("x", int(round(duration * 1_000_000)))
        if st.cover_path is not None and st.cover_path.exists():
            # Send full original-resolution cover image URI to KDE Plasma!
            meta["mpris:artUrl"] = GLib.Variant("s", st.cover_path.resolve().as_uri())
        if track.genre:
            meta["xesam:genre"] = GLib.Variant("as", [track.genre])
        if track.track_number > 0:
            meta["xesam:trackNumber"] = GLib.Variant("i", int(track.track_number))
        if track.disc_number > 0:
            meta["xesam:discNumber"] = GLib.Variant("i", int(track.disc_number))
        return meta

    def _handle_get_property(
        self,
        _conn: object,
        _sender: str,
        _path: str,
        iface: str,
        prop: str,
    ) -> object:
        if iface == MPRIS_ROOT_IFACE:
            root_props = {
                "CanQuit": GLib.Variant("b", True),
                "CanRaise": GLib.Variant("b", False),
                "HasTrackList": GLib.Variant("b", False),
                "Identity": GLib.Variant("s", "climusic"),
                "DesktopEntry": GLib.Variant("s", "climusic"),
                "SupportedUriSchemes": GLib.Variant("as", ["file"]),
                "SupportedMimeTypes": GLib.Variant("as", SUPPORTED_MIME_TYPES),
            }
            return root_props.get(prop)

        if iface == MPRIS_PLAYER_IFACE:
            with self._lock:
                st = MprisState(
                    playback_status=self._state.playback_status,
                    loop_status=self._state.loop_status,
                    shuffle=self._state.shuffle,
                    volume=self._state.volume,
                    track=self._state.track,
                    track_id=self._state.track_id,
                    duration=self._state.duration,
                    cover_path=self._state.cover_path,
                )
            if prop == "PlaybackStatus":
                return GLib.Variant("s", st.playback_status)
            if prop == "LoopStatus":
                return GLib.Variant("s", st.loop_status)
            if prop == "Rate":
                return GLib.Variant("d", 1.0)
            if prop == "Shuffle":
                return GLib.Variant("b", st.shuffle)
            if prop == "Metadata":
                return GLib.Variant("a{sv}", self._build_metadata_dict(st))
            if prop == "Volume":
                return GLib.Variant("d", max(0.0, min(1.0, st.volume)))
            if prop == "Position":
                pos_s = max(0.0, float(self._get_position()))
                return GLib.Variant("x", int(round(pos_s * 1_000_000)))
            if prop in ("MinimumRate", "MaximumRate"):
                return GLib.Variant("d", 1.0)
            if prop in ("CanGoNext", "CanGoPrevious", "CanPlay", "CanPause", "CanSeek", "CanControl"):
                return GLib.Variant("b", True)
        return None

    def _handle_set_property(
        self,
        _conn: object,
        _sender: str,
        _path: str,
        iface: str,
        prop: str,
        value: object,
    ) -> bool:
        if iface != MPRIS_PLAYER_IFACE:
            return False
        unpacked = value.unpack()  # type: ignore[attr-defined]
        if prop == "Shuffle" and isinstance(unpacked, bool):
            self._on_action("mpris_set_shuffle", unpacked)
            return True
        if prop == "LoopStatus" and isinstance(unpacked, str):
            self._on_action("mpris_set_loop", mpris_loop_to_repeat(unpacked))
            return True
        if prop == "Volume" and isinstance(unpacked, (int, float)):
            vol_pct = max(0, min(100, int(round(float(unpacked) * 100.0))))
            self._on_action("mpris_set_volume", vol_pct)
            return True
        if prop == "Rate":
            return True
        return False

    def _handle_method_call(
        self,
        _conn: object,
        _sender: str,
        _path: str,
        iface: str,
        method: str,
        parameters: object,
        invocation: object,
    ) -> None:
        args = parameters.unpack()  # type: ignore[attr-defined]
        if iface == MPRIS_ROOT_IFACE:
            if method == "Quit":
                self._on_action("mpris_quit", None)
        elif iface == MPRIS_PLAYER_IFACE:
            if method == "Play":
                self._on_action("mpris_play", None)
            elif method == "Pause":
                self._on_action("mpris_pause", None)
            elif method == "PlayPause":
                self._on_action("mpris_play_pause", None)
            elif method == "Stop":
                self._on_action("mpris_stop", None)
            elif method == "Next":
                self._on_action("mpris_next", None)
            elif method == "Previous":
                self._on_action("mpris_previous", None)
            elif method == "Seek" and args:
                offset_us = int(args[0])
                self._on_action("mpris_seek", offset_us / 1_000_000.0)
            elif method == "SetPosition" and len(args) >= 2:
                pos_us = int(args[1])
                self._on_action("mpris_set_position", max(0.0, pos_us / 1_000_000.0))
            elif method == "OpenUri" and args:
                self._on_action("mpris_open_uri", str(args[0]))

        invocation.return_value(None)  # type: ignore[attr-defined]

    def update_state(
        self,
        *,
        is_playing: bool,
        is_paused: bool,
        volume_pct: int,
        shuffle: bool,
        repeat: RepeatMode,
        track: Track | None,
        queue_index: int,
        duration: float,
        cover_path: Path | None,
    ) -> None:
        """Update cached MPRIS state and emit PropertiesChanged only for changed properties."""
        if not HAS_GIO_DBUS or self._closed:
            return

        new_status = "Paused" if (is_playing and is_paused) else ("Playing" if is_playing else "Stopped")
        new_loop = repeat_to_mpris_loop(repeat)
        new_vol = max(0.0, min(1.0, volume_pct / 100.0))
        new_track_id = (
            f"/org/mpris/MediaPlayer2/climusic/track/{max(0, queue_index)}"
            if track is not None
            else "/org/mpris/MediaPlayer2/TrackList/NoTrack"
        )

        changed: dict[str, object] = {}
        with self._lock:
            old = self._state
            if new_status != old.playback_status:
                changed["PlaybackStatus"] = GLib.Variant("s", new_status)
            if new_loop != old.loop_status:
                changed["LoopStatus"] = GLib.Variant("s", new_loop)
            if shuffle != old.shuffle:
                changed["Shuffle"] = GLib.Variant("b", shuffle)
            if abs(new_vol - old.volume) >= 0.005:
                changed["Volume"] = GLib.Variant("d", new_vol)

            meta_changed = (
                (track is None) != (old.track is None)
                or (track is not None and old.track is not None and (
                    track.path != old.track.path
                    or track.title != old.track.title
                    or track.artist != old.track.artist
                    or track.album != old.track.album
                ))
                or new_track_id != old.track_id
                or cover_path != old.cover_path
                or abs(duration - old.duration) >= 0.5
            )

            self._state = MprisState(
                playback_status=new_status,
                loop_status=new_loop,
                shuffle=shuffle,
                volume=new_vol,
                track=track,
                track_id=new_track_id,
                duration=duration,
                cover_path=cover_path,
            )
            if meta_changed:
                changed["Metadata"] = GLib.Variant("a{sv}", self._build_metadata_dict(self._state))

        if changed:
            self._emit_properties_changed(changed)

    def _emit_properties_changed(self, changed: dict[str, object]) -> None:
        if self._conn is None or self._closed:
            return

        def _emit() -> bool:
            if self._conn is None or self._closed:
                return False
            try:
                self._conn.emit_signal(  # type: ignore[attr-defined]
                    None,
                    MPRIS_OBJECT_PATH,
                    DBUS_PROPS_IFACE,
                    "PropertiesChanged",
                    GLib.Variant("(sa{sv}as)", (MPRIS_PLAYER_IFACE, changed, [])),
                )
            except Exception:
                pass
            return False

        GLib.idle_add(_emit)

    def emit_seeked(self, position_seconds: float) -> None:
        """Emit MPRIS2 Seeked signal so KDE Plasma's progress bar updates immediately."""
        if not HAS_GIO_DBUS or self._conn is None or self._closed:
            return
        pos_us = int(round(max(0.0, position_seconds) * 1_000_000))

        def _emit() -> bool:
            if self._conn is None or self._closed:
                return False
            try:
                self._conn.emit_signal(  # type: ignore[attr-defined]
                    None,
                    MPRIS_OBJECT_PATH,
                    MPRIS_PLAYER_IFACE,
                    "Seeked",
                    GLib.Variant("(x)", (pos_us,)),
                )
            except Exception:
                pass
            return False

        GLib.idle_add(_emit)

    def close(self) -> None:
        """Unregister D-Bus object, release bus name, and stop GLib main loop."""
        if self._closed:
            return
        self._closed = True
        if not HAS_GIO_DBUS:
            return

        def _shutdown() -> bool:
            if self._conn is not None:
                for reg_id in self._reg_ids:
                    try:
                        self._conn.unregister_object(reg_id)  # type: ignore[attr-defined]
                    except Exception:
                        pass
                self._reg_ids.clear()
                self._conn = None
            if self._owner_id:
                try:
                    Gio.bus_unown_name(self._owner_id)
                except Exception:
                    pass
                self._owner_id = 0
            if self._loop is not None:
                try:
                    self._loop.quit()  # type: ignore[attr-defined]
                except Exception:
                    pass
            return False

        try:
            GLib.idle_add(_shutdown)
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
