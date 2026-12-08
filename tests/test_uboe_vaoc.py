import asyncio
import importlib.util
import pathlib
import sys
import types
import unittest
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


class SettingsTests(unittest.TestCase):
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


class AlignmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.component = module.UboeVaoc.__new__(module.UboeVaoc)
        self.component.server = Mock()
        self.component.server.error = lambda message, code=400: RuntimeError(message)
        self.component.klippy = Mock()
        self.component.klippy.run_gcode = AsyncMock()
        self.component.database = Mock()
        self.component.database.insert_item = AsyncMock()
        self.component.database.delete_item = AsyncMock()
        self.component.status = {"state": "starting"}
        self.component.review_url = "/server/uboe_vaoc/review"
        self.component.snapshot_url = "http://127.0.0.1/snapshot"
        self.component.original = None
        self.component.decision = asyncio.Queue(maxsize=1)
        self.component.action_pending = False
        self.component.query = AsyncMock(return_value=printer_state())
        self.component.check_active = AsyncMock(side_effect=lambda tool: printer_state(tool))
        self.component.vision = AsyncMock(return_value={"preview": "image"})

    async def wait_for(self, state):
        for _ in range(1000):
            if self.component.status["state"] == state:
                return
            await asyncio.sleep(0.001)
        self.fail(f"Expected {state}, got {self.component.status}")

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

    async def test_detection_failure_does_not_move_and_can_abort(self):
        self.component.capture = AsyncMock(side_effect=module.DetectionError("no hole"))
        task = asyncio.create_task(self.component.run("align", module.parse_settings(DEFAULTS, {})))
        await self.wait_for("intervention")
        await self.component.action("abort")
        await task
        self.assertEqual(self.component.status["state"], "aborted")
        self.assertFalse(any("CORRECT" in call.args[0] for call in self.component.klippy.run_gcode.call_args_list))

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


if __name__ == "__main__":
    unittest.main()
