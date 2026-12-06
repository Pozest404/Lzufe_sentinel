"""
libei_input.py - capability probe and honest fallback for libei-based touch.

COSMIC releases differ in how (or whether) they expose the EIS/libei input
protocol. This module does NOT pretend to inject touch through libei: doing
that needs a live EIS compositor endpoint, a libei connection and a frame
loop, none of which can be assumed on a given COSMIC build. What it does
provide is an accurate, testable answer to "could libei work here, and what
is missing?" so the COSMIC backend can give the user a real next step
instead of a dead end when /dev/uinput is unavailable.

The library-side probe is best effort and never raises. Importing this module
has no side effects beyond a few cached lookups.
"""

import ctypes
import ctypes.util
import shutil
import subprocess

# A short, stable status shape consumed by cosmic.create_touch_surface() and
# by the tests. `usable` means: a library AND a Python binding are present.
# Transport to a real compositor is still the caller's responsibility.
_STATUS = None


def _library():
    """(name, path) of the first libei/libeis we can find, else (None, None)."""
    for candidate in ("ei", "eis"):
        path = ctypes.util.find_library(candidate)
        if path:
            return f"lib{candidate}.so.1", path
    # find_library needs ldconfig; on a minimal system the soname may still be
    # installed. Fall back to a direct dlopen of the common sonames.
    for soname in ("libei.so.1", "libeis.so.1"):
        try:
            ctypes.CDLL(soname)
            return soname, soname
        except OSError:
            continue
    return None, None


def _gi_binding():
    """Name of an available GObject-EIS binding, or None.

    Most distributions ship the C library without an 'Eis' typelib, so this
    is genuinely optional and always wrapped.
    """
    try:
        import gi
        gi.require_version("Eis", "1.0")
        from gi.repository import Eis  # noqa: F401
        return "GObject.Eis-1.0"
    except Exception:
        return None


def probe(refresh=False):
    """Structured capability report. Cached unless `refresh=True`.

    Keys: usable (bool), library (str|None), library_path (str|None),
    binding (str|None), endpoint (str|None), reason (str|None).
    """
    global _STATUS
    if _STATUS is not None and not refresh:
        return dict(_STATUS)

    lib, lib_path = _library()
    binding = _gi_binding()
    # libei reaches a compositor over a unix socket advertised via an env var
    # (the EIS implementation sets this for its clients). Its presence is a
    # strong hint a live endpoint exists; its absence does not prove there is
    # none, so it is reported but never used to veto `usable`.
    import os
    endpoint = os.environ.get("EIS_SOCKET_PATH") or None

    missing = []
    if not lib:
        missing.append("libei/libeis shared library")
    if not binding:
        missing.append("a GObject EIS binding (Eis-1.0 typelib)")
    usable = lib is not None and binding is not None
    reason = None if usable else "missing: " + ", ".join(missing)
    _STATUS = {"usable": usable, "library": lib, "library_path": lib_path,
               "binding": binding, "endpoint": endpoint, "reason": reason}
    return dict(_STATUS)


def status_line():
    """One-line, user-facing summary of libei readiness (no exception)."""
    s = probe()
    if s["usable"]:
        return (f"libei available ({s['library']} + {s['binding']}"
                + (f", endpoint {s['endpoint']}" if s["endpoint"] else "")
                + ")")
    return "libei unavailable: " + (s["reason"] or "unknown reason")


def problem():
    """None when libei could be used, else a clear reason string.

    Used by the COSMIC backend to tell the user what stands between them and
    touch injection when uinput is not usable.
    """
    s = probe()
    return s["reason"]


class LibeiTouchscreen:
    """Capability-checking stand-in for a libei EIS touch device.

    Construction deliberately raises unless a library and binding exist, and
    even then raises a clear NotImplementedError for actual injection: the
    EIS connection/device/frame protocol needs a live compositor endpoint and
    is intentionally not faked. Tests assert this contract, not a touch
    stream. Keeping the class here gives a single, documented wiring point
    for a future full implementation without pretending one exists today.
    """

    def __init__(self, width, height, name="tandem-eis-touch"):
        self.description = f"libei EIS touchscreen '{name}' (experimental)"
        status = probe()
        if not status["usable"]:
            raise RuntimeError("libei touch cannot be used here: "
                               + (status["reason"] or "not available"))
        raise NotImplementedError(
            "libei touch injection requires a live EIS compositor endpoint "
            "and is not implemented in this build; use /dev/uinput instead")


def tool_hint():
    """Install hint for the platform, best effort (used in docs/diagnostics)."""
    # Existence of an executable is a weak but useful hint for package names.
    if shutil.which("cosmic"):
        return "install libei1 / gir1.2-eis-1.0 from your distribution"
    return "install libei1 and gir1.2-eis-1.0 (names vary by distribution)"


def _run(argv):
    """Reserved for future endpoint discovery; kept importable and testable."""
    return subprocess.run(argv, capture_output=True, text=True)
