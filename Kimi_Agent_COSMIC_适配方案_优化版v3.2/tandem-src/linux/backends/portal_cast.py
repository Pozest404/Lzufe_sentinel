"""
portal_cast.py - capture a COSMIC monitor through xdg-desktop-portal-cosmic.

COSMIC (cosmic-comp) deliberately does not implement wlr-screencopy, which is
the only capture protocol wf-recorder knows, and it cannot create a headless
output. So on a stock COSMIC session the wlroots-style "mode A" cannot work at
all. What COSMIC *does* implement is the xdg-desktop-portal ScreenCast backend:
it opens its own monitor picker and hands back a PipeWire node that GStreamer
can encode. That is this module.

The call pattern is the same synchronous impl-portal pattern xdph.py uses for
xdg-desktop-portal-hyprland (no GLib main loop, no Request/Response signals):
calling the implementation interface directly makes Start() block until the
user has picked a monitor, so its timeout is generous.

    CreateSession(o handle, o session, s app_id, a{sv} opts) -> (u, a{sv})
    SelectSources(o handle, o session, s app_id, a{sv} opts) -> (u, a{sv})
    Start(o handle, o session, s app_id, s parent, a{sv} opts)    -> (u, a{sv})

The node id is streams[0][0] of Start's results; the matching property dict
has "position" and "size" of the captured monitor.

Importing this module has no side effects: PyGObject is optional and the
D-Bus connection is only opened when a session is created.
"""

import itertools
import os
import sys
import time

try:                                  # reported by unavailable_reason()
    from gi.repository import GLib, Gio
except Exception:                     # pragma: no cover - depends on the host
    GLib = Gio = None

COSMIC_BUS = "org.freedesktop.impl.portal.desktop.cosmic"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.impl.portal.ScreenCast"
SESSION_IFACE = "org.freedesktop.impl.portal.Session"

SOURCE_MONITOR = 1                    # ScreenCast source type (monitor)
CURSOR_EMBEDDED = 2                   # draw the pointer into the frames

# The monitor picker is a graphical dialog the user has to answer, so Start
# may take much longer than an ordinary D-Bus call.
START_TIMEOUT_MS = 120000
CALL_TIMEOUT_MS = 30000

_serial = itertools.count(1)


def log(*a):
    try:
        print("[tandemd]", *a, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _bus():
    return Gio.bus_get_sync(Gio.BusType.SESSION, None)


def _owner(bus):
    return bus.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus",
        "org.freedesktop.DBus", "NameHasOwner",
        GLib.Variant("(s)", (COSMIC_BUS,)), GLib.VariantType("(b)"),
        Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]


def _activatable(bus):
    names = bus.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus",
        "org.freedesktop.DBus", "ListActivatableNames",
        None, GLib.VariantType("(as)"),
        Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
    return COSMIC_BUS in names


def unavailable_reason():
    """Why the COSMIC portal can't be used here, or None if it can.

    A portal that is installed but not currently running is still usable:
    D-Bus activation starts it on the first call, so it counts as available
    when it is activatable.
    """
    if Gio is None:
        return "python3-gi (PyGObject) is not installed"
    try:
        bus = _bus()
        if _owner(bus) or _activatable(bus):
            return None
        return ("xdg-desktop-portal-cosmic is not installed; on Pop!_OS 24.04 "
                "install it with: sudo apt install xdg-desktop-portal-cosmic")
    except Exception as e:
        return f"no D-Bus session bus ({e})"


class ScreenCastSession:
    """A COSMIC portal screencast of one monitor; `node` is its PipeWire id.

    Creating it prompts the user (COSMIC's own picker) to choose a monitor.
    Start() blocks for as long as that dialog is open, hence the long timeout.
    Call close() to stop capturing; the session also ends when this process's
    D-Bus connection goes away.
    """

    def __init__(self):
        self.bus = _bus()
        tag = f"tandem{os.getpid()}_{int(time.time())}_{next(_serial)}"
        self.path = f"{PORTAL_PATH}/session/tandem/{tag}"
        self.description = ""
        self.streams = []
        self._call("CreateSession", "(oosa{sv})", (self.path, "", {}),
                   CALL_TIMEOUT_MS)
        self._call("SelectSources", "(oosa{sv})", (self.path, "", {
            "types": GLib.Variant("u", SOURCE_MONITOR),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", CURSOR_EMBEDDED),
        }), CALL_TIMEOUT_MS)
        log("COSMIC portal picker: choose the monitor to mirror")
        results = self._call("Start", "(oossa{sv})", (self.path, "", "", {}),
                             START_TIMEOUT_MS)
        self.streams = results.get("streams") or []
        if not self.streams:
            self.close()
            raise RuntimeError("the COSMIC portal returned no screen stream")
        self.node = int(self.streams[0][0])
        props = self.streams[0][1] if len(self.streams[0]) > 1 else {}
        self.description = self._describe(props)

    @staticmethod
    def _describe(props):
        if not isinstance(props, dict):
            return ""
        size = props.get("size")
        position = props.get("position")
        if isinstance(size, (list, tuple)) and len(size) == 2:
            text = f"{int(size[0])}x{int(size[1])}"
            if isinstance(position, (list, tuple)) and len(position) == 2:
                text += f" at {int(position[0])},{int(position[1])}"
            return text
        return ""

    def _call(self, method, signature, args, timeout_ms):
        """Call a COSMIC ScreenCast impl method; returns its results dict."""
        handle = (f"{PORTAL_PATH}/request/tandem/"
                  f"{os.getpid()}_{next(_serial)}")
        code, results = self.bus.call_sync(
            COSMIC_BUS, PORTAL_PATH, SCREENCAST_IFACE, method,
            GLib.Variant(signature, (handle,) + tuple(args)),
            GLib.VariantType("(ua{sv})"), Gio.DBusCallFlags.NONE,
            timeout_ms, None).unpack()
        if code != 0:
            raise RuntimeError(f"COSMIC portal {method} refused (code {code})")
        return results

    def close(self):
        try:
            self.bus.call_sync(COSMIC_BUS, self.path, SESSION_IFACE, "Close",
                               None, None, Gio.DBusCallFlags.NONE, 3000, None)
        except Exception:
            pass                    # already gone
