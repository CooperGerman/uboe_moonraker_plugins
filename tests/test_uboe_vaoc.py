import asyncio
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import types
import unittest
import urllib.error
from enum import IntFlag
from unittest.mock import AsyncMock, Mock, patch


ROOT = pathlib.Path(__file__).resolve().parents[1]
package = types.ModuleType("vaoc_test")
package.__path__ = [str(ROOT)]
components = types.ModuleType("vaoc_test.components")
components.__path__ = [str(ROOT)]
common = types.ModuleType("vaoc_test.common")


class RequestType(IntFlag):
    GET = 1
    POST = 2


common.RequestType = RequestType
sys.modules.update({"vaoc_test": package, "vaoc_test.components": components, "vaoc_test.common": common})
spec = importlib.util.spec_from_file_location("vaoc_test.components.uboe_vaoc", ROOT / "uboe_vaoc.py")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
from vaoc_test.components.uboe_vaoc_archive import ArchiveError


libs = types.ModuleType("vaoc_test.components.uboe_libs")
libs.__path__ = [str(ROOT / "uboe_libs")]
sys.modules["vaoc_test.components.uboe_libs"] = libs
console_spec = importlib.util.spec_from_file_location(
    "vaoc_test.components.uboe_libs.console", ROOT / "uboe_libs" / "console.py"
)
console_lib = importlib.util.module_from_spec(console_spec)
sys.modules[console_spec.name] = console_lib
console_spec.loader.exec_module(console_lib)


DEFAULTS = {
    "max_iterations": 4, "stable_iterations": 2, "tolerance_mm": 0.03,
    "repeatability_mm": None,
    "max_step_mm": 0.5, "max_total_mm": 2, "settle_seconds": 1,
    "pixels_per_mm": 100, "outer_diameter_mm": 4, "pixel_to_xy": "0.01,0,0,0.01",
    "image_width": 960, "image_height": 800, "allow_unverified_motion": False,
    "max_hole_offset_mm": 1.5,
}


def printer_state(active=1):
    return {
        "print_stats": {"state": "standby"},
        "toolhead": {"homed_axes": "xyz"},
        "gcode_move": {"gcode_position": [10, 20, 30, 0]},
        "gcode_macro _VAOC": {"is_started": True, "done": False},
        "gcode_macro RatOS": {"default_toolhead": 0},
        "gcode_macro T0": {"active": active == 0},
        "gcode_macro T1": {"active": active == 1},
        "dual_carriage": {"carriage_1": "PRIMARY" if active == 1 else "INACTIVE"},
        "save_variables": {"variables": {
            "idex_xcontrolpoint": 10, "idex_ycontrolpoint": 20, "idex_zcontrolpoint": 30,
            "idex_xoffset": 1, "idex_yoffset": 2, "nozzle_sizes": [0.4, 0.4],
        }},
    }


class FakeConfig:
    error = ValueError

    def __init__(self, data_path, values=None):
        self.values = values or {}
        self.server = Mock()
        self.server.get_app_args.return_value = {"data_path": str(data_path)}

    def get_server(self):
        return self.server

    def get(self, name, default=None):
        return self.values.get(name, default)

    getboolean = get
    getint = get
    getfloat = get


class SettingsTests(unittest.TestCase):
    def test_camera_center_correction_maps_and_limits_machine_motion(self):
        options = module.parse_settings(DEFAULTS, {})
        self.assertEqual(module.camera_center_correction([490, 400], options), (-0.1, 0.0))
        options["pixel_to_xy"] = [0, -0.01, 0.01, 0]
        x, y = module.camera_center_correction([480, 500], options)
        self.assertAlmostEqual(x, 0.5)
        self.assertAlmostEqual(y, 0)
        with self.assertRaisesRegex(module.AlignmentError, "total motion limit"):
            module.camera_center_correction([480, 700], options)

    def test_full_auto_requires_explicit_motion_permission(self):
        with self.assertRaisesRegex(module.AlignmentError, "requires allow_unverified_motion"):
            module.parse_settings(DEFAULTS, {"full_auto": True})
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        self.assertTrue(options["full_auto"])

    def test_full_auto_rejects_mismatched_or_unverified_hole_size(self):
        result = {"outer": [480, 400, 200], "outer_method": "circle", "edge_support": 0.8,
                  "nozzle_diameter_candidates_mm": [0.39, 0.41]}
        module.validate_full_auto_detection(result, 0.4)
        for invalid in (
                {**result, "nozzle_diameter_candidates_mm": [0.4, 0.6]},
                {**result, "edge_support": 0.3},
                {**result, "outer": None},
                {**result, "outer_method": "saturated_color"},
                {**result, "outer_method": "targeted_circle"},
                {**result, "nozzle_diameter_candidates_mm": [0.4]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(module.DetectionError):
                module.validate_full_auto_detection(invalid, 0.4)

    def test_nozzle_size_mismatch_reports_expected_estimates_and_range(self):
        result = {"outer": [480, 400, 200], "outer_method": "circle", "edge_support": 0.8,
                  "nozzle_diameter_candidates_mm": [0.39, 0.60]}
        with self.assertRaisesRegex(module.DetectionError,
                                    r"configured 0\.4000 mm; estimates 0\.3900 and 0\.6000 mm; "
                                    r"allowed 0\.3200-0\.4800 mm"):
            module.validate_full_auto_detection(result, 0.4)

    def test_reviewable_fallback_still_requires_full_auto_geometry_and_hole_checks(self):
        result = {"outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.8,
                  "nozzle_diameter_candidates_mm": [0.39, 0.41]}
        module.validate_full_auto_detection(result, 0.4, allow_reviewable_fallback=True)
        for invalid in (
                {**result, "outer_method": "unknown"},
                {**result, "outer": None},
                {**result, "edge_support": 0.3},
                {**result, "nozzle_diameter_candidates_mm": [0.4, 0.6]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(module.DetectionError):
                module.validate_full_auto_detection(invalid, 0.4, allow_reviewable_fallback=True)

    def test_jog_macro_runs_guard_before_followup_macro(self):
        from jinja2 import Environment

        config = (ROOT / "config" / "uboe_vaoc.cfg").read_text()
        heading = "[gcode_macro UBOE_AUTO_VAOC_CALIBRATION_JOG]"
        self.assertEqual(config.count(heading), 1)
        section = config.split(heading, 1)[1].split("\n[gcode_macro ", 1)[0]
        template = section.split("gcode:", 1)[1]
        environment = Environment('{%', '%}', '{', '}')
        params = dict(X=0.5, Y=0, EXPECTED_X=10, EXPECTED_Y=20,
                      CONTROL_X=10, CONTROL_Y=20, CONTROL_Z=30, OFFSET_X=1, OFFSET_Y=2)
        for action, followup in (("capture_calibration", "UBOE_AUTO_VAOC_CALIBRATION_CAPTURE"),
                                 ("confirm_calibration_return", "UBOE_AUTO_VAOC_CALIBRATION_RETURN")):
            calls = []
            rendered = environment.from_string(template).render(
                params={**params, "NEXT_ACTION": action},
                action_call_remote_method=lambda *args, **kwargs: calls.append((args, kwargs)),
            )
            commands = [line.strip().split()[0] for line in rendered.splitlines() if line.strip()]
            self.assertEqual(commands, ["_UBOE_VAOC_GUARDED_CALIBRATION_JOG", followup])
            self.assertEqual(calls, [])

    def test_vaoc_lighting_preserves_existing_white_effect_states(self):
        from jinja2 import Environment

        config = (ROOT / "config" / "uboe_vaoc.cfg").read_text()
        section = config.split("[gcode_macro _UBOE_VAOC_LIGHTS]", 1)[1].split("\n[gcode_macro ", 1)[0]
        template = Environment('{%', '%}', '{', '}').from_string(section.split("gcode:", 1)[1])
        state = {"active": False, "sbl_logo": False, "sbr_logo": False,
                 "sbl_nozzle": False, "sbr_nozzle": False,
                 "sbl_rainbow": False, "sbr_rainbow": False}
        printer = {"gcode_macro _UBOE_VAOC_LIGHTS": state}
        for side in ("sbl", "sbr"):
            for part in ("logo", "nozzle"):
                printer[f"led_effect {side}_set_{part}_leds"] = {"enabled": side == "sbl"}
            printer[f"led_effect {side}_rainbow"] = {"enabled": side == "sbl"}
        start = template.render(printer=printer, params={"ENABLE": 1})
        self.assertIn("VARIABLE=sbl_logo VALUE=1", start)
        self.assertIn("VARIABLE=sbr_nozzle VALUE=0", start)
        self.assertIn("SET_LED_EFFECT EFFECT=sbr_set_nozzle_leds", start)
        self.assertIn("VARIABLE=sbl_rainbow VALUE=1", start)
        self.assertIn("SET_LED_EFFECT EFFECT=sbl_rainbow STOP=1", start)
        self.assertNotIn("STOP_LED_EFFECTS", start)
        state.update(active=True, sbl_logo=True, sbl_nozzle=True, sbl_rainbow=True)
        stop = template.render(printer=printer, params={"ENABLE": 0})
        self.assertIn("SET_LED_EFFECT EFFECT=sbr_set_nozzle_leds STOP=1", stop)
        self.assertNotIn("SET_LED_EFFECT EFFECT=sbl_set_nozzle_leds STOP=1", stop)
        self.assertIn("SET_LED_EFFECT EFFECT=sbl_rainbow\n", stop)
        self.assertIn("SET_LED_EFFECT EFFECT=sbr_rainbow STOP=1", stop)
        self.assertNotIn("STOP_LED_EFFECTS", stop)

        again = template.render(printer=printer, params={"ENABLE": 1})
        self.assertNotIn("SET_GCODE_VARIABLE", again)
        self.assertIn("SET_LED_EFFECT EFFECT=sbr_set_logo_leds", again)

        missing = template.render(printer={"gcode_macro _UBOE_VAOC_LIGHTS": state}, params={"ENABLE": 1})
        self.assertIn("white LED effects are not configured", missing)
        self.assertNotIn("SET_LED_EFFECT", missing)

    def test_vaoc_lighting_hooks_follow_guarded_session_and_tool_operations(self):
        config = (ROOT / "config" / "uboe_vaoc.cfg").read_text()

        def commands(name):
            section = config.split(f"[gcode_macro {name}]", 1)[1].split("\n[gcode_macro ", 1)[0]
            return section.split("gcode:", 1)[1]

        self.assertLess(commands("_UBOE_VAOC_SESSION_START").index("UBOE_VAOC_START"),
                        commands("_UBOE_VAOC_SESSION_START").index("_UBOE_VAOC_LIGHTS ENABLE=1"))
        self.assertLess(commands("_UBOE_VAOC_GUARDED_START").index("_VAOC_START"),
                        commands("_UBOE_VAOC_GUARDED_START").index("_UBOE_VAOC_LIGHTS ENABLE=1"))
        load = commands("_UBOE_VAOC_GUARDED_LOAD")
        self.assertLess(load.index("_UBOE_VAOC_LIGHTS ENABLE=1"), load.index("_VAOC_LOAD_TOOL"))
        self.assertGreater(load.rindex("_UBOE_VAOC_LIGHTS ENABLE=1"), load.index("_VAOC_LOAD_TOOL"))
        for name, end in (("_UBOE_VAOC_SESSION_END", "UBOE_VAOC_END"),
                          ("_UBOE_VAOC_GUARDED_END", "_VAOC_END")):
            self.assertLess(commands(name).index(end), commands(name).index("_UBOE_VAOC_LIGHTS ENABLE=0"))

    def test_solve_pixel_to_xy_calculates_inverse_pixel_columns(self):
        matrix = module.solve_pixel_to_xy(
            [100, 200], [120, 200], [100, 220], [10, 20], [10.5, 20], [10, 20.5]
        )
        self.assertAlmostEqual(matrix[0], 0.025)
        self.assertAlmostEqual(matrix[1], 0)
        self.assertAlmostEqual(matrix[2], 0)
        self.assertAlmostEqual(matrix[3], 0.025)

    def test_solve_pixel_to_xy_rejects_singular_samples(self):
        with self.assertRaisesRegex(module.AlignmentError, "nearly parallel"):
            module.solve_pixel_to_xy(
                [100, 200], [100, 200], [100, 200], [10, 20], [10.5, 20], [10, 20.5]
            )

    def test_snapshot_archive_defaults_to_local(self):
        component = module.UboeVaoc(FakeConfig("/printer_data"))
        self.assertEqual(component.archive.backend, "local")
        self.assertEqual(component.archive.directory, pathlib.Path("/printer_data/uboe_vaoc_snapshots"))
        self.assertIsNone(component.archive.credentials)

    def test_legacy_nextcloud_credentials_keep_nextcloud_enabled(self):
        config = FakeConfig("/printer_data", {
            "snapshot_archive_enabled": True,
            "snapshot_archive_credentials": "/private/nextcloud.json",
        })
        with self.assertLogs(level="INFO"):
            component = module.UboeVaoc(config)
        self.assertEqual(component.archive.backend, "nextcloud")
        self.assertEqual(component.archive.credentials, pathlib.Path("/private/nextcloud.json"))

    def test_explicit_nextcloud_backend(self):
        config = FakeConfig("/printer_data", {
            "snapshot_archive_backend": "nextcloud",
            "snapshot_archive_credentials": "/private/nextcloud.json",
        })
        component = module.UboeVaoc(config)
        self.assertEqual(component.archive.backend, "nextcloud")
        self.assertEqual(component.archive.credentials, pathlib.Path("/private/nextcloud.json"))

    def test_local_override_and_disabled_archiving(self):
        config = FakeConfig("/printer_data", {
            "snapshot_archive_backend": "local",
            "snapshot_archive_credentials": "/private/nextcloud.json",
        })
        archive = module.UboeVaoc(config).archive
        self.assertEqual(archive.backend, "local")
        self.assertIsNone(archive.credentials)
        self.assertIsNone(module.UboeVaoc(FakeConfig("/printer_data", {
            "snapshot_archive_enabled": False,
        })).archive)

    def test_invalid_archive_configuration_is_rejected(self):
        for values in ({"snapshot_archive_backend": "invalid"},
                       {"snapshot_archive_backend": "nextcloud"},
                       {"snapshot_archive_credentials": ""}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                module.UboeVaoc(FakeConfig("/printer_data", values))

    def test_invalid_prompt_mode_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "prompt_mode"):
            module.UboeVaoc(FakeConfig("/printer_data", {"prompt_mode": "sometimes"}))

    def test_overrides_and_invalid_safety_values(self):
        opts = module.parse_settings(DEFAULTS, {"tolerance_mm": "0.02", "stable_iterations": "3"})
        self.assertEqual(opts["tolerance_mm"], 0.02)
        self.assertEqual(opts["repeatability_mm"], 0.01)
        self.assertEqual(opts["stable_iterations"], 3)
        for overrides in ({"max_step_mm": 2}, {"pixel_to_xy": "1,0,0,0"},
                          {"tolerance_mm": "nan"}, {"stable_iterations": 5},
                          {"repeatability_mm": "nan"}, {"repeatability_mm": 0.04},
                          {"repeatability_mm": 0},
                          {"allow_unverified_motion": "perhaps"}, {"unknown": 1}):
            with self.subTest(overrides=overrides), self.assertRaises((module.AlignmentError, ValueError)):
                module.parse_settings(DEFAULTS, overrides)

    def test_explicit_repeatability_is_independent_and_strict(self):
        opts = module.parse_settings(DEFAULTS, {"repeatability_mm": 0.02})
        self.assertEqual(opts["tolerance_mm"], 0.03)
        captures = [("a", {"center": [0, 0]}), ("b", {"center": [1.9, 0]})]
        module.select_representative(captures, opts)
        captures[1][1]["center"] = [2, 0]
        with self.assertRaisesRegex(module.DetectionError, "not repeatable"):
            module.select_representative(captures, opts)

    def test_repeatability_failure_reports_maximum_spread_and_limit(self):
        options = module.parse_settings(DEFAULTS, {"repeatability_mm": 0.015})
        captures = [("a", {"center": [0, 0]}), ("b", {"center": [2, 0]}),
                    ("c", {"center": [4, 0]})]
        with self.assertRaisesRegex(module.DetectionError, r"maximum spread 0\.0400 mm; limit 0\.0150 mm"):
            module.select_representative(captures, options)


class ArchiveTests(unittest.TestCase):
    def test_complete_partial_record_is_recovered_and_incomplete_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            archive = module.SnapshotArchive(root / "spool", root / "credentials.json")
            archive._store(b"snapshot", {"tool": "T0"})
            record = archive._pending_records()[0]
            record.rename(record.parent / f".{record.name}.partial")
            (record.parent / f".{'a' * 32}.partial").mkdir()
            self.assertEqual(archive._recover_partial_records(), 1)
            self.assertEqual(len(archive._pending_records()), 1)

    def test_interrupted_upload_is_retried_and_verified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({
                "share_url": "https://example.test/s/exampletoken",
                "share_password": "",
            }))
            credentials.chmod(0o600)
            archive = module.SnapshotArchive(root / "spool", credentials)
            archive._store(b"\xff\xd8\xfftest", {"tool": "T0"})
            records = archive._pending_records()
            remote = {}
            fail_once = True

            def open_request(request, timeout):
                nonlocal fail_once
                name = request.full_url.rsplit("/", 1)[-1]
                if request.get_method() == "PUT":
                    if name in remote:
                        raise urllib.error.HTTPError(request.full_url, 412, "", {}, None)
                    if name.endswith(".json") and fail_once:
                        fail_once = False
                        raise urllib.error.HTTPError(request.full_url, 503, "", {}, None)
                    remote[name] = request.data
                    return io.BytesIO()
                return io.BytesIO(remote[name])

            opener = Mock()
            opener.open.side_effect = open_request
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaises(urllib.error.HTTPError):
                    archive._sync(records)
                self.assertEqual(len(archive._pending_records()), 1)
                archive._sync(archive._pending_records())
            self.assertEqual(archive._pending_records(), [])
            self.assertEqual(len(remote), 2)
            # Verified uploads are pruned locally by default.
            self.assertEqual(list((root / "spool").iterdir()), [])

    def test_uploaded_records_are_kept_when_pruning_is_disabled(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({
                "share_url": "https://example.test/s/exampletoken",
                "share_password": "",
            }))
            credentials.chmod(0o600)
            archive = module.SnapshotArchive(root / "spool", credentials, prune_uploaded=False)
            archive._store(b"\xff\xd8\xfftest", {"tool": "T0"})
            remote = {}

            def open_request(request, timeout):
                name = request.full_url.rsplit("/", 1)[-1]
                if request.get_method() == "PUT":
                    remote[name] = request.data
                    return io.BytesIO()
                return io.BytesIO(remote[name])

            opener = Mock()
            opener.open.side_effect = open_request
            with patch("urllib.request.build_opener", return_value=opener):
                archive._sync(archive._pending_records())
            self.assertEqual(archive._pending_records(), [])
            kept = list((root / "spool").iterdir())
            self.assertEqual(len(kept), 1)
            self.assertTrue((kept[0] / "uploaded").exists())

    def test_insecure_credentials_do_not_upload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            credentials = root / "credentials.json"
            credentials.write_text("{}")
            credentials.chmod(0o644)
            archive = module.SnapshotArchive(root / "spool", credentials)
            archive._store(b"snapshot", {"tool": "T1"})
            with self.assertRaisesRegex(ArchiveError, "private regular file"):
                archive._sync(archive._pending_records())
            self.assertEqual(len(archive._pending_records()), 1)


class ArchiveWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_archive_saves_without_network_or_upload_queue(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = module.SnapshotArchive(pathlib.Path(temporary) / "spool")
            with patch("urllib.request.build_opener") as opener:
                await archive.start()
                try:
                    await archive.store(b"\xff\xd8\xfftest", {"tool": "T0"})
                    records = archive._pending_records()
                    self.assertEqual(len(records), 1)
                    self.assertEqual((records[0] / "image.jpg").read_bytes(), b"\xff\xd8\xfftest")
                    self.assertEqual(json.loads((records[0] / "record.json").read_text())["tool"], "T0")
                    self.assertEqual(archive.pending, 0)
                    self.assertIsNone(archive.task)
                    opener.assert_not_called()
                finally:
                    await archive.close()

    async def test_switching_from_local_uploads_existing_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            directory = root / "spool"
            local = module.SnapshotArchive(directory)
            await local.start()
            await local.store(b"\xff\xd8\xfftest", {"tool": "T0"})
            await local.close()

            credentials = root / "credentials.json"
            credentials.write_text(json.dumps({"share_url": "https://example.test/s/exampletoken"}))
            credentials.chmod(0o600)
            remote = {}

            def open_request(request, timeout):
                name = request.full_url.rsplit("/", 1)[-1]
                if request.get_method() == "PUT":
                    remote[name] = request.data
                    return io.BytesIO()
                return io.BytesIO(remote[name])

            opener = Mock()
            opener.open.side_effect = open_request
            archive = module.SnapshotArchive(directory, credentials)
            with patch("urllib.request.build_opener", return_value=opener):
                await archive.start()
                try:
                    for _ in range(1000):
                        if len(remote) == 2 and not archive._pending_records():
                            break
                        await asyncio.sleep(0.001)
                    self.assertEqual(len(remote), 2)
                    self.assertEqual(archive._pending_records(), [])
                    self.assertIsNone(archive.error)
                finally:
                    await archive.close()

    async def test_unexpected_worker_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            archive = module.SnapshotArchive(root / "spool", root / "credentials.json")
            with patch.object(archive, "_run", side_effect=RuntimeError("unexpected")):
                await archive.start()
                for _ in range(1000):
                    if archive.error:
                        break
                    await asyncio.sleep(0.001)
                self.assertEqual(archive.error, "Snapshot uploader stopped unexpectedly")

    async def test_failed_upload_is_reported_and_retried(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            archive = module.SnapshotArchive(root / "spool", root / "credentials.json")
            archive._store(b"snapshot", {"tool": "T0"})
            calls = 0

            def sync(records):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("network unavailable")
                for record in records:
                    (record / "uploaded").write_text("verified")

            with patch.object(archive, "_sync", side_effect=sync):
                await archive.start()
                try:
                    for _ in range(1000):
                        if archive.error:
                            break
                        await asyncio.sleep(0.001)
                    self.assertIsNotNone(archive.error)
                    self.assertEqual(archive.pending, 1)
                    archive.wake.set()
                    for _ in range(1000):
                        if calls >= 2 and archive.error is None:
                            break
                        await asyncio.sleep(0.001)
                    self.assertIsNone(archive.error)
                    self.assertEqual(archive.pending, 0)
                finally:
                    await archive.close()


class AlignmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.component = module.UboeVaoc.__new__(module.UboeVaoc)
        self.component.server = Mock()
        self.component.server.error = lambda message, code=400: RuntimeError(message)
        self.component.klippy = Mock()
        self.component.klippy.run_gcode = AsyncMock()
        self.component.database = Mock()
        self.component.database.insert_item = AsyncMock()
        self.component.database.update_item = AsyncMock()
        self.component.database.delete_item = AsyncMock()
        self.component.status = {"state": "starting"}
        self.component.review_url = "/server/uboe_vaoc/review"
        self.component.prompt_mode = "auto"
        self.component.snapshot_url = "http://127.0.0.1/snapshot"
        self.component.archive = None
        self.component.original = None
        self.component.task = None
        self.component.session_in_progress = False
        self.component.session_task = None
        self.component.session_status = None
        self.component.decision = asyncio.Queue(maxsize=1)
        self.component.action_pending = False
        self.component.prompt_open = False
        self.component.session_params = {}
        self.component.defaults = DEFAULTS.copy()
        self.component.config_defaults = DEFAULTS.copy()
        self.component.calibration = None
        self.component.query = AsyncMock(return_value=printer_state())
        self.component.check_active = AsyncMock(side_effect=lambda tool: printer_state(tool))
        self.component.vision = AsyncMock(return_value={"preview": "image"})

    async def wait_for(self, state):
        for _ in range(1000):
            if self.component.status["state"] == state:
                return
            await asyncio.sleep(0.001)
        self.fail(f"Expected {state}, got {self.component.status}")

    async def test_configured_ring_diameter_overrides_saved_calibration(self):
        calibration = {"outer_diameter_mm": 12.5, "pixels_per_mm": 120}
        self.component.config_defaults["outer_diameter_mm"] = 10.0
        self.component.defaults["outer_diameter_mm"] = 10.0
        self.component.database.get_item = AsyncMock(side_effect=[None, calibration])
        await self.component.component_init()
        self.assertEqual(self.component.defaults["outer_diameter_mm"], 10.0)
        self.assertEqual(self.component.defaults["pixels_per_mm"], 120)
        self.assertEqual(self.component.calibration, calibration)

    async def test_saved_ring_diameter_used_when_not_configured(self):
        calibration = {"outer_diameter_mm": 12.5}
        self.component.config_defaults["outer_diameter_mm"] = 0
        self.component.defaults["outer_diameter_mm"] = 0
        self.component.database.get_item = AsyncMock(side_effect=[None, calibration])
        await self.component.component_init()
        self.assertEqual(self.component.defaults["outer_diameter_mm"], 12.5)

    async def test_calibration_endpoint_extracts_jog_mm_from_arguments(self):
        self.component.start_calibration = Mock()
        request = Mock()
        request.get_args.return_value = {"jog_mm": "0.5"}
        await self.component.api_calibrate(request)
        self.component.start_calibration.assert_called_once_with("0.5", None)

    async def test_calibration_accepts_four_mm_but_rejects_larger_jogs(self):
        self.component.run_calibration = AsyncMock()
        self.component.start_calibration(3.0, False)
        await self.component.task
        self.component.run_calibration.assert_awaited_once_with(3.0, False)
        with self.assertRaisesRegex(module.AlignmentError, "between 0.1 and 4 mm"):
            self.component.start_calibration(4.001, False)

    async def test_enabled_review_iframe_suppresses_automatic_prompt_but_not_explicit_show(self):
        webcam = types.SimpleNamespace(enabled=True, service="iframe", stream_url="/server/uboe_vaoc/review")
        self.component.server.lookup_component.return_value = types.SimpleNamespace(get_webcams=lambda: {"review": webcam})
        self.component.status = {"state": "intervention", "message": "Review detection"}
        self.component.show_prompt()
        messages = [call.args[1] for call in self.component.server.send_event.call_args_list]
        self.assertTrue(any("Review detection" in message for message in messages))
        self.assertFalse(any("action:prompt_begin" in message for message in messages))
        self.component.server.send_event.reset_mock()
        self.component.remote_show()
        messages = [call.args[1] for call in self.component.server.send_event.call_args_list]
        self.assertTrue(any("action:prompt_begin" in message for message in messages))

    async def test_disabled_or_unrelated_iframes_do_not_hide_prompts(self):
        for webcam in (
            types.SimpleNamespace(enabled=False, service="iframe", stream_url="/server/uboe_vaoc/review"),
            types.SimpleNamespace(enabled=True, service="mjpegstreamer", stream_url="/server/uboe_vaoc/review"),
            types.SimpleNamespace(enabled=True, service="iframe", stream_url="https://other.invalid/server/uboe_vaoc/review"),
        ):
            with self.subTest(webcam=webcam):
                self.component.server.send_event.reset_mock()
                self.component.server.lookup_component.return_value = types.SimpleNamespace(get_webcams=lambda: {"camera": webcam})
                self.component.status = {"state": "intervention", "message": "Review detection"}
                self.component.show_prompt()
                messages = [call.args[1] for call in self.component.server.send_event.call_args_list]
                self.assertTrue(any("action:prompt_begin" in message for message in messages))

    async def test_iframe_decision_does_not_close_an_unopened_prompt(self):
        webcam = types.SimpleNamespace(enabled=True, service="iframe", stream_url="/server/uboe_vaoc/review")
        self.component.server.lookup_component.return_value = types.SimpleNamespace(get_webcams=lambda: {"review": webcam})
        self.component.set_status("intervention", "Review detection")
        await self.component.action("retry")
        responses = [call.args[1] for call in self.component.server.send_event.call_args_list
                     if call.args[0] == "server:gcode_response"]
        self.assertFalse(any("action:prompt_end" in response for response in responses))

    async def test_always_mode_retains_prompts_with_review_iframe(self):
        webcam = types.SimpleNamespace(enabled=True, service="iframe", stream_url="/server/uboe_vaoc/review")
        self.component.server.lookup_component.return_value = types.SimpleNamespace(get_webcams=lambda: {"review": webcam})
        self.component.prompt_mode = "always"
        self.component.set_status("intervention", "Review detection")
        responses = [call.args[1] for call in self.component.server.send_event.call_args_list
                     if call.args[0] == "server:gcode_response"]
        self.assertTrue(any("action:prompt_begin" in response for response in responses))

    async def test_status_reports_detected_review_iframe_and_prompt_mode(self):
        webcam = types.SimpleNamespace(enabled=True, service="iframe", stream_url="/server/uboe_vaoc/review")
        self.component.server.lookup_component.return_value = types.SimpleNamespace(get_webcams=lambda: {"review": webcam})
        status = await self.component.get_status(Mock())
        self.assertTrue(status["review_iframe_configured"])
        self.assertEqual(status["prompt_mode"], "auto")

    async def test_end_session_calls_guarded_macro_when_idle_and_homed(self):
        await self.component.action("session_end")
        await self.component.session_task
        self.component.klippy.run_gcode.assert_awaited_once_with("_UBOE_VAOC_SESSION_END\nM400")
        self.assertFalse(self.component.session_in_progress)

    async def test_start_session_calls_guarded_macro_only_when_closed(self):
        state = printer_state()
        state["gcode_macro _VAOC"]["is_started"] = False
        self.component.query = AsyncMock(return_value=state)
        await self.component.action("session_start")
        await self.component.session_task
        self.component.klippy.run_gcode.assert_awaited_once_with("_UBOE_VAOC_SESSION_START\nM400")
        self.component.klippy.run_gcode.reset_mock()
        state["gcode_macro _VAOC"]["is_started"] = True
        with self.assertRaisesRegex(RuntimeError, "state changed"):
            await self.component.action("session_start")
        self.component.klippy.run_gcode.assert_not_awaited()

    async def test_session_start_returns_before_homing_and_blocks_other_actions(self):
        state = printer_state()
        state["gcode_macro _VAOC"]["is_started"] = False
        self.component.query = AsyncMock(return_value=state)
        gate = asyncio.Event()
        async def run_gcode(command):
            await gate.wait()
        self.component.klippy.run_gcode = AsyncMock(side_effect=run_gcode)
        await asyncio.wait_for(self.component.action("session_start"), 0.5)
        self.assertTrue(self.component.session_in_progress)
        self.assertEqual(self.component.session_status["state"], "starting")
        with self.assertRaisesRegex(RuntimeError, "automation or recovery"):
            await self.component.action("session_start")
        with self.assertRaisesRegex(module.AlignmentError, "session control"):
            self.component.start_calibration(0.5)
        gate.set()
        await self.component.session_task
        self.assertFalse(self.component.session_in_progress)
        self.assertEqual(self.component.session_status["state"], "completed")

    async def test_session_failure_is_reported_after_request_returns(self):
        state = printer_state()
        state["gcode_macro _VAOC"]["is_started"] = False
        self.component.query = AsyncMock(return_value=state)
        self.component.klippy.run_gcode = AsyncMock(side_effect=RuntimeError("Guard rejected start"))
        with self.assertLogs(level="ERROR"):
            await self.component.action("session_start")
            await self.component.session_task
        self.assertEqual(self.component.session_status["state"], "error")
        self.assertIn("Guard rejected start", self.component.session_status["message"])
        self.assertFalse(self.component.session_in_progress)

    async def test_session_preflight_failure_releases_lock(self):
        self.component.query = AsyncMock(side_effect=RuntimeError("Klipper disconnected"))
        with self.assertRaisesRegex(RuntimeError, "Klipper disconnected"):
            await self.component.action("session_start")
        self.assertFalse(self.component.session_in_progress)
        self.assertIsNone(self.component.session_task)

    async def test_end_session_rejects_unhomed_printer(self):
        state = printer_state()
        state["toolhead"]["homed_axes"] = ""
        self.component.query = AsyncMock(return_value=state)
        with self.assertRaisesRegex(RuntimeError, "not homed"):
            await self.component.action("session_end")
        self.component.klippy.run_gcode.assert_not_awaited()

    async def test_session_controls_reject_printing_and_pending_recovery(self):
        state = printer_state()
        state["print_stats"]["state"] = "printing"
        self.component.query = AsyncMock(return_value=state)
        with self.assertRaisesRegex(RuntimeError, "during a print"):
            await self.component.action("session_end")
        self.component.original = {"x": 1, "y": 2}
        with self.assertRaisesRegex(RuntimeError, "recovery"):
            await self.component.action("session_end")
        self.component.klippy.run_gcode.assert_not_awaited()

    async def test_discard_calibration_restores_configured_defaults_without_motion(self):
        self.component.calibration = {
            "pixel_to_xy": [0.01, 0, 0, 0.01],
            "pixels_per_mm": 100,
            "outer_diameter_mm": 12.5,
            "image_width": 3840,
            "image_height": 3104,
        }
        self.component.defaults.update({
            "pixel_to_xy": self.component.calibration["pixel_to_xy"],
            "pixels_per_mm": 100,
            "image_width": 3840,
            "image_height": 3104,
        })
        self.component.status = {"state": "completed_calibration", "message": "saved"}
        await self.component.action("discard_calibration")
        self.component.database.delete_item.assert_awaited_once_with("uboe_vaoc", "calibration")
        self.assertIsNone(self.component.calibration)
        self.assertEqual(self.component.defaults, self.component.config_defaults)
        self.assertEqual(self.component.status["state"], "idle")
        self.assertEqual(self.component.klippy.run_gcode.await_count, 0)

    async def test_calibration_jog_is_bound_to_current_position_and_control_point(self):
        await self.component.run_calibration_jog(0.5, 0)
        command = self.component.klippy.run_gcode.await_args.args[0]
        self.assertIn("EXPECTED_X=10.000000000", command)
        self.assertIn("EXPECTED_Y=20.000000000", command)
        self.assertIn("CONTROL_Z=30.000000000", command)

    async def test_manual_prompt_offers_guarded_jog_and_capture_button(self):
        self.component.status = {
            "state": "awaiting_calibration_x",
            "message": "Jog X",
            "expected_position": [10, 20, 30],
            "control_point": [10, 20, 30],
            "saved_offsets": [1, 2],
            "jog_mm": 0.5,
        }
        self.component.server.send_event = Mock()
        self.component.show_prompt()
        prompt = "\n".join(call.args[1] for call in self.component.server.send_event.call_args_list)
        self.assertIn("Jog X +0.500 mm and capture", prompt)
        self.assertIn("UBOE_AUTO_VAOC_CALIBRATION_JOG X=0.500000 Y=0.000000", prompt)
        self.assertIn("OFFSET_X=1.000000000 OFFSET_Y=2.000000000", prompt)

    async def test_manual_calibration_requires_returns_and_saves_reviewed_result(self):
        self.component.capture_calibration_snapshot = AsyncMock(side_effect=[
            {"center": [500, 400], "machine_xy": [10, 20], "machine_position": [10, 20, 30],
             "control_point": [10, 20, 30], "saved_offsets": [1, 2], "source_image": "a",
             "nozzle_diameter_mm": 0.4, "preview": "origin", "width": 960, "height": 800},
            {"center": [520, 400], "machine_xy": [10.5, 20], "machine_position": [10.5, 20, 30],
             "control_point": [10, 20, 30], "saved_offsets": [1, 2], "source_image": "b",
             "nozzle_diameter_mm": 0.4, "preview": "x", "width": 960, "height": 800},
            {"center": [500, 420], "machine_xy": [10, 20.5], "machine_position": [10, 20.5, 30],
             "control_point": [10, 20, 30], "saved_offsets": [1, 2], "source_image": "c",
             "nozzle_diameter_mm": 0.4, "preview": "y", "width": 960, "height": 800},
        ])
        task = asyncio.create_task(self.component.run_calibration(0.5, False))
        await self.wait_for("awaiting_calibration_reference")
        await self.component.action("capture_calibration")
        await self.wait_for("awaiting_calibration_x")
        await self.component.action("capture_calibration")
        await self.wait_for("awaiting_calibration_return_x")
        await self.component.action("confirm_calibration_return")
        await self.wait_for("awaiting_calibration_y")
        await self.component.action("capture_calibration")
        await self.wait_for("awaiting_calibration_return_y")
        await self.component.action("confirm_calibration_return")
        await self.wait_for("awaiting_calibration_confirmation")
        self.assertEqual(self.component.status["calibration"]["pixel_to_xy"], [0.025, 0.0, 0.0, 0.025])
        self.assertEqual(self.component.status["calibration_images"], {
            "origin": "image", "x": "image", "y": "image",
        })
        await self.component.action("accept_calibration")
        await task
        self.assertEqual(self.component.status["state"], "completed_calibration")
        self.component.database.insert_item.assert_awaited_once_with(
            "uboe_vaoc", "calibration", self.component.calibration
        )
        self.assertEqual(self.component.klippy.run_gcode.await_count, 1)
        self.assertIn("_UBOE_VAOC_GUARDED_LOAD", self.component.klippy.run_gcode.await_args.args[0])

    async def test_stable_measurements_require_confirmation_before_finish(self):
        results = [
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [481, 400], "radius": 20}, printer_state(1)),
        ] * 2
        self.component.capture = AsyncMock(side_effect=results)
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_confirmation")
        self.assertEqual(self.component.status["stable_iterations"], 2)
        self.assertEqual(self.component.status["images"], {"T0": "image", "T1": "image"})
        self.assertFalse(any("CORRECT" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))
        await self.component.action("accept")
        await task
        self.assertEqual(self.component.status["state"], "completed")
        self.component.database.delete_item.assert_awaited_once_with("uboe_vaoc", "pending")
        self.assertFalse(any("GUARDED_END" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))

    async def test_reference_centering_requires_approval_and_journals_control_point(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [490, 400], "radius": 20}, printer_state(0)),
            module.DetectionError("no hole"),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_reference_center")
        self.assertEqual(self.component.status["correction_xy"], [-0.1, 0.0])
        self.assertFalse(any("GUARDED_CENTER_REFERENCE" in call.args[0]
                             for call in self.component.klippy.run_gcode.call_args_list))
        self.component.database.insert_item.assert_awaited_once_with(
            "uboe_vaoc", "pending", {"x": 1.0, "y": 2.0, "control_x": 10.0, "control_y": 20.0}
        )
        await self.component.action("approve")
        await self.wait_for("intervention")
        await self.component.action("abort")
        await task
        commands = [call.args[0] for call in self.component.klippy.run_gcode.call_args_list]
        self.assertTrue(any("GUARDED_CENTER_REFERENCE X=-0.100000" in command for command in commands))
        self.assertTrue(any("GUARDED_RESTORE" in command and "CONTROL_X=10.000000000000" in command
                            and "CONTROL_Y=20.000000000000" in command for command in commands))

    async def test_t0_move_requires_review_of_fresh_capture_before_continuing(self):
        self.component.capture = AsyncMock(side_effect=[
            ("before", {"center": [490, 400], "radius": 20}, printer_state(0)),
            ("after", {"center": [482, 400], "radius": 20}, printer_state(0)),
            module.DetectionError("no hole"),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_reference_center")
        await self.component.action("approve")
        await self.wait_for("awaiting_center_confirmation")
        self.assertEqual(self.component.status["tool"], "T0")
        self.assertEqual(self.component.status["images"], {"T0": "image"})
        self.assertAlmostEqual(self.component.status["center_error_mm"], 0.02)
        self.assertEqual(self.component.vision.await_args.args[0]["image"], "after")
        self.assertEqual(self.component.capture.await_count, 2)
        self.assertFalse(any("GUARDED_LOAD T=1" in call.args[0]
                             for call in self.component.klippy.run_gcode.call_args_list))
        await self.component.action("approve")
        await self.wait_for("intervention")
        await self.component.action("abort")
        await task

    async def test_t0_reload_drift_requires_centering_again(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(1)),
            ("after", {"center": [480, 400], "radius": 20}, printer_state(1)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(0)),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_detection_confirmation")
        await self.component.action("approve")
        await self.wait_for("awaiting_center_confirmation")
        self.assertEqual(self.component.status["tool"], "T1")
        self.assertEqual(self.component.capture.await_args.kwargs["expected_position"], [9.9, 20.0, 30])
        await self.component.action("approve")
        await self.wait_for("awaiting_reference_center")
        self.assertEqual(self.component.status["correction_xy"], [-0.1, 0.0])
        await self.component.action("abort")
        await task
        self.assertEqual(self.component.status["state"], "aborted")

    async def test_t1_reload_drift_requires_centering_again(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(1)),
            ("after", {"center": [480, 400], "radius": 20}, printer_state(1)),
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(1)),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_detection_confirmation")
        await self.component.action("approve")
        await self.wait_for("awaiting_center_confirmation")
        await self.component.action("approve")
        for _ in range(1000):
            if self.component.capture.await_count >= 5 and self.component.status["state"] == "awaiting_detection_confirmation":
                break
            await asyncio.sleep(0.001)
        else:
            self.fail("T1 reload was not checked again")
        self.assertEqual(self.component.status["correction_xy"], [-0.1, 0.0])
        await self.component.action("abort")
        await task
        self.assertEqual(self.component.status["state"], "aborted")

    async def test_t0_recentering_resets_consecutive_stability(self):
        reference = lambda center: ("image", {"center": center, "radius": 20}, printer_state(0))
        secondary = lambda center: ("image", {"center": center, "radius": 20}, printer_state(1))
        self.component.capture = AsyncMock(side_effect=[
            reference([480, 400]), secondary([481, 400]),
            reference([490, 400]),
            reference([480, 400]),
            reference([480, 400]), secondary([481, 400]),
            reference([480, 400]), secondary([481, 400]),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_reference_center")
        await self.component.action("approve")
        await self.wait_for("awaiting_center_confirmation")
        await self.component.action("approve")
        await self.wait_for("awaiting_confirmation")
        self.assertEqual(self.component.capture.await_count, 8)
        self.assertEqual(self.component.status["stable_iterations"], 2)
        await self.component.action("abort")
        await task

    async def test_full_auto_centers_both_tools_but_requires_final_acceptance(self):
        reference = lambda center: ("image", {"center": center, "radius": 20,
                                               "requires_confirmation": True}, printer_state(0))
        secondary = lambda center: ("image", {"center": center, "radius": 20,
                                               "requires_confirmation": True}, printer_state(1))
        self.component.capture = AsyncMock(side_effect=[
            reference([490, 400]),
            reference([480, 400]), secondary([490, 400]),
            reference([480, 400]), secondary([480, 400]),
            reference([480, 400]), secondary([480, 400]),
        ])
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        task = asyncio.create_task(self.component.run("align", options))
        await self.wait_for("awaiting_confirmation")
        commands = [call.args[0] for call in self.component.klippy.run_gcode.call_args_list]
        self.assertTrue(any("GUARDED_CENTER_REFERENCE X=-0.100000" in command for command in commands))
        self.assertTrue(any("GUARDED_CORRECT X=-0.100000" in command for command in commands))
        self.component.database.delete_item.assert_not_awaited()
        await self.component.action("abort")
        await task
        self.assertEqual(self.component.status["state"], "aborted")

    def test_full_auto_rejects_disabled_final_confirmation_without_full_auto(self):
        with self.assertRaisesRegex(module.AlignmentError, "final_confirmation"):
            module.parse_settings(DEFAULTS, {"final_confirmation": False})

    async def test_full_auto_with_final_confirmation_skips_final_prompt(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [480, 400], "radius": 20}, printer_state(1)),
        ] * 3)
        options = module.parse_settings(DEFAULTS, {
            "full_auto": True, "allow_unverified_motion": True, "final_confirmation": False,
        })
        task = asyncio.create_task(self.component.run("align", options))
        await self.wait_for("completed")
        await task
        self.assertNotEqual(self.component.status["state"], "awaiting_confirmation")
        # The result was still reported to the console and review page.
        commands = [call.args[0] for call in self.component.klippy.run_gcode.call_args_list]
        self.assertTrue(any("converged after" in command and "M118" in command
                            for command in commands))
        self.assertTrue(self.component.status.get("images"))

    async def test_full_auto_with_final_confirmation_prompts_by_default(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [480, 400], "radius": 20}, printer_state(1)),
        ] * 3)
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        task = asyncio.create_task(self.component.run("align", options))
        await self.wait_for("awaiting_confirmation")
        self.assertEqual(self.component.status["state"], "awaiting_confirmation")
        await self.component.action("accept")
        await task
        self.assertEqual(self.component.status["state"], "completed")

    async def test_full_auto_retries_detection_failures_then_breaks_to_intervention(self):
        good = ("image", {"center": [480, 400], "radius": 20,
                          "requires_confirmation": True}, printer_state(0))
        failure = module.DetectionError("T0: No sufficiently clear partial nozzle hole found")
        self.component.capture = AsyncMock(side_effect=[
            failure, failure, failure, failure,
        ])
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        task = asyncio.create_task(self.component.run("align", options))
        await self.wait_for("intervention")
        self.assertIn("exhausted its 3 automatic retries", self.component.status["message"])
        self.assertEqual(self.component.capture.await_count, 4)
        events = [str(call.args) for call in self.component.server.send_event.call_args_list]
        self.assertTrue(any("Retrying automatically (3/3)" in event for event in events))
        # Intervention is recoverable: aborting restores the journaled offsets.
        await self.component.action("abort")
        await task
        self.assertEqual(self.component.status["state"], "aborted")
        self.assertIsNone(self.component.original)
        self.assertTrue(any("GUARDED_RESTORE" in call.args[0]
                            for call in self.component.klippy.run_gcode.call_args_list))

    async def test_full_auto_detection_failure_budget_resets_after_success(self):
        good_t0 = ("image", {"center": [480, 400], "radius": 20,
                             "requires_confirmation": True}, printer_state(0))
        good_t1 = ("image", {"center": [480, 400], "radius": 20,
                             "requires_confirmation": True}, printer_state(1))
        failure = module.DetectionError("T0: detection failed")
        # Failures interleaved with successes should never exhaust the budget.
        self.component.capture = AsyncMock(side_effect=[
            failure, good_t0, good_t1,
            failure, good_t0, good_t1,
            failure, good_t0, good_t1,
            failure, good_t0, good_t1,
        ])
        options = module.parse_settings(DEFAULTS, {
            "full_auto": True, "allow_unverified_motion": True,
            "max_iterations": 3, "stable_iterations": 3,
        })
        task = asyncio.create_task(self.component.run("align", options))
        # Iterate to convergence; run() ends with awaiting_confirmation.
        await self.wait_for("awaiting_confirmation")
        await self.component.action("abort")
        await task
        self.assertNotEqual(self.component.status["state"], "intervention")

    async def test_correction_is_reviewed_and_abort_restores_offsets(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(1)),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_detection_confirmation")
        self.assertFalse(any("CORRECT" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))
        await self.component.action("abort")
        await task
        self.assertEqual(self.component.status["state"], "aborted")
        self.assertTrue(any("GUARDED_RESTORE" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))
        self.assertFalse(any("GUARDED_END" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))

    async def test_manual_mode_approves_t1_move_even_with_motion_permission(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(1)),
        ])
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        task = asyncio.create_task(self.component.run("align", options))
        await self.wait_for("awaiting_detection_confirmation")
        self.assertFalse(any("GUARDED_CORRECT" in call.args[0]
                             for call in self.component.klippy.run_gcode.call_args_list))
        await self.component.action("abort")
        await task

    async def test_post_move_review_rejects_position_changes(self):
        self.component.capture = AsyncMock(side_effect=[
            ("before", {"center": [490, 400], "radius": 20}, printer_state(0)),
            ("after", {"center": [480, 400], "radius": 20}, printer_state(0)),
        ])
        changed = printer_state(0)
        changed["gcode_move"]["gcode_position"][0] += 1
        self.component.check_active = AsyncMock(side_effect=[printer_state(0), changed])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_reference_center")
        await self.component.action("approve")
        await self.wait_for("awaiting_center_confirmation")
        with self.assertLogs(level="ERROR"):
            await self.component.action("approve")
            await task
        self.assertEqual(self.component.status["state"], "error")
        self.assertIn("changed during post-move review", self.component.status["message"])
        self.assertTrue(any("GUARDED_RESTORE" in call.args[0]
                            for call in self.component.klippy.run_gcode.call_args_list))

    async def test_post_move_retry_recaptures_without_motion(self):
        self.component.capture = AsyncMock(side_effect=[
            ("first", {"center": [480, 400]}, printer_state(1)),
            ("second", {"center": [481, 400]}, printer_state(1)),
        ])
        task = asyncio.create_task(self.component.review_centered_position(
            1, module.parse_settings(DEFAULTS, {}), [9.9, 20, 30]))
        await self.wait_for("awaiting_center_confirmation")
        await self.component.action("retry")
        for _ in range(1000):
            if self.component.capture.await_count == 2 and self.component.status["state"] == "awaiting_center_confirmation":
                break
            await asyncio.sleep(0.001)
        else:
            self.fail("Post-move image was not recaptured")
        self.assertEqual(self.component.vision.await_args.args[0]["image"], "second")
        self.component.klippy.run_gcode.assert_not_awaited()
        await self.component.action("approve")
        await task

    async def test_detection_failure_does_not_move_and_can_abort(self):
        self.component.capture = AsyncMock(side_effect=module.DetectionError("no hole"))
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("intervention")
        await self.component.action("abort")
        await task
        self.assertEqual(self.component.status["state"], "aborted")
        self.assertFalse(self.component.action_pending)
        self.assertFalse(any("CORRECT" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))
        await self.component.action("session_end")
        await self.component.session_task
        self.assertTrue(any("_UBOE_VAOC_SESSION_END" in call.args[0]
                    for call in self.component.klippy.run_gcode.call_args_list))

    async def test_failed_abort_restoration_still_blocks_session_exit(self):
        self.component.capture = AsyncMock(side_effect=module.DetectionError("no hole"))
        self.component.restore = AsyncMock(side_effect=RuntimeError("Restore failed"))
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("intervention")
        with self.assertLogs(level="ERROR"):
            await self.component.action("abort")
            await task
        self.assertEqual(self.component.status["state"], "recovery")
        self.assertFalse(self.component.action_pending)
        self.assertIsNotNone(self.component.original)
        with self.assertRaisesRegex(RuntimeError, "recovery"):
            await self.component.action("session_end")

    async def test_archive_failure_restores_offsets(self):
        self.component.capture = AsyncMock(side_effect=OSError("disk full"))
        await self.component.run("align", module.parse_settings(DEFAULTS, {}))
        self.assertEqual(self.component.status["state"], "error")
        self.assertTrue(any("GUARDED_RESTORE" in call.args[0]
                            for call in self.component.klippy.run_gcode.call_args_list))
        self.assertFalse(any("GUARDED_CORRECT" in call.args[0]
                             for call in self.component.klippy.run_gcode.call_args_list))

    async def test_capture_rejects_nonrepeatable_nozzle_centers(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(side_effect=[
            {"center": [480, 400], "width": 960, "height": 800, "preview": "first"},
            {"center": [482, 400], "width": 960, "height": 800, "preview": "second"},
            {"center": [480, 400], "width": 960, "height": 800, "preview": "third"},
        ])
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.DetectionError, "not repeatable"):
                await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        self.assertEqual(http.fetch.await_count, 3)
        self.assertEqual(self.component.status["images"], {"T0": "third"})

    async def test_full_auto_capture_stops_on_detected_size_mismatch(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800,
            "preview": "image", "outer": [480, 400, 200], "outer_method": "circle", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.6, 0.6],
        })
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.DetectionError, r"T0:.*configured 0\.4000 mm; estimates 0\.6000 and 0\.6000 mm"):
                await self.component.capture(0, options)
        self.assertEqual(self.component.status["images"], {"T0": "image"})
        self.assertFalse(any("CORRECT" in call.args[0] or "CENTER_REFERENCE" in call.args[0]
                             for call in self.component.klippy.run_gcode.call_args_list))

    async def test_fallback_snapshot_requires_approval_when_not_full_auto(self):
        response = Mock(body=b"snapshot")
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        })
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", side_effect=fast_sleep):
            task = asyncio.create_task(self.component.capture(0, options))
            for sample in range(1, 4):
                for _ in range(1000):
                    if (self.component.status["state"] == "awaiting_fallback_confirmation"
                            and http.fetch.await_count == sample):
                        break
                    await real_sleep(0)
                else:
                    self.fail(f"Fallback snapshot {sample} was not presented for approval")
                self.assertEqual(self.component.status["images"], {"T0": "image"})
                self.assertIn(f"snapshot {sample} of 3", self.component.status["message"])
                self.assertFalse(task.done())
                await self.component.action("approve")
            await task
        self.assertEqual(http.fetch.await_count, 3)
        self.assertFalse(any("CORRECT" in call.args[0] or "CENTER_REFERENCE" in call.args[0]
                             for call in self.component.klippy.run_gcode.call_args_list))

    async def test_full_auto_accepts_fallback_detections_without_pausing(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "saturated_color", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        })
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            _, result, _ = await self.component.capture(0, options)
        self.assertEqual(result["center"], [480, 400])
        self.assertNotEqual(self.component.status["state"], "awaiting_fallback_confirmation")
        self.assertEqual(http.fetch.await_count, 3)
        self.assertIn("accepted automatically", self.component.status["message"])

    async def test_full_auto_rejected_fallback_recaptures_before_escalating(self):
        """A fallback failing full-auto validation is recaptured up to
        FULL_AUTO_FALLBACK_RETRIES times; only then it escalates."""
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        bad = {
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "saturated_color",
            "edge_support": 0.3,  # below full-auto threshold -> rejected
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        }
        good = {**bad, "edge_support": 0.9}
        self.component.vision = AsyncMock(side_effect=[bad, bad, good, good, good, good])
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            _, result, _ = await self.component.capture(0, options)
        self.assertEqual(result["center"], [480, 400])
        self.assertNotEqual(self.component.status["state"], "awaiting_fallback_confirmation")
        self.assertEqual(self.component.current_run_stats()["auto_retries"], 2)
        self.assertIn("accepted automatically", self.component.status["message"])

    async def test_full_auto_sustained_fallback_rejection_raises_detection_error(self):
        """After the retry budget, an invalid fallback escalates to a
        DetectionError (which feeds the run-level retry budget)."""
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        bad = {
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "saturated_color",
            "edge_support": 0.3,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        }
        self.component.vision = AsyncMock(side_effect=[bad] * 12)
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.DetectionError, "Fallback validation failed"):
                await self.component.capture(0, options)

    async def test_fallback_retry_recaptures_without_moving(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        fallback = {
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        }
        standard = {**fallback, "outer_method": "circle"}
        self.component.vision = AsyncMock(side_effect=[fallback, fallback, standard, standard])
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", side_effect=fast_sleep):
            task = asyncio.create_task(self.component.capture(0, options))
            await self.wait_for("awaiting_fallback_confirmation")
            await self.component.action("retry")
            for _ in range(1000):
                if self.component.status["state"] == "awaiting_fallback_confirmation" and http.fetch.await_count == 2:
                    break
                await real_sleep(0)
            else:
                self.fail("Fallback snapshot was not recaptured")
            self.assertIn("snapshot 1 of 3", self.component.status["message"])
            self.assertEqual(self.component.klippy.run_gcode.await_count, 1)
            self.assertEqual(self.component.klippy.run_gcode.await_args.args[0], "M400")
            await self.component.action("approve")
            await task
        self.assertEqual(http.fetch.await_count, 4)

    async def test_fallback_approval_rejects_position_changes(self):
        moved = False

        def active(tool):
            state = printer_state(tool)
            if moved:
                state["gcode_move"]["gcode_position"][0] += 1
            return state

        self.component.check_active = AsyncMock(side_effect=active)
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        })
        http = Mock(fetch=AsyncMock(return_value=Mock(body=b"snapshot")))
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", side_effect=fast_sleep):
            task = asyncio.create_task(self.component.capture(0, options))
            await self.wait_for("awaiting_fallback_confirmation")
            moved = True
            await self.component.action("approve")
            with self.assertRaisesRegex(module.AlignmentError, "changed during fallback review"):
                await task
        self.assertEqual(http.fetch.await_count, 1)

    async def test_fallback_approval_does_not_override_repeatability(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        fallback = {
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        }
        self.component.vision = AsyncMock(side_effect=[
            fallback, {**fallback, "center": [482, 400]}, fallback,
        ])
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", side_effect=fast_sleep):
            task = asyncio.create_task(self.component.capture(0, options))
            for sample in range(1, 4):
                for _ in range(1000):
                    if (self.component.status["state"] == "awaiting_fallback_confirmation"
                            and http.fetch.await_count == sample):
                        break
                    await real_sleep(0)
                else:
                    self.fail(f"Fallback snapshot {sample} was not presented for approval")
                await self.component.action("approve")
            with self.assertRaisesRegex(module.DetectionError, "not repeatable"):
                await task

    async def test_fallback_cannot_bypass_full_auto_hole_checks(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.3,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        })
        options = module.parse_settings(DEFAULTS, {"full_auto": True, "allow_unverified_motion": True})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.DetectionError, "insufficient edge support"):
                await self.component.capture(0, options)
        self.assertNotEqual(self.component.status["state"], "awaiting_fallback_confirmation")
        # The invalid fallback is recaptured up to FULL_AUTO_FALLBACK_RETRIES
        # times before the validation failure escalates.
        self.assertEqual(http.fetch.await_count, module.FULL_AUTO_FALLBACK_RETRIES)

    async def test_fallback_review_can_abort_before_further_captures(self):
        http = Mock(fetch=AsyncMock(return_value=Mock(body=b"snapshot")))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        })
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", side_effect=fast_sleep):
            task = asyncio.create_task(self.component.capture(0, options))
            await self.wait_for("awaiting_fallback_confirmation")
            await self.component.action("abort")
            with self.assertRaises(module.AbortRequested):
                await task
        self.assertEqual(http.fetch.await_count, 1)

    async def test_aborting_fallback_review_restores_run_journal(self):
        http = Mock(fetch=AsyncMock(return_value=Mock(body=b"snapshot")))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800, "preview": "image",
            "outer": [480, 400, 200], "outer_method": "targeted_circle", "edge_support": 0.8,
            "nozzle_diameter_candidates_mm": [0.39, 0.41],
        })
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", side_effect=fast_sleep):
            task = asyncio.create_task(self.component.run("align", options))
            await self.wait_for("awaiting_fallback_confirmation")
            await self.component.action("abort")
            await task
        self.assertEqual(self.component.status["state"], "aborted")
        self.assertIsNone(self.component.original)
        self.assertTrue(any("GUARDED_RESTORE" in call.args[0]
                            for call in self.component.klippy.run_gcode.call_args_list))
        self.assertFalse(any("GUARDED_CORRECT" in call.args[0] or "GUARDED_CENTER_REFERENCE" in call.args[0]
                             for call in self.component.klippy.run_gcode.call_args_list))

    async def test_capture_keeps_a_real_frame_and_propagates_review(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(side_effect=[
            {"center": [480, 400], "width": 960, "height": 800},
            {"center": [481, 400], "width": 960, "height": 800, "requires_confirmation": True},
            {"center": [481, 400], "width": 960, "height": 800},
        ])
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            _, result, _ = await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        self.assertEqual(result["center"], [481, 400])
        self.assertTrue(result["requires_confirmation"])

    async def test_missing_ring_recaptures_twice_without_motion(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        missing = {"error": "No outer ring", "error_code": "outer_not_found", "preview": "image"}
        found = {"center": [480, 400], "width": 960, "height": 800}
        self.component.vision = AsyncMock(side_effect=[missing, missing, found, found, found])
        self.component.archive = Mock(store=AsyncMock())
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        self.assertEqual(http.fetch.await_count, 5)
        self.assertEqual(self.component.klippy.run_gcode.await_count, 1)
        self.assertEqual(self.component.klippy.run_gcode.await_args.args[0], "M400")
        metadata = [call.args[1] for call in self.component.archive.store.await_args_list]
        self.assertEqual([item["sample"] for item in metadata], [1, 1, 1, 2, 3])
        self.assertEqual([item["capture_attempt"] for item in metadata], [1, 2, 3, 4, 5])

    async def test_missing_ring_recapture_limit_does_not_apply_to_ambiguity(self):
        http = Mock(fetch=AsyncMock(return_value=Mock(body=b"snapshot")))
        missing = {"error": "No outer ring", "error_code": "outer_not_found", "preview": "image"}
        options = module.parse_settings(DEFAULTS, {})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            self.component.vision = AsyncMock(return_value=missing)
            with self.assertRaisesRegex(module.DetectionError, "No outer ring"):
                await self.component.capture(0, options)
            self.assertEqual(http.fetch.await_count, 4)
            http.fetch.reset_mock()
            self.component.vision = AsyncMock(return_value={"error": "Ambiguous outer circles", "preview": "image"})
            with self.assertRaisesRegex(module.DetectionError, "Ambiguous"):
                await self.component.capture(0, options)
            self.assertEqual(http.fetch.await_count, 1)

    async def test_missing_ring_recapture_does_not_bypass_repeatability(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        missing = {"error": "No outer ring", "error_code": "outer_not_found", "preview": "image"}
        found = {"center": [480, 400], "width": 960, "height": 800, "preview": "image"}
        self.component.vision = AsyncMock(side_effect=[missing, found, {**found, "center": [482, 400]}, found])
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.DetectionError, "not repeatable"):
                await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        self.assertEqual(http.fetch.await_count, 4)

    async def test_missing_ring_recaptures_are_bounded_across_all_samples(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        missing = {"error": "No outer ring", "error_code": "outer_not_found", "preview": "image"}
        found = {"center": [480, 400], "width": 960, "height": 800, "preview": "image"}
        self.component.vision = AsyncMock(side_effect=[missing, found, missing, found, missing, missing])
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.DetectionError, "No outer ring"):
                await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        self.assertEqual(http.fetch.await_count, 6)

    async def test_abort_during_missing_ring_recapture_stops_capture(self):
        http = Mock(fetch=AsyncMock(return_value=Mock(body=b"snapshot")))
        self.component.vision = AsyncMock(return_value={
            "error": "No outer ring", "error_code": "outer_not_found", "preview": "image",
        })

        async def abort_on_recapture(delay):
            if delay == 0.25:
                await self.component.action("abort")

        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", side_effect=abort_on_recapture):
            with self.assertRaises(module.AbortRequested):
                await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        self.assertEqual(http.fetch.await_count, 1)

    async def test_capture_waits_at_least_two_seconds_and_honors_longer_setting(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "width": 960, "height": 800,
        })
        for configured, expected in ((0.2, 2.0), (3.0, 3.0)):
            with self.subTest(configured=configured), \
                    patch.object(module, "AsyncHTTPClient", return_value=http), \
                    patch.object(module.asyncio, "sleep", new_callable=AsyncMock) as sleep:
                options = module.parse_settings(DEFAULTS, {"settle_seconds": configured})
                self.assertEqual(options["settle_seconds"], expected)
                await self.component.capture(0, options)
                sleep.assert_awaited_once_with(expected)

    async def test_calibration_capture_waits_at_least_two_seconds(self):
        response = Mock(body=b"snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.vision = AsyncMock(return_value={"center": [480, 400], "width": 960, "height": 800})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await self.component.capture_calibration_snapshot(0)
            sleep.assert_awaited_once_with(2.0)

    async def test_post_move_capture_requires_exact_expected_position(self):
        moved = printer_state(1)
        moved["gcode_move"]["gcode_position"][0] = 9.9
        self.component.check_active = AsyncMock(return_value=moved)
        self.component.vision = AsyncMock(return_value={"center": [480, 400], "width": 960, "height": 800})
        http = Mock(fetch=AsyncMock(return_value=Mock(body=b"snapshot")))
        options = module.parse_settings(DEFAULTS, {})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.AlignmentError, "expected VAOC position"):
                await self.component.capture(1, options)
            await self.component.capture(1, options, expected_position=[9.9, 20, 30])
            with self.assertRaisesRegex(module.AlignmentError, "expected VAOC position"):
                await self.component.capture(1, options, expected_position=[9.8, 20, 30])

    async def test_failed_detection_still_archives_original_snapshot(self):
        response = Mock(body=b"raw snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.archive = Mock()
        self.component.archive.store = AsyncMock()
        self.component.vision = AsyncMock(return_value={"error": "no hole", "preview": "image"})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(module.DetectionError):
                await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        data, metadata = self.component.archive.store.await_args.args
        self.assertEqual(data, b"raw snapshot")
        self.assertEqual(metadata["tool"], "T0")
        self.assertEqual(metadata["sample"], 1)

    async def test_archive_failure_stops_capture_after_recognition(self):
        response = Mock(body=b"raw snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.archive = Mock()
        self.component.archive.store = AsyncMock(side_effect=OSError("disk full"))
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "radius": 20, "width": 960, "height": 800,
        })
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(OSError, "disk full"):
                await self.component.capture(0, module.parse_settings(DEFAULTS, {}))
        # The annotated snapshot must reach the archive after recognition.
        self.component.vision.assert_awaited_once()
        self.assertEqual(self.component.archive.store.await_count, 1)
        metadata = self.component.archive.store.await_args.args[1]
        self.assertEqual(metadata["vision_operation"], "detect")
        self.assertEqual(metadata["vision_outcome"], "detected")
        self.assertIn("detection", metadata)

    async def test_archive_status_is_exposed(self):
        self.component.archive = types.SimpleNamespace(
            backend="nextcloud", pending=2, error="Snapshot upload pending (HTTP 503)", incomplete=1
        )
        result = await self.component.get_status(None)
        self.assertEqual(result["snapshot_archive"], {
            "backend": "nextcloud", "pending": 2,
            "error": "Snapshot upload pending (HTTP 503)", "incomplete": 1,
        })
        self.assertIn("run_stats", result)
        self.assertEqual(result["run_stats"]["captures"], 0)

    async def test_detection_snapshots_are_annotated_with_labels_for_training(self):
        response = Mock(body=b"raw snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.archive = Mock(store=AsyncMock())
        self.component.vision = AsyncMock(return_value={
            "center": [480, 400], "radius": 12, "width": 960, "height": 800,
            "outer": [480, 400, 200], "outer_method": "circle", "edge_support": 0.75,
            "nozzle_diameter_candidates_mm": [0.39, 0.41], "requires_confirmation": True,
        })
        options = module.parse_settings(DEFAULTS, {})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            await self.component.capture(0, options)
        for call in self.component.archive.store.await_args_list:
            metadata = call.args[1]
            self.assertEqual(metadata["source"], "automatic_vaoc")
            self.assertEqual(metadata["vision_operation"], "detect")
            self.assertEqual(metadata["vision_outcome"], "detected")
            self.assertEqual(metadata["detection"]["center_px"], [480, 400])
            self.assertEqual(metadata["detection"]["radius_px"], 12)
            self.assertEqual(metadata["detection"]["outer_circle_px"], [480, 400, 200])
            self.assertEqual(metadata["detection"]["outer_method"], "circle")
            self.assertEqual(metadata["detection"]["edge_support"], 0.75)
            self.assertEqual(metadata["detection"]["nozzle_diameter_candidates_mm"], [0.39, 0.41])
            self.assertEqual(metadata["nozzle_diameter_mm"], 0.4)

    async def test_failed_snapshots_are_annotated_with_the_vision_error(self):
        response = Mock(body=b"raw snapshot")
        http = Mock(fetch=AsyncMock(return_value=response))
        self.component.archive = Mock(store=AsyncMock())
        self.component.vision = AsyncMock(return_value={
            "error": "No sufficiently clear partial nozzle hole found", "preview": "image",
        })
        options = module.parse_settings(DEFAULTS, {})
        with patch.object(module, "AsyncHTTPClient", return_value=http), \
                patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(module.DetectionError, "partial nozzle hole"):
                await self.component.capture(0, options)
        self.component.archive.store.assert_awaited_once()
        metadata = self.component.archive.store.await_args.args[1]
        self.assertEqual(metadata["vision_outcome"], "error")
        self.assertEqual(metadata["vision_error"], "No sufficiently clear partial nozzle hole found")
        self.assertNotIn("detection", metadata)

    async def test_completed_run_reports_a_recap_of_retries_and_fallbacks(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [480, 400], "radius": 20}, printer_state(1)),
        ] * 3)
        options = module.parse_settings(DEFAULTS, {})
        task = asyncio.create_task(self.component.run("align", options))
        await self.wait_for("awaiting_confirmation")
        stats = self.component.current_run_stats()
        self.assertGreaterEqual(stats["iterations"], 1)
        self.assertEqual(stats["captures"], 2 * stats["iterations"])
        await self.component.action("accept")
        await task
        self.assertEqual(self.component.status["state"], "completed")
        self.assertEqual(self.component.status["run_stats"]["captures"], stats["captures"])
        self.assertEqual(self.component.status["run_stats"]["iterations"], stats["iterations"])

    async def test_partial_detection_requires_review_even_when_unverified_motion_enabled(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20, "requires_confirmation": True}, printer_state(0)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(1)),
        ])
        options = module.parse_settings(DEFAULTS, {"allow_unverified_motion": True})
        task = asyncio.create_task(self.component.run("align", options))
        await self.wait_for("awaiting_detection_confirmation")
        self.assertFalse(any("CORRECT" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))
        await self.component.action("abort")
        await task

    async def test_approved_correction_has_calibrated_direction_and_clamped_length(self):
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [540, 480], "radius": 20}, printer_state(1)),
            module.DetectionError("no hole"),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_detection_confirmation")
        self.assertAlmostEqual(self.component.status["residual_mm"], 1.0)
        self.assertEqual(self.component.status["correction_xy"], [-0.3, -0.4])
        await self.component.action("approve")
        await self.wait_for("intervention")
        corrections = [call.args[0] for call in self.component.klippy.run_gcode.call_args_list
                       if "GUARDED_CORRECT" in call.args[0]]
        self.assertEqual(len(corrections), 1)
        self.assertIn("X=-0.300000 Y=-0.400000", corrections[0])
        await self.component.action("abort")
        await task

    async def test_autonomous_start_only_ends_after_accept(self):
        initial = printer_state()
        initial["gcode_macro _VAOC"]["is_started"] = False
        self.component.query = AsyncMock(side_effect=[initial, printer_state()])
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [481, 400], "radius": 20}, printer_state(1)),
        ] * 2)
        task = asyncio.create_task(self.component.run("start", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_confirmation")
        commands = [call.args[0] for call in self.component.klippy.run_gcode.call_args_list]
        self.assertTrue(any("GUARDED_START" in command for command in commands))
        self.assertFalse(any("GUARDED_END" in command for command in commands))
        await self.component.action("accept")
        await task
        self.assertEqual(self.component.status["state"], "completed")
        self.assertTrue(any("GUARDED_END" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))

    async def test_position_change_after_review_restores_without_correction(self):
        changed = printer_state()
        changed["gcode_move"]["gcode_position"][0] += 1
        self.component.check_active = AsyncMock(return_value=changed)
        self.component.capture = AsyncMock(side_effect=[
            ("image", {"center": [480, 400], "radius": 20}, printer_state(0)),
            ("image", {"center": [490, 400], "radius": 20}, printer_state(1)),
        ])
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("awaiting_detection_confirmation")
        await self.component.action("approve")
        await task
        self.assertEqual(self.component.status["state"], "error")
        commands = [call.args[0] for call in self.component.klippy.run_gcode.call_args_list]
        self.assertFalse(any("GUARDED_CORRECT" in command for command in commands))
        self.assertTrue(any("GUARDED_RESTORE" in command for command in commands))

    async def test_recovery_restores_journaled_offsets(self):
        self.component.original = {"x": 1.0, "y": 2.0}
        self.component.status = {"state": "recovery"}
        await self.component.action("abort")
        self.assertEqual(self.component.status["state"], "aborted")
        self.component.database.delete_item.assert_awaited_once_with("uboe_vaoc", "pending")
        self.assertIn("GUARDED_RESTORE X=1.000000000000 Y=2.000000000000",
                      self.component.klippy.run_gcode.await_args.args[0])

    async def test_active_tool_must_match_carriage(self):
        state = printer_state(1)
        state["dual_carriage"]["carriage_1"] = "INACTIVE"
        self.component.query = AsyncMock(return_value=state)
        with self.assertRaisesRegex(module.AlignmentError, "carriage"):
            await module.UboeVaoc.check_active(self.component, 1)

    async def test_review_prompt_advertises_images_and_actions(self):
        self.component.set_status("awaiting_confirmation", "Review")
        messages = [call.args[1] for call in self.component.server.send_event.call_args_list
                    if call.args[0] == "server:gcode_response"]
        self.assertIn("// action:prompt_text Review images: /server/uboe_vaoc/review", messages)
        self.assertIn("// action:prompt_button Accept alignment|UBOE_AUTO_VAOC_ACCEPT|primary", messages)
        self.assertEqual(messages[-1], "// action:prompt_show")

    async def test_printing_is_rejected_before_backup_or_motion(self):
        status = printer_state()
        status["print_stats"]["state"] = "printing"
        self.component.query = AsyncMock(return_value=status)
        await self.component.run("align", module.parse_settings(DEFAULTS, {}))
        self.assertEqual(self.component.status["state"], "error")
        self.component.database.insert_item.assert_not_awaited()
        self.component.klippy.run_gcode.assert_not_awaited()


class StateActionTableTests(unittest.TestCase):
    def test_every_prompted_state_has_actions(self):
        prompted = {
            "intervention", "awaiting_fallback_confirmation", "awaiting_reference_center",
            "awaiting_detection_confirmation", "awaiting_center_confirmation",
            "awaiting_confirmation", "recovery", "awaiting_calibration_reference",
            "awaiting_calibration_x", "awaiting_calibration_return_x",
            "awaiting_calibration_y", "awaiting_calibration_return_y",
            "awaiting_calibration_confirmation", "completed_calibration",
        }
        for state in prompted:
            self.assertTrue(module.allowed_actions(state) or state in ("recovery", "completed_calibration"),
                            f"State {state} has no action entry")

    def test_calibration_states_accept_only_calibration_actions(self):
        for state in ("starting_calibration", "awaiting_calibration_reference",
                      "awaiting_calibration_x", "awaiting_calibration_confirmation"):
            for action in module.allowed_actions(state):
                self.assertTrue(action.endswith("_calibration") or action == "abort_calibration"
                                or action in ("capture_calibration", "confirm_calibration_return",
                                              "accept_calibration", "retry_calibration", "abort_calibration"),
                                f"Unexpected action {action} in {state}")

    def test_unknown_state_permits_no_action(self):
        self.assertEqual(module.allowed_actions("idle"), set())
        self.assertEqual(module.allowed_actions("nonexistent"), set())


class ConsoleLibTests(unittest.IsolatedAsyncioTestCase):
    async def test_console_message_styles_and_line_breaks(self):
        klippy = Mock()
        klippy.run_gcode = AsyncMock()
        await console_lib.log_to_console(klippy, "line one\nline two", "warning",
                                         reason="End of calibration")
        klippy.run_gcode.assert_awaited_once()
        command = klippy.run_gcode.await_args.args[0]
        self.assertTrue(command.startswith("M118 "))
        self.assertIn("<br>", command)          # newlines become <br> in console
        self.assertIn("#fbbf24", command)       # warning color
        self.assertIn("End of calibration", command)

    async def test_popup_routes_through_dialog_macro(self):
        klippy = Mock()
        klippy.run_gcode = AsyncMock()
        await console_lib.log_to_console(klippy, "first\nsecond", "error",
                                         reason="Pre-Print Checks", popup=True)
        command = klippy.run_gcode.await_args.args[0]
        self.assertIn('_UBOE_DIALOG MSG="first\\nsecond" REASON="Pre-Print Checks"',
                      command)

    async def test_run_gcode_failure_is_swallowed(self):
        klippy = Mock()
        klippy.run_gcode = AsyncMock(side_effect=RuntimeError("klippy down"))
        await console_lib.log_to_console(klippy, "hello", "info")
        klippy.run_gcode.assert_awaited_once()


class PromptModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.component = module.UboeVaoc.__new__(module.UboeVaoc)
        self.component.server = Mock()
        self.component.server.error = lambda message, code=400: RuntimeError(message)
        self.component.status = {"state": "idle", "message": ""}
        self.component.review_url = "/server/uboe_vaoc/review"
        self.component.prompt_mode = "auto"
        self.component.prompt_open = False
        self.component.session_params = {}

    def prompt_lines(self):
        return [str(call.args[1]) for call in self.component.server.send_event.call_args_list
                if len(call.args) > 1 and "action:prompt" in str(call.args[1])]

    def prompt_shown(self):
        return any(line.endswith("action:prompt_show") for line in self.prompt_lines())

    async def test_remote_align_normalizes_uppercase_klipper_keys(self):
        # Klipper passes action_call_remote_method kwargs with uppercase names;
        # they must be lowercased before hitting the parse_settings whitelist.
        self.component.defaults = dict(DEFAULTS)
        self.component.task = None
        self.component.original = None
        self.component.session_in_progress = False
        self.component.start = Mock()
        self.component.remote_align(FULL_AUTO=True, ALLOW_UNVERIFIED_MOTION=True)
        self.component.start.assert_called_once_with(
            "align", {"full_auto": True, "allow_unverified_motion": True})

    def test_validate_prompt_mode(self):
        self.assertEqual(module.validate_prompt_mode("Final"), "final")
        with self.assertRaisesRegex(module.AlignmentError, "prompt_mode must be"):
            module.validate_prompt_mode(True)
        with self.assertRaisesRegex(module.AlignmentError, "prompt_mode must be"):
            module.validate_prompt_mode("sometimes")

    async def test_remote_set_param_validates_and_overrides(self):
        self.component.prompt_mode = "always"
        self.component.klippy = Mock()
        self.component.klippy.run_gcode = AsyncMock()
        self.component.defaults = dict(DEFAULTS)
        await self.component.remote_set_param(prompt_mode="final")
        self.assertEqual(self.component.effective_prompt_mode(), "final")
        self.assertEqual(self.component.session_params["prompt_mode"], "final")
        await self.component.remote_set_param(PROMPT_MODE="AUTO")
        self.assertEqual(self.component.effective_prompt_mode(), "auto")
        with self.assertRaisesRegex(module.AlignmentError, "Unknown session parameters"):
            await self.component.remote_set_param(nonsense=1)
        with self.assertRaisesRegex(module.AlignmentError, "prompt_mode must be"):
            await self.component.remote_set_param(prompt_mode="nope")

    async def test_remote_set_param_coerces_and_applies_numeric_params(self):
        self.component.klippy = Mock()
        self.component.klippy.run_gcode = AsyncMock()
        self.component.defaults = dict(DEFAULTS)
        await self.component.remote_set_param(REPEATABILITY_MM="0.02", ALLOW_UNVERIFIED_MOTION="true")
        self.assertEqual(self.component.session_params["repeatability_mm"], 0.02)
        self.assertIs(self.component.session_params["allow_unverified_motion"], True)
        # session params feed the run options; per-call overrides win
        options = module.parse_settings(
            self.component.defaults, {**self.component.session_params, "repeatability_mm": 0.03})
        self.assertEqual(options["repeatability_mm"], 0.03)
        self.assertIs(options["allow_unverified_motion"], True)

    async def test_remote_set_param_without_args_lists_parameters(self):
        self.component.klippy = Mock()
        self.component.klippy.run_gcode = AsyncMock()
        self.component.defaults = dict(DEFAULTS)
        await self.component.remote_set_param()
        commands = [call.args[0] for call in self.component.klippy.run_gcode.call_args_list]
        self.assertTrue(any("prompt_mode" in command for command in commands))

    async def test_prompt_mode_final_suppresses_intermediate_prompts_only(self):
        # final mode must NOT pop for intermediate gates but pops the final review.
        self.component.prompt_mode = "final"
        self.component.set_status("awaiting_detection_confirmation", "Check detection.")
        self.assertFalse(self.component.prompt_open)
        self.component.server.send_event.reset_mock()
        self.component.set_status("awaiting_confirmation", "Review the nozzles before accepting.")
        self.assertTrue(self.prompt_shown())

    async def test_prompt_mode_detection_approval_pops_only_detection_gates(self):
        self.component.prompt_mode = "detection_approval"
        self.component.set_status("awaiting_detection_confirmation", "Approve the correction.")
        self.assertTrue(self.prompt_shown())
        self.component.server.send_event.reset_mock()
        self.component.set_status("awaiting_confirmation", "Review the nozzles before accepting.")
        self.assertFalse(self.prompt_shown())
        self.component.server.send_event.reset_mock()
        self.component.set_status("awaiting_center_confirmation", "Approve the result.")
        self.assertFalse(self.prompt_shown())

    async def test_session_param_overrides_prompt_mode_mid_run(self):
        # A remote macro can flip the mode while a run is waiting at a gate.
        self.component.prompt_mode = "always"
        self.component.klippy = Mock()
        self.component.klippy.run_gcode = AsyncMock()
        self.component.defaults = dict(DEFAULTS)
        await self.component.remote_set_param(prompt_mode="detection_approval")
        self.component.set_status("awaiting_detection_confirmation", "Approve the correction.")
        self.assertTrue(self.prompt_shown())
        self.component.server.send_event.reset_mock()
        self.component.set_status("awaiting_confirmation", "Review the nozzles.")
        self.assertFalse(self.prompt_shown())
        await self.component.remote_set_param(prompt_mode="always")
        self.component.set_status("awaiting_confirmation", "Review the nozzles.")
        self.assertTrue(self.prompt_shown())

    async def test_prompt_mode_never_writes_actions_as_console_text(self):
        self.component.prompt_mode = "never"
        self.component.set_status("awaiting_confirmation", "Review the nozzles before accepting.")
        self.assertFalse(self.prompt_shown())
        lines = [str(call.args[1]) for call in self.component.server.send_event.call_args_list
                 if len(call.args) > 1 and call.args[0] == "server:gcode_response"
                 and not str(call.args[1]).endswith("action:prompt_show")]
        text = "\n".join(lines)
        self.assertIn("Review the nozzles before accepting", text)
        self.assertIn("To accept alignment, send: UBOE_AUTO_VAOC_ACCEPT", text)
        self.assertIn("To abort, send: UBOE_AUTO_VAOC_ABORT", text)

    async def test_prompt_mode_final_pops_the_final_review(self):
        self.component.prompt_mode = "final"
        self.component.set_status("awaiting_confirmation", "Review the nozzles before accepting.")
        self.assertEqual(self.component.status["state"], "awaiting_confirmation")
        self.assertTrue(self.prompt_shown())

    async def test_prompt_mode_auto_pops_final_review_despite_iframe(self):
        self.component.prompt_mode = "auto"
        with patch.object(module.UboeVaoc, "has_review_iframe", return_value=True):
            self.component.set_status("awaiting_center_confirmation", "Approve the result.")
            self.assertEqual(self.prompt_lines(), [])  # intermediate gate stays suppressed with an iframe
            self.component.server.send_event.reset_mock()
            self.component.set_status("awaiting_confirmation", "Review the nozzles before accepting.")
            self.assertTrue(self.prompt_shown())


if __name__ == "__main__":
    unittest.main()
