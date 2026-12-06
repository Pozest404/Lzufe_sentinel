"""COSMIC backend: output/node parsing, mode selection and process cleanup.

Focuses on the invariants the COSMIC adaptation adds on top of the shared
backend contract: a malformed pw-dump must never abort enumeration, an
explicit --pipewire-node must select mode B without touching wlr-randr, and
mode B's gst-launch must be stopped the gstreamer way (SIGTERM/SIGKILL), not
the wf-recorder drain path.
"""

import support  # noqa: F401  (must come first: sys.path + scratch HOME)

import json
import os
import unittest
from unittest import mock

from backends import cosmic


def make_args(**overrides):
    args = mock.Mock()
    args.pipewire_node = None
    args.pipewire_prompt = False
    args.pipewire_portal = False
    args.output = None
    args.width = 1920
    args.height = 1080
    args.fps = 60
    args.scale = 1.0
    args.side = "right"
    args.encoder = "auto"
    args.codec = "h264"
    args.device = None
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def pw_dump(nodes):
    return json.dumps([
        {"type": "PipeWire:Interface:Node", "id": nid,
         "info": {"props": {"media.class": cls,
                            "node.name": name,
                            "node.description": desc}}}
        for nid, cls, name, desc in nodes
    ])


class PwNodesTest(unittest.TestCase):
    def test_only_video_sources_are_kept(self):
        dump = pw_dump([
            (10, "Stream/Output/Video", "scast", "Screen cast"),
            (11, "Stream/Output/Audio", "sink", "Audio"),
            (12, "Video/Source", "v4l2", "Webcam"),
        ])
        with mock.patch.object(cosmic.shutil, "which", return_value="/usr/bin/pw-dump"), \
                mock.patch.object(cosmic, "_run", return_value=mock.Mock(
                    returncode=0, stdout=dump)):
            nodes = cosmic._pw_nodes()
        self.assertEqual([n["id"] for n in nodes], [10, 12])

    def test_malformed_id_is_skipped_not_fatal(self):
        dump = json.dumps([
            {"type": "PipeWire:Interface:Node", "id": "not-an-int",
             "info": {"props": {"media.class": "Stream/Output/Video"}}},
            {"type": "PipeWire:Interface:Node", "id": 42,
             "info": {"props": {"media.class": "Stream/Output/Video",
                                "node.name": "good"}}},
        ])
        with mock.patch.object(cosmic.shutil, "which", return_value="/usr/bin/pw-dump"), \
                mock.patch.object(cosmic, "_run", return_value=mock.Mock(
                    returncode=0, stdout=dump)):
            nodes = cosmic._pw_nodes()
        self.assertEqual([n["id"] for n in nodes], [42])

    def test_duplicate_node_ids_are_collapsed(self):
        dump = pw_dump([
            (7, "Stream/Output/Video", "a", "first"),
            (7, "Video/Source", "a", "second classification"),
        ])
        with mock.patch.object(cosmic.shutil, "which", return_value="/usr/bin/pw-dump"), \
                mock.patch.object(cosmic, "_run", return_value=mock.Mock(
                    returncode=0, stdout=dump)):
            nodes = cosmic._pw_nodes()
        self.assertEqual([n["id"] for n in nodes], [7])

    def test_missing_tool_is_empty(self):
        with mock.patch.object(cosmic.shutil, "which", return_value=None):
            self.assertEqual(cosmic._pw_nodes(), [])


class ModeSelectionTest(unittest.TestCase):
    def test_explicit_node_forces_mode_b_even_with_wlr_randr(self):
        args = make_args(pipewire_node=9)
        with mock.patch.object(cosmic.shutil, "which",
                               side_effect=lambda t: "/usr/bin/" + t):
            backend = cosmic.CosmicBackend(args)
        self.assertEqual(backend.mode, "B")
        self.assertTrue(backend._forced_b)

    def test_explicit_prompt_forces_mode_b(self):
        args = make_args(pipewire_prompt=True)
        with mock.patch.object(cosmic.shutil, "which",
                               side_effect=lambda t: "/usr/bin/" + t):
            backend = cosmic.CosmicBackend(args)
        self.assertEqual(backend.mode, "B")

    def test_mode_a_needs_both_wlr_randr_and_wf_recorder(self):
        args = make_args()
        # wlr-randr present but wf-recorder absent -> must degrade to B.
        with mock.patch.object(cosmic.shutil, "which",
                               side_effect=lambda t: "/usr/bin/wlr-randr"
                               if t == "wlr-randr" else None):
            backend = cosmic.CosmicBackend(args)
        self.assertEqual(backend.mode, "B")

    def test_mode_a_when_both_tools_present(self):
        args = make_args()
        with mock.patch.object(cosmic.shutil, "which",
                               side_effect=lambda t: "/usr/bin/" + t):
            backend = cosmic.CosmicBackend(args)
        self.assertEqual(backend.mode, "A")

    def test_portal_flag_forces_mode_b_only_on_cosmic(self):
        args = make_args(pipewire_portal=True)
        with mock.patch.object(cosmic.shutil, "which",
                               side_effect=lambda t: "/usr/bin/" + t), \
                mock.patch.dict(os.environ,
                                {"XDG_CURRENT_DESKTOP": "COSMIC"}):
            on_cosmic = cosmic.CosmicBackend(args)
        with mock.patch.object(cosmic.shutil, "which",
                               side_effect=lambda t: "/usr/bin/" + t), \
                mock.patch.dict(os.environ,
                                {"XDG_CURRENT_DESKTOP": "sway"}):
            on_sway = cosmic.CosmicBackend(args)
        self.assertEqual(on_cosmic.mode, "B")
        self.assertEqual(on_sway.mode, "A")


class SetupModeBTest(unittest.TestCase):
    def _nodes(self):
        return [{"id": 3, "name": "a", "description": "screen"}]

    def test_single_node_auto_selected(self):
        backend = cosmic.CosmicBackend(make_args())
        with mock.patch.object(cosmic, "_pw_nodes", return_value=self._nodes()), \
                mock.patch.object(cosmic.shutil, "which", return_value=None):
            backend._setup_mode_b()
        self.assertEqual(backend.node, 3)

    def test_bad_explicit_node_is_a_clear_error(self):
        backend = cosmic.CosmicBackend(make_args())
        backend.node = "abc"
        with mock.patch.object(cosmic, "_pw_nodes", return_value=self._nodes()):
            with self.assertRaises(RuntimeError) as raised:
                backend._setup_mode_b()
        self.assertIn("--pipewire-node", str(raised.exception))

    def test_no_nodes_explains_what_to_do(self):
        backend = cosmic.CosmicBackend(make_args())
        with mock.patch.object(cosmic, "_pw_nodes", return_value=[]), \
                mock.patch.object(cosmic.portal_cast, "unavailable_reason",
                                  return_value="python3-gi is not installed"):
            with self.assertRaises(RuntimeError) as raised:
                backend._setup_mode_b()
        self.assertIn("no PipeWire video source is available",
                      str(raised.exception))
        self.assertIn("python3-gi", str(raised.exception))


class PortalModeBTest(unittest.TestCase):
    def _nodes(self):
        return [{"id": 3, "name": "a", "description": "screen"}]

    def test_portal_used_when_no_nodes_and_available(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_portal=True))
        session = mock.Mock(node=55, description="1920x1080 at 0,0")
        with mock.patch.object(cosmic, "_pw_nodes", return_value=[]), \
                mock.patch.object(cosmic.portal_cast, "unavailable_reason",
                                  return_value=None), \
                mock.patch.object(cosmic.portal_cast, "ScreenCastSession",
                                  return_value=session):
            backend._setup_mode_b()
        self.assertEqual(backend.node, 55)
        self.assertIs(backend._portal, session)

    def test_portal_preferred_over_existing_nodes(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_portal=True))
        session = mock.Mock(node=7, description="")
        with mock.patch.object(cosmic, "_pw_nodes", return_value=self._nodes()), \
                mock.patch.object(cosmic.portal_cast, "unavailable_reason",
                                  return_value=None), \
                mock.patch.object(cosmic.portal_cast, "ScreenCastSession",
                                  return_value=session):
            backend._setup_mode_b()
        self.assertEqual(backend.node, 7)

    def test_portal_failure_falls_back_to_nodes(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_portal=True))
        with mock.patch.object(cosmic, "_pw_nodes", return_value=self._nodes()), \
                mock.patch.object(cosmic.portal_cast, "unavailable_reason",
                                  return_value=None), \
                mock.patch.object(cosmic.portal_cast, "ScreenCastSession",
                                  side_effect=RuntimeError("picker failed")):
            backend._setup_mode_b()
        self.assertEqual(backend.node, 3)
        self.assertIsNone(backend._portal)

    def test_teardown_closes_portal_session(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_portal=True))
        portal = mock.Mock()
        backend._portal = portal
        with mock.patch.object(cosmic.gstreamer, "stop_pipeline"), \
                mock.patch.object(cosmic, "_outputs", return_value=[]):
            backend.teardown()
        portal.close.assert_called_once()
        self.assertIsNone(backend._portal)


class OutputParsingTest(unittest.TestCase):
    def test_json_schema_is_normalized(self):
        data = json.dumps([{
            "name": "eDP-1", "description": "Built-in", "enabled": True,
            "modes": [
                {"width": 1280, "height": 720, "refresh": 59.94,
                 "preferred": False, "current": False},
                {"width": 1920, "height": 1080, "refresh": 60.0,
                 "preferred": True, "current": True},
            ],
            "position": {"x": 0, "y": 0}, "scale": 1.5,
            "transform": "normal",
        }])
        with mock.patch.object(cosmic.shutil, "which",
                               return_value="/usr/bin/wlr-randr"), \
                mock.patch.object(cosmic, "_run", return_value=mock.Mock(
                    returncode=0, stdout=data, stderr="")):
            outputs = cosmic._outputs()
        self.assertEqual(len(outputs), 1)
        out = outputs[0]
        self.assertEqual(out["mode"],
                         {"width": 1920, "height": 1080, "refresh": 60.0})
        self.assertEqual((out["x"], out["y"], out["scale"]), (0, 0, 1.5))

    def test_text_output_is_used_when_json_is_unsupported(self):
        text = (
            'eDP-1 "eDP-1"\n'
            '  Enabled: yes\n'
            '  Modes:\n'
            '    1920x1080 px, 60.000000 Hz (preferred, current)\n'
            '    1280x720 px, 59.940000 Hz\n'
            '  Position: 0,0\n'
            '  Transform: normal\n'
            '  Scale: 1.500000\n'
        )
        responses = [mock.Mock(returncode=1, stdout="", stderr="unknown option"),
                     mock.Mock(returncode=0, stdout=text, stderr="")]
        with mock.patch.object(cosmic.shutil, "which",
                               return_value="/usr/bin/wlr-randr"), \
                mock.patch.object(cosmic, "_run", side_effect=responses):
            outputs = cosmic._outputs()
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0]["name"], "eDP-1")
        self.assertEqual(outputs[0]["mode"],
                         {"width": 1920, "height": 1080, "refresh": 60.0})
        self.assertEqual(outputs[0]["scale"], 1.5)

    def test_text_parser_prefers_current_mode(self):
        text = (
            'HDMI-A-1 "Monitor"\n'
            '  Enabled: no\n'
            '  Modes:\n'
            '    1920x1080 px, 60.000000 Hz (preferred)\n'
            '    1280x720 px, 60.000000 Hz (current)\n'
            '  Position: 1920,0\n'
            '  Scale: 1.000000\n'
        )
        out = cosmic._parse_outputs_text(text)[0]
        self.assertEqual(out["mode"],
                         {"width": 1280, "height": 720, "refresh": 60.0})
        self.assertFalse(out["enabled"])
        self.assertEqual((out["x"], out["y"]), (1920, 0))


class DefaultOutputTest(unittest.TestCase):
    OUTPUTS = [
        {"name": "eDP-1", "enabled": True},
        {"name": "HEADLESS-2", "enabled": True},
        {"name": "HEADLESS-3", "enabled": False},
    ]

    def test_default_prefers_enabled_headless(self):
        backend = cosmic.CosmicBackend(make_args(output=None))
        self.assertFalse(backend.output_explicit)
        self.assertEqual(backend._resolve_output(self.OUTPUTS), "HEADLESS-2")

    def test_generic_ext1_default_is_not_explicit(self):
        backend = cosmic.CosmicBackend(make_args(output="EXT-1"))
        self.assertFalse(backend.output_explicit)
        self.assertEqual(backend._resolve_output(self.OUTPUTS), "HEADLESS-2")

    def test_explicit_output_is_kept(self):
        backend = cosmic.CosmicBackend(make_args(output="DP-1"))
        self.assertTrue(backend.output_explicit)
        self.assertEqual(backend._resolve_output(self.OUTPUTS), "DP-1")


class PositionTest(unittest.TestCase):
    OUTPUTS = [{"name": "eDP-1", "enabled": True, "x": 0, "y": 0,
                "scale": 1.5, "mode": {"width": 2880, "height": 1620}}]

    def test_right_edge_is_not_divided_by_scale_again(self):
        # eDP-1 is 2880/1.5 = 1920 logical pixels wide; the new output must
        # start at x=1920, not 1920/scale.
        pos = cosmic.CosmicBackend._position_for(
            self.OUTPUTS, "HEADLESS-1", "right", 1920, 1080, 1.0)
        self.assertEqual(pos, (1920, 0))

    def test_left_edge_uses_logical_width(self):
        pos = cosmic.CosmicBackend._position_for(
            self.OUTPUTS, "HEADLESS-1", "left", 2400, 1080, 2.0)
        # New output is 2400/2 = 1200 logical wide, left of x=0: -1200.
        self.assertEqual(pos, (-1200, 0))


class ModeASetupTest(unittest.TestCase):
    OUTPUTS = [{"name": "HEADLESS-1", "enabled": True, "x": 0, "y": 0,
                "scale": 1.0, "mode": {"width": 1920, "height": 1080,
                                       "refresh": 60.0}}]

    def test_mode_without_refresh_is_retried(self):
        backend = cosmic.CosmicBackend(make_args(output="HEADLESS-1"))
        backend.mode = "A"
        backend.output_explicit = True
        calls = []

        def fake_run(argv, timeout=8):
            calls.append(list(argv))
            rejected = any("@" in part for part in argv)
            return mock.Mock(returncode=1 if rejected else 0,
                             stdout="", stderr="invalid mode")

        with mock.patch.object(cosmic, "_outputs", return_value=self.OUTPUTS), \
                mock.patch.object(cosmic, "_run", side_effect=fake_run):
            backend._setup_mode_a()
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("@" in part for part in calls[0]))
        self.assertFalse(any("@" in part for part in calls[1]))

    def test_missing_output_points_at_the_portal(self):
        backend = cosmic.CosmicBackend(make_args())
        with mock.patch.object(cosmic, "_outputs", return_value=[]):
            with self.assertRaises(RuntimeError) as raised:
                backend._setup_mode_a()
        self.assertIn("portal", str(raised.exception))

    def test_screencopy_failure_message_points_at_the_portal(self):
        message = cosmic._capture_failure_message(
            "h264", ["h264_vaapi"],
            "compositor does not support the wlr-screencopy protocol")
        self.assertIn("wlr-screencopy", message)
        self.assertIn("--pipewire-portal", message)


class ApplyLiveTest(unittest.TestCase):
    def test_apply_live_sends_the_snapped_scale(self):
        backend = cosmic.CosmicBackend(make_args())
        backend.mode = "A"
        backend.output = "HDMI-A-1"
        outputs = [{"name": "eDP-1", "enabled": True, "x": 0, "y": 0,
                    "scale": 1.0, "mode": {"width": 1920, "height": 1080}}]
        calls = []

        def fake_run(argv, timeout=8):
            calls.append(list(argv))
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(cosmic, "_outputs", return_value=outputs), \
                mock.patch.object(cosmic, "_run", side_effect=fake_run):
            backend.apply_live("right", 1.2345)
        command = calls[0]
        index = command.index("--scale")
        self.assertEqual(command[index + 1],
                         str(cosmic.valid_scale(1920, 1080, 1.2345)))
        self.assertNotEqual(command[index + 1], "1.2345")


class LayoutHelperTest(unittest.TestCase):
    def test_output_box_divides_by_scale(self):
        box = cosmic._output_box({"x": 10, "y": 20, "scale": 2,
                                  "mode": {"width": 3840, "height": 2160}})
        self.assertEqual(box, (10, 20, 1920, 1080))

    def test_layout_box_encloses_all(self):
        boxes = [(0, 0, 1920, 1080), (1920, 0, 1280, 800)]
        self.assertEqual(cosmic._layout_box(boxes), (0, 0, 3200, 1080))

    def test_empty_layout_box(self):
        self.assertEqual(cosmic._layout_box([]), (0, 0, 0, 0))


class ModeBPointerTest(unittest.TestCase):
    def test_mode_b_pointer_uses_wlr_layout(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_node=9))
        self.assertEqual(backend.mode, "B")
        outputs = [{"name": "eDP-1", "enabled": True, "x": 0, "y": 0,
                    "scale": 1, "mode": {"width": 1920, "height": 1080}}]
        fake_pointer = mock.Mock()
        fake_pointer.description = ""
        with mock.patch.object(cosmic, "uinput_touch") as uit, \
                mock.patch.object(cosmic, "_outputs", return_value=outputs), \
                mock.patch("uinput_pointer.VirtualPointer",
                           return_value=fake_pointer) as ctor:
            uit.uinput_access_problem.return_value = None
            ptr = backend.create_pointer()
        self.assertIs(ptr, fake_pointer)
        geometry = ctor.call_args[0][0]
        self.assertEqual(geometry(), ((0, 0, 1920, 1080), (0, 0, 1920, 1080)))
        self.assertIn("PipeWire", ptr.description)

    def test_mode_b_pointer_falls_back_to_size(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_node=9))
        fake_pointer = mock.Mock()
        fake_pointer.description = ""
        with mock.patch.object(cosmic, "uinput_touch") as uit, \
                mock.patch.object(cosmic, "_outputs", return_value=[]), \
                mock.patch("uinput_pointer.VirtualPointer",
                           return_value=fake_pointer) as ctor:
            uit.uinput_access_problem.return_value = None
            backend.create_pointer()
        geometry = ctor.call_args[0][0]
        self.assertEqual(geometry(), ((0, 0, 1920, 1080), (0, 0, 1920, 1080)))


class CapabilitiesTest(unittest.TestCase):
    def test_capabilities_report_shape(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_node=9))
        with mock.patch.object(cosmic.shutil, "which", return_value=None), \
                mock.patch.object(cosmic.uinput_touch,
                                  "uinput_access_problem", return_value=None):
            caps = backend.capabilities()
        self.assertEqual(caps["mode"], "B")
        for key in ("wlr_randr", "wf_recorder", "pw_dump", "uinput", "libei"):
            self.assertIn(key, caps)
        self.assertIn("usable", caps["libei"])

    def test_touch_error_mentions_libei(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_node=9))
        with mock.patch.object(cosmic.uinput_touch, "uinput_access_problem",
                               return_value="no permission to use /dev/uinput"):
            with self.assertRaises(RuntimeError) as raised:
                backend.create_touch_surface()
        self.assertIn("libei", str(raised.exception))


class LibeiProbeTest(unittest.TestCase):
    def test_probe_returns_stable_shape(self):
        import libei_input
        status = libei_input.probe(refresh=True)
        for key in ("usable", "library", "library_path", "binding",
                    "endpoint", "reason"):
            self.assertIn(key, status)
        self.assertIsInstance(status["usable"], bool)
        if not status["usable"]:
            self.assertTrue(status["reason"])

    def test_usable_requires_both_library_and_binding(self):
        import libei_input
        with mock.patch.object(libei_input, "_library",
                               return_value=("libei.so.1", "/lib/libei.so.1")), \
                mock.patch.object(libei_input, "_gi_binding",
                                  return_value=None):
            status = libei_input.probe(refresh=True)
        self.assertFalse(status["usable"])
        self.assertIn("binding", status["reason"])

    def test_libei_touch_raises_clearly_without_support(self):
        import libei_input
        with mock.patch.object(libei_input, "probe", return_value={
                "usable": False, "reason": "missing: libei library"}):
            with self.assertRaises(RuntimeError) as raised:
                libei_input.LibeiTouchscreen(1920, 1080)
        self.assertIn("missing: libei library", str(raised.exception))


class StopCaptureTest(unittest.TestCase):
    def test_mode_b_uses_gstreamer_stop_pipeline(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_node=9))
        self.assertEqual(backend.mode, "B")
        proc = mock.Mock()
        proc.poll.return_value = None
        backend.proc = proc
        backend.stream = mock.Mock()
        with mock.patch.object(cosmic.gstreamer, "stop_pipeline") as stop:
            backend.stop_capture()
        stop.assert_called_once_with(proc)
        self.assertIsNone(backend.proc)
        self.assertIsNone(backend.stream)

    def test_stop_is_idempotent(self):
        backend = cosmic.CosmicBackend(make_args(pipewire_node=9))
        with mock.patch.object(cosmic.gstreamer, "stop_pipeline") as stop:
            backend.stop_capture()
            backend.stop_capture()
        stop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
