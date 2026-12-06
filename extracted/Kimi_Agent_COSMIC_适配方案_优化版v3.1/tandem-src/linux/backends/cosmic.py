"""
cosmic.py - COSMIC / wlroots-style backend.

Mode A (auto): use wlr-randr to configure an existing wlroots headless output,
then capture it with wf-recorder. Important boundary: stock wlr-randr cannot
create outputs; it configures outputs that already exist. Creation of a
HEADLESS-* output must be done by the compositor or a compositor-specific tool.
If no suitable output exists, setup() raises and tandemd falls back to Mode B.

Mode B (compat): do not create a monitor. Enumerate existing PipeWire video
source nodes (normally from an already-running screen-share / screencast), let
the user choose one (--pipewire-node, or an interactive prompt when the daemon
is attached to a terminal), then only capture -> H.264 -> stream -> forward
touch. This mode never changes the monitor layout.

Touch/keyboard/pointer use /dev/uinput, the same generic devices the Hyprland
backend uses. This is not compositor-private input injection. On COSMIC, if an
absolute uinput touchscreen is not confined to the selected output, use libei
(see docs below) as the replacement input path; that is intentionally not
implemented here because COSMIC/libei support varies by release.
"""

import json
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time

import colour
import uinput_touch
from . import gstreamer
from . import portal_cast
from .layout import valid_scale  # noqa: F401
from . import hyprland as wl

ENCODER_CHOICES = wl.ENCODER_CHOICES


def log(*a):
    try:
        print("[tandemd]", *a, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _run(argv, timeout=8):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _outputs():
    """Outputs from wlr-randr as one normalized shape.

    wlr-randr only gained `--json` in 0.4.0, and its JSON schema is not the
    one an early version of this backend assumed:

        {"name": "eDP-1", "description": "...", "enabled": true,
         "modes": [{"width": 1920, "height": 1080, "refresh": 60.0,
                    "preferred": true, "current": true}],
         "position": {"x": 0, "y": 0}, "scale": 1.0, "transform": "normal"}

    Ubuntu 22.04 ships 0.2.0 and 24.04 ships 0.3.0, where `--json` is an
    unknown option; there the stable human-readable output is parsed
    instead. Both paths return the same list of

        {"name", "description", "enabled", "x", "y", "scale",
         "mode": {"width", "height", "refresh"}}

    so every caller (layout, pointer, diagnostics) works on either version.
    """
    if not shutil.which("wlr-randr"):
        return []
    parsed = _outputs_json()
    if parsed is not None:
        return parsed
    return _outputs_text()


def _outputs_json():
    """wlr-randr --json (0.4+), normalized; None means "use the text output"."""
    try:
        r = _run(["wlr-randr", "--json"])
    except Exception:
        return None
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout or "[]")
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    out = []
    for o in data:
        if not isinstance(o, dict) or not o.get("name"):
            continue
        mode = {"width": 0, "height": 0, "refresh": 0.0}
        modes = o.get("modes")
        if isinstance(modes, list) and modes:
            usable = [m for m in modes if isinstance(m, dict)]
            chosen = (next((m for m in usable if m.get("current")), None)
                      or next((m for m in usable if m.get("preferred")), None)
                      or (usable[0] if usable else None))
            if chosen is not None:
                mode = {"width": _int(chosen.get("width")),
                        "height": _int(chosen.get("height")),
                        "refresh": _num(chosen.get("refresh"))}
        elif isinstance(o.get("mode"), dict):
            # Older/alternative shape: a single mode at the top level.
            m = o["mode"]
            mode = {"width": _int(m.get("width")),
                    "height": _int(m.get("height")),
                    "refresh": _num(m.get("refresh"))}
        position = o.get("position")
        if not isinstance(position, dict):
            position = {"x": o.get("x", 0), "y": o.get("y", 0)}
        out.append({
            "name": str(o["name"]),
            "description": str(o.get("description") or ""),
            "enabled": bool(o.get("enabled", True)),
            "x": _int(position.get("x")),
            "y": _int(position.get("y")),
            "scale": _num(o.get("scale", 1.0), 1.0) or 1.0,
            "mode": mode,
        })
    return out


# wlr-randr's text output (0.2.0 / 0.3.0, and still valid on newer ones):
#
#     eDP-1 "eDP-1"
#       Physical size: 344x194 mm
#       Enabled: yes
#       Modes:
#         1920x1080 px, 60.000000 Hz (preferred, current)
#         1280x720 px, 59.940000 Hz
#       Position: 0,0
#       Transform: normal
#       Scale: 1.000000
_TEXT_MODE = re.compile(
    r"^\s*(\d+)x(\d+)\s+px,\s*([\d.]+)\s+Hz\s*(?P<flags>.*)$")
_TEXT_ENABLED = re.compile(r"^\s*Enabled:\s*(yes|no)\s*$", re.I)
_TEXT_POSITION = re.compile(r"^\s*Position:\s*(-?\d+)\s*,\s*(-?\d+)")
_TEXT_SCALE = re.compile(r"^\s*Scale:\s*([\d.]+)")


def _outputs_text():
    try:
        r = _run(["wlr-randr"])
    except Exception:
        return []
    if r.returncode != 0:
        return []
    return _parse_outputs_text(r.stdout or "")


def _parse_outputs_text(text):
    """Parse wlr-randr's text output into the normalized output dicts."""
    out = []
    cur = None
    for raw in text.splitlines():
        if not raw.strip():
            continue
        if not raw[0].isspace():
            # Output header: NAME "DESCRIPTION" (the description may be missing).
            line = raw.strip()
            name, _, rest = line.partition(" ")
            rest = rest.strip()
            if rest.startswith('"') and rest.endswith('"') and len(rest) >= 2:
                rest = rest[1:-1]
            cur = {"name": name, "description": rest, "enabled": True,
                   "x": 0, "y": 0, "scale": 1.0,
                   "mode": {"width": 0, "height": 0, "refresh": 0.0},
                   "_current_mode": False}
            out.append(cur)
            continue
        if cur is None:
            continue
        match = _TEXT_MODE.match(raw)
        if match:
            width, height = int(match.group(1)), int(match.group(2))
            refresh = _num(match.group(3))
            flags = match.group("flags") or ""
            # Prefer the mode marked current; otherwise the first one listed.
            if "(current)" in flags or not cur["_current_mode"]:
                cur["mode"] = {"width": width, "height": height,
                               "refresh": refresh}
                cur["_current_mode"] = True
            continue
        match = _TEXT_ENABLED.match(raw)
        if match:
            cur["enabled"] = match.group(1).lower() == "yes"
            continue
        match = _TEXT_POSITION.match(raw)
        if match:
            cur["x"], cur["y"] = int(match.group(1)), int(match.group(2))
            continue
        match = _TEXT_SCALE.match(raw)
        if match:
            cur["scale"] = _num(match.group(1), 1.0) or 1.0
    for o in out:
        o.pop("_current_mode", None)
    return out


def _capture_failure_message(codec, tried, tail):
    """The error when mode A's wf-recorder never produced a frame.

    wf-recorder only knows wlr-screencopy. COSMIC implements
    ext-image-copy-capture instead, so "no working encoder" would be
    misleading: recognise the protocol failure in wf-recorder's stderr and
    point at the portal path.
    """
    message = (f"no working {codec.upper()} encoder (tried: "
               f"{'; '.join(tried) or 'none'})")
    if tail:
        message += "; last wf-recorder output: " + tail
    lowered = tail.lower()
    if any(k in lowered for k in ("screencopy", "protocol",
                                  "not supported", "unsupported")):
        message += ("; this compositor does not support wlr-screencopy "
                    "(COSMIC does not), so wf-recorder cannot capture it. "
                    "Use mode B with the COSMIC portal (--pipewire-portal)")
    return message


def _pw_nodes():
    """Existing PipeWire video source nodes, best effort via pw-dump."""
    if not shutil.which("pw-dump"):
        return []
    try:
        r = _run(["pw-dump"], timeout=8)
        data = json.loads(r.stdout or "[]")
    except Exception:
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "PipeWire:Interface:Node":
            continue
        props = item.get("info", {}).get("props", {}) or {}
        if props.get("media.class") not in ("Stream/Output/Video",
                                            "Video/Source"):
            continue
        node_id = item.get("id")
        if node_id is None:
            continue
        try:
            node_id = int(node_id)
        except (TypeError, ValueError):
            # A malformed pw-dump entry must not abort the whole enumeration.
            continue
        name = props.get("node.name") or props.get("media.name") or str(node_id)
        desc = props.get("node.description") or props.get("media.name") or name
        out.append({"id": node_id, "name": str(name),
                    "description": str(desc)})
    # De-duplicate by id: pw-dump can list the same node under both a
    # "Video/Source" and an "Stream/Output/Video" classification.
    seen = set()
    unique = []
    for n in out:
        if n["id"] not in seen:
            seen.add(n["id"])
            unique.append(n)
    return unique


def session_confidence():
    desk = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if "cosmic" in desk:
        # Mode B works without wlr-randr, so do not gate detection on it.
        return 4
    if os.environ.get("WAYLAND_DISPLAY") and any(
            k in desk for k in ("sway", "river", "labwc", "wlroots", "wayfire")):
        return 2
    return 0


def session_problem():
    if not os.environ.get("WAYLAND_DISPLAY"):
        return ["COSMIC/wlroots mode needs a Wayland session (WAYLAND_DISPLAY)."]
    return None


def describe_primary_monitor():
    for o in _outputs():
        if o.get("enabled") and not str(o.get("name", "")).startswith("HEADLESS"):
            mode = o.get("mode", {})
            return (f"{o.get('name')}  {mode.get('width')}x{mode.get('height')}"
                    f"@{mode.get('refresh')}  scale {o.get('scale', 1)}")
    return None


def remove_leftover_output(output_name):
    # Mode A never creates outputs with stock wlr-randr, so there is normally
    # nothing to remove. Disable ours if it still exists.
    try:
        for o in _outputs():
            if o.get("name") == output_name and o.get("enabled"):
                _run(["wlr-randr", "--output", output_name, "--off"], timeout=5)
                return
    except Exception:
        pass


def _output_box(output):
    """(x, y, w, h) in layout pixels for one wlr-randr output.

    wlr-randr reports x/y in layout coordinates and the mode in physical
    pixels; dividing by scale converts the size back to layout pixels.
    """
    scale = output.get("scale", 1) or 1
    mode = output.get("mode", {}) or {}
    return (int(output.get("x", 0)), int(output.get("y", 0)),
            int(int(mode.get("width", 0)) / scale),
            int(int(mode.get("height", 0)) / scale))


def _layout_box(boxes):
    """Bounding box (x, y, w, h) enclosing every (x, y, w, h) in `boxes`."""
    if not boxes:
        return 0, 0, 0, 0
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[0] + b[2] for b in boxes),
            max(b[1] + b[3] for b in boxes))


def touch_setup_problem():
    return uinput_touch.uinput_setup_problem()


def encoder_choices():
    return ENCODER_CHOICES


class CosmicBackend:
    name = "cosmic"
    honors_keep_output = False

    def __init__(self, args):
        self.a = args
        self.proc = None
        self.stream = None
        self.node = getattr(args, "pipewire_node", None)
        self._portal = None
        self._wf_tail = []
        # An explicit node or prompt is an unambiguous request for mode B.
        # --pipewire-portal is only honoured as a mode-B request on an actual
        # COSMIC session: a wlroots user (sway, ...) must keep mode A even
        # though the TUI passes --pipewire-portal by default.
        on_cosmic = "cosmic" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        self._forced_b = (self.node is not None
                          or getattr(args, "pipewire_prompt", False)
                          or (on_cosmic
                              and getattr(args, "pipewire_portal", False)))
        self.mode = ("B" if (self._forced_b
                             or not shutil.which("wlr-randr")
                             or not shutil.which("wf-recorder")) else "A")
        # "EXT-1" is tandemd's generic default for the other backends, not a
        # name COSMIC can use. Treat it like "unset" and resolve a real
        # HEADLESS-* output from the live layout in _setup_mode_a().
        requested = getattr(args, "output", None)
        self.output_explicit = bool(requested) and requested != "EXT-1"
        self.output = requested if self.output_explicit else "HEADLESS-1"
        self._working = None
        self._working_plain = False
        self._selector = gstreamer.EncoderSelector(args, "COSMIC")

    @staticmethod
    def missing():
        # Mode B is possible without wlr-randr/wf-recorder/pw-dump, and the
        # COSMIC portal path needs no node enumeration at all. Only GStreamer
        # and an H.264 encoder are hard requirements; setup() explains
        # mode-specific failures clearly.
        return list(gstreamer.missing_pipeline_tools())

    def setup(self):
        if self.mode == "B":
            self._setup_mode_b()
            return
        try:
            self._setup_mode_a()
        except Exception as e:
            log(f"warning: COSMIC mode A failed ({e}); falling back to PipeWire "
                "compatibility mode")
            self.mode = "B"
            self._setup_mode_b()

    def _resolve_output(self, outputs):
        """The output to configure in mode A: an explicit --output, else the
        first enabled HEADLESS-* output, else "HEADLESS-1"."""
        if self.output_explicit:
            return self.output
        for o in outputs:
            name = str(o.get("name", ""))
            if o.get("enabled") and name.startswith("HEADLESS"):
                return name
        return "HEADLESS-1"

    def _setup_mode_a(self):
        a = self.a
        outputs = _outputs()
        self.output = self._resolve_output(outputs)
        me = next((o for o in outputs if o.get("name") == self.output), None)
        if me is None:
            raise RuntimeError(
                f"output {self.output} does not exist; stock wlr-randr cannot "
                "create wlroots outputs, only configure them. COSMIC does not "
                "expose a headless/virtual output, so use mode B (the portal) "
                "instead")
        scale = valid_scale(a.width, a.height, a.scale)
        pos = self._position_for(outputs, self.output, a.side, a.width,
                                 a.height, scale)
        base = ["wlr-randr", "--output", self.output,
                "--pos", f"{pos[0]},{pos[1]}", "--scale", str(scale)]
        # A mode name with the refresh is the most precise form, but some
        # outputs/compositors only accept WxH: retry without "@fps" then.
        r = _run(base + ["--mode", f"{a.width}x{a.height}@{a.fps}"], timeout=8)
        if r.returncode != 0:
            r = _run(base + ["--mode", f"{a.width}x{a.height}"], timeout=8)
        if r.returncode != 0:
            raise RuntimeError("wlr-randr rejected the mode/placement: "
                               + (r.stderr or r.stdout or "no output").strip())
        log(f"COSMIC mode A: configured {self.output} at "
            f"{a.width}x{a.height} scale {scale:g}")

    def _setup_mode_b(self):
        # The COSMIC portal is the one capture path that works out of the box
        # on a stock COSMIC session: it opens the desktop's own monitor
        # picker and returns a PipeWire node for the display the user chose.
        # Prefer an explicit --pipewire-node, then the portal (when asked for
        # or when there is no pre-existing screencast node), then existing
        # nodes.
        if self.node is not None:
            self._use_explicit_node()
            return

        want_portal = getattr(self.a, "pipewire_portal", False)
        portal_error = None
        if want_portal or not _pw_nodes():
            reason = portal_cast.unavailable_reason()
            if reason is not None:
                portal_error = reason
            else:
                try:
                    self._portal = portal_cast.ScreenCastSession()
                    self.node = self._portal.node
                    log(f"COSMIC mode B: portal screencast node {self.node}"
                        + (f" ({self._portal.description})"
                           if getattr(self._portal, "description", "") else ""))
                    return
                except Exception as e:
                    portal_error = str(e)

        nodes = _pw_nodes()
        if not nodes:
            hint = ("The COSMIC portal could not start: " + portal_error
                    if portal_error else
                    "Start a COSMIC screen share/screencast for the output "
                    "you want")
            raise RuntimeError(
                "no PipeWire video source is available: " + hint)
        if getattr(self.a, "pipewire_prompt", False) and sys.stdin.isatty():
            print("Select a PipeWire output to capture:")
            for i, n in enumerate(nodes, 1):
                print(f"  {i}. {n['id']}: {n['description']} [{n['name']}]")
            choice = input(f"1-{len(nodes)} [1]: ").strip() or "1"
            try:
                self.node = nodes[int(choice) - 1]["id"]
            except Exception as e:
                raise RuntimeError(f"invalid PipeWire output choice: {choice}") from e
        if self.node is None:
            if len(nodes) == 1:
                self.node = nodes[0]["id"]
                log(f"COSMIC mode B: using the only PipeWire output "
                    f"{self.node} ({nodes[0]['description']})")
            else:
                names = ", ".join(f"{n['id']}:{n['description']}" for n in nodes[:5])
                raise RuntimeError(
                    "several PipeWire outputs exist; choose one with "
                    f"--pipewire-node. Available: {names}")
        log(f"COSMIC mode B: capturing existing PipeWire node {self.node}")

    def _use_explicit_node(self):
        try:
            self.node = int(self.node)
        except (TypeError, ValueError):
            raise RuntimeError(
                f"invalid --pipewire-node {self.node!r}: expected a "
                "numeric PipeWire node id (see pw-dump)") from None
        log(f"COSMIC mode B: capturing PipeWire node {self.node}")

    @staticmethod
    def _position_for(outputs, own, side, width, height, scale):
        """Top-left for the new output, in wlroots layout coordinates.

        wlr-randr's positions are already layout (logical) coordinates, and
        each output's logical size is its physical mode divided by its own
        scale; dividing the result by the new output's scale again (the old
        bug) shifted every right/down placement inward.
        """
        enabled = [o for o in outputs if o.get("enabled")]
        boxes = []
        for o in enabled:
            if o.get("name") == own:
                continue
            x, y = int(o.get("x", 0)), int(o.get("y", 0))
            s = o.get("scale", 1) or 1
            w = int(int(o.get("mode", {}).get("width", 0)) / s)
            h = int(int(o.get("mode", {}).get("height", 0)) / s)
            boxes.append((x, y, w, h))
        if not boxes:
            return 0, 0
        ext_w = int(round(width / scale))
        ext_h = int(round(height / scale))
        if side == "left":
            x = min(b[0] for b in boxes) - ext_w
            y = min(b[1] for b in boxes)
        elif side == "up":
            x = min(b[0] for b in boxes)
            y = min(b[1] for b in boxes) - ext_h
        elif side == "down":
            x = min(b[0] for b in boxes)
            y = max(b[1] + b[3] for b in boxes)
        else:
            x = max(b[0] + b[2] for b in boxes)
            y = min(b[1] for b in boxes)
        return int(round(x)), int(round(y))

    def _candidates(self):
        a = self.a
        req = a.encoder if a.encoder.startswith(("h264_", "hevc_", "libx26",
                                                   "libopenh264")) else "auto"
        cands = wl.encoder_candidates(req, a.device)
        if a.codec == "hevc":
            cands = [c for c in cands if c[0] not in (wl.XDPH_NVENC, "libopenh264")]
        if self._working:
            cands.sort(key=lambda c: self._key(c) != self._working)
        return cands

    @staticmethod
    def _key(cand):
        encoder, device, env, _ = cand
        return encoder, device, tuple(sorted(env.items()))

    def start_capture(self):
        self.stop_capture()
        if self.mode == "B":
            try:
                self.proc, self.stream = self._selector.start(self.node)
                return self.stream
            except Exception as e:
                raise RuntimeError(
                    f"capture of PipeWire node {self.node} failed: {e}") from e
        a = self.a
        tried = []
        self._wf_tail = []
        candidates = self._candidates()   # compute once; sorting must be stable
        last = len(candidates) - 1
        for i, cand in enumerate(candidates):
            encoder, device, env, desc = cand
            if a.codec == "hevc":
                encoder = encoder.replace("h264_", "hevc_").replace("264", "265")
            log(f"encoder: {desc}")
            tried.append(desc)
            proven = self._key(cand) == self._working
            for plain in ([self._working_plain] if proven else [False, True]):
                try:
                    self._spawn_wf(encoder, device, env, plain)
                except Exception as e:
                    log(f"encoder {encoder} could not start ({e})")
                    self.stop_capture()
                    continue
                problem = self._fails_to_start()
                if not problem or (problem == "silent" and (proven or i == last)):
                    self._working = self._key(cand)
                    self._working_plain = plain
                    return self.stream
                self.stop_capture()
                if not plain:
                    log(f"encoder {encoder} failed with BT.709 colour; retrying plain")
            log(f"encoder {encoder} failed; trying next")
        tail = " | ".join(self._wf_tail[-4:])
        raise RuntimeError(_capture_failure_message(a.codec, tried, tail))

    def _spawn_wf(self, encoder, device, env, plain_colour=False):
        a = self.a
        cmd = ["wf-recorder", "-o", self.output, "-c", encoder]
        if device:
            cmd += ["-d", device]
        if not encoder.endswith(("_vaapi", "_nvenc")):
            cmd += ["-x", "yuv420p"]
        if not plain_colour:
            cmd += colour.wf_recorder_args(encoder)
        for p in wl.encoder_params(encoder, a):
            cmd += ["-p", p]
        if "buffrate" in wl.wf_recorder_flags():
            cmd += ["-B", str(a.fps)]
        cmd += [f"--muxer={'hevc' if a.codec == 'hevc' else 'h264'}",
                "-f", "/dev/stdout"]
        log("capture cmd: " + " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0,
                                     env={**os.environ, **env},
                                     preexec_fn=wl._die_with_parent)
        self.stream = self.proc.stdout
        threading.Thread(target=self._wf_log, args=(self.proc,),
                         daemon=True).start()

    def _stopping(self):
        return bool(getattr(self, "stop_requested", None) and
                    self.stop_requested())

    def _fails_to_start(self, grace=4.0):
        p = self.proc
        end = time.time() + grace
        while time.time() < end:
            if p.poll() is not None:
                return "exited"
            if self._stopping():
                return None
            r, _, _ = select.select([self.stream], [], [], 0.1)
            if r:
                time.sleep(0.2)
                return "exited" if p.poll() is not None else None
        log(f"no output after {grace:g}s")
        return "silent"

    def _wf_log(self, proc):
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").split("\r")[-1].strip()
            if line:
                log("wf: " + line)
                self._wf_tail.append(line)
                if len(self._wf_tail) > 20:
                    del self._wf_tail[:-20]

    def capabilities(self):
        """Structured report of what this session can actually do.

        Surfaces mode A/B readiness and the libei fallback state in one place
        so diagnostics (and the TUI) don't have to re-derive it.
        """
        try:
            import libei_input
            libei = libei_input.probe()
        except Exception as e:              # probing must never break startup
            libei = {"usable": False, "reason": f"probe failed: {e}"}
        return {
            "mode": self.mode,
            "wlr_randr": bool(shutil.which("wlr-randr")),
            "wf_recorder": bool(shutil.which("wf-recorder")),
            "pw_dump": bool(shutil.which("pw-dump")),
            "uinput": uinput_touch.uinput_access_problem() is None,
            "libei": libei,
        }

    def create_touch_surface(self):
        problem = uinput_touch.uinput_access_problem()
        if problem:
            # Honest fallback guidance: say exactly whether libei could be an
            # alternative here, rather than leaving the user at a dead end.
            try:
                import libei_input
                extra = libei_input.status_line()
            except Exception:
                extra = "libei status unavailable"
            raise RuntimeError(f"{problem}; run tandem on the computer and "
                               f"press t. Alternate input: {extra}")
        surface = uinput_touch.VirtualTouchscreen(self.a.width, self.a.height)
        if self.mode == "A":
            surface.description += f" (uinput; map to {self.output} in COSMIC if needed)"
        else:
            surface.description += " (uinput; absolute mapping depends on COSMIC output rules)"
        return surface

    def create_pointer(self):
        import uinput_pointer
        problem = uinput_touch.uinput_access_problem()
        if problem:
            raise RuntimeError(f"{problem}; run tandem on the computer and press t")

        if self.mode == "B":
            # Mode B captures an existing PipeWire stream, so there is no
            # virtual output to map onto. We still offer a pointer: use the
            # live wlr-randr layout when available, otherwise fall back to a
            # desktop-sized coordinate space at the origin. The phone already
            # sees that same stream, so absolute coordinates remain intuitive.
            def geometry():
                outputs = [o for o in _outputs() if o.get("enabled")]
                if outputs:
                    boxes = [_output_box(o) for o in outputs]
                    return _layout_box(boxes), boxes[0]
                box = (0, 0, max(1, self.a.width), max(1, self.a.height))
                log("COSMIC mode B: no wlr-randr layout; pointer maps to "
                    f"{self.a.width}x{self.a.height} at origin")
                return box, box

            pointer = uinput_pointer.VirtualPointer(geometry)
            pointer.description += (" (PipeWire compat; coordinates map to "
                                    "the existing desktop)")
            return pointer

        # Mode A: absolute pointer over the real headless output we placed.
        def geometry():
            outputs = [o for o in _outputs() if o.get("enabled")]
            me = next((o for o in outputs if o.get("name") == self.output), None)
            if not me:
                raise RuntimeError(f"{self.output} is not in the monitor layout")
            boxes = [_output_box(o) for o in outputs]
            return _layout_box(boxes), _output_box(me)

        return uinput_pointer.VirtualPointer(geometry)

    def create_keyboard(self):
        import keyboard
        problem = uinput_touch.uinput_access_problem()
        if problem:
            raise RuntimeError(f"{problem}; run tandem on the computer and press t")
        # wlroots compositors usually follow the default XKB layout. If COSMIC
        # exposes a specific configured layout through an input protocol, use it.
        layout = os.environ.get("XKB_DEFAULT_LAYOUT", "")
        variant = os.environ.get("XKB_DEFAULT_VARIANT", "")
        return keyboard.VirtualKeyboard(keyboard.Keymap(layout=layout,
                                                        variant=variant))

    def apply_live(self, side, scale):
        if self.mode == "B":
            raise RuntimeError("PipeWire compatibility mode has no virtual monitor to move")
        a = self.a
        outputs = _outputs()
        snapped = valid_scale(a.width, a.height, scale)
        pos = self._position_for(outputs, self.output, side, a.width, a.height,
                                 snapped)
        r = _run(["wlr-randr", "--output", self.output, "--pos",
                  f"{pos[0]},{pos[1]}", "--scale", str(snapped)], timeout=8)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or "wlr-randr failed").strip())
        log(f"moved {self.output} side={side} scale={snapped}")

    def resize(self, width, height):
        if self.mode == "B":
            raise RuntimeError("cannot resize an existing PipeWire output; create/choose another node")
        self.a.width, self.a.height = width, height
        self._setup_mode_a()
        time.sleep(0.5)

    def stop_capture(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            if self.mode == "B":
                # Mode B is a gstreamer-managed gst-launch (own session, its
                # stderr already forwarded by gstreamer). Stop it exactly as
                # GNOME/KDE do so EncoderSelector sees a clean SIGTERM/SIGKILL
                # and keeps its remembered encoder for the next restart.
                gstreamer.stop_pipeline(p)
            else:
                # Mode A is our own wf-recorder writing to /dev/stdout: drain
                # the pipe while terminating so it can't block on a full pipe.
                drain = threading.Thread(target=wl._discard,
                                         args=(self.stream,), daemon=True)
                p.terminate()
                drain.start()
                try:
                    p.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=2.0)
                drain.join(timeout=0.5)
        if self.stream:
            try:
                self.stream.close()
            except OSError:
                pass
        self.stream = None

    def teardown(self):
        self.stop_capture()
        portal, self._portal = self._portal, None
        if portal is not None:
            try:
                portal.close()
            except Exception as e:
                log(f"warning: closing the portal screencast session failed: {e}")
        if self.mode == "A":
            remove_leftover_output(self.output)
