import asyncio
import importlib.util
import pathlib
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
package = types.ModuleType("updates_test")
package.__path__ = [str(ROOT)]
components = types.ModuleType("updates_test.components")
components.__path__ = [str(ROOT)]
libs = types.ModuleType("updates_test.components.uboe_libs")
libs.__path__ = [str(ROOT / "uboe_libs")]
sys.modules.update({
	"updates_test": package,
	"updates_test.components": components,
	"updates_test.components.uboe_libs": libs,
})

spec = importlib.util.spec_from_file_location(
	"updates_test.components.uboe_updates", ROOT / "uboe_updates.py"
)
updates_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = updates_module
spec.loader.exec_module(updates_module)


class ShellCommandError(Exception):
	pass


class ConsoleStatusTests(unittest.IsolatedAsyncioTestCase):
	def setUp(self):
		self.component = updates_module.UboeUpdates.__new__(updates_module.UboeUpdates)
		self.component.repos = ["/repos/one", "/repos/two"]
		self.component.outdated_repos = []
		self.component.update_lock = asyncio.Lock()
		self.component.shell_command = Mock()
		self.component.shell_command.error = ShellCommandError
		self.component.klippy_apis = Mock()
		self.component.klippy_apis.run_gcode = AsyncMock()
		self.component._build_custom_popup = AsyncMock()
		self.component._log_to_console = AsyncMock()

	async def test_no_updates_reports_success_in_console(self):
		self.component.check_for_updates = AsyncMock(return_value=False)
		await self.component.cmd_UBOE_HAS_UPDATES()
		self.component._log_to_console.assert_awaited_once()
		kwargs = self.component._log_to_console.await_args.kwargs
		self.assertEqual(kwargs["severity"], "success")
		self.assertIn("one", kwargs["msg"])
		self.assertIn("two", kwargs["msg"])
		self.component._build_custom_popup.assert_not_awaited()

	async def test_updates_available_reports_warning_and_shows_popup(self):
		self.component.check_for_updates = AsyncMock(side_effect=[True, False])
		await self.component.cmd_UBOE_HAS_UPDATES()
		self.assertEqual(self.component.outdated_repos, ["/repos/one"])
		kwargs = self.component._log_to_console.await_args.kwargs
		self.assertEqual(kwargs["severity"], "warning")
		self.assertIn("one", kwargs["msg"])
		self.component._build_custom_popup.assert_awaited_once()
		popup = self.component._build_custom_popup.await_args
		self.assertEqual(popup.kwargs["title"], "Updates Available")
		self.assertIn("/repos/one", popup.kwargs["message"])

	async def test_check_failure_reports_error_in_console(self):
		self.component.check_for_updates = AsyncMock(
			side_effect=[ShellCommandError("boom"), False]
		)
		await self.component.cmd_UBOE_HAS_UPDATES()
		kwargs = self.component._log_to_console.await_args.kwargs
		self.assertEqual(kwargs["severity"], "error")
		self.assertIn("one", kwargs["msg"])
		self.component._build_custom_popup.assert_awaited_once()
		self.assertEqual(
			self.component._build_custom_popup.await_args.kwargs["title"],
			"Update Check Failed",
		)

	async def test_update_all_reports_success_in_console(self):
		self.component.outdated_repos = ["/repos/one"]
		self.component.update_repo = AsyncMock()
		self.component._restart_services = AsyncMock()
		await self.component.cmd_UBOE_UPDATE_ALL()
		self.component.update_repo.assert_awaited_once_with("/repos/one")
		self.component._log_to_console.assert_awaited_once()
		kwargs = self.component._log_to_console.await_args.kwargs
		self.assertEqual(kwargs["severity"], "success")
		self.assertIn("one", kwargs["msg"])
		self.component._restart_services.assert_awaited_once()

	async def test_update_all_failure_reports_error_and_skips_restart(self):
		self.component.outdated_repos = ["/repos/one"]
		self.component.update_repo = AsyncMock(side_effect=ShellCommandError("boom"))
		self.component._restart_services = AsyncMock()
		await self.component.cmd_UBOE_UPDATE_ALL()
		kwargs = self.component._log_to_console.await_args.kwargs
		self.assertEqual(kwargs["severity"], "error")
		self.assertIn("one", kwargs["msg"])
		self.component._restart_services.assert_not_awaited()

	async def test_update_all_closes_popup_first(self):
		self.component.outdated_repos = ["/repos/one"]
		self.component.update_repo = AsyncMock()
		self.component._restart_services = AsyncMock()
		self.component.close_popup = AsyncMock()
		await self.component.cmd_UBOE_UPDATE_ALL()
		self.component.close_popup.assert_awaited_once()

	async def test_check_closes_previous_popup(self):
		self.component.check_for_updates = AsyncMock(return_value=False)
		self.component.close_popup = AsyncMock()
		await self.component.cmd_UBOE_HAS_UPDATES()
		self.component.close_popup.assert_awaited_once()


class PopupTests(unittest.IsolatedAsyncioTestCase):
	PROMPT_END = 'RESPOND TYPE=command MSG="action:prompt_end"'

	def setUp(self):
		self.component = updates_module.UboeUpdates.__new__(updates_module.UboeUpdates)
		self.component.klippy_apis = Mock()
		self.component.klippy_apis.run_gcode = AsyncMock()

	async def emit(self, **kwargs):
		self.component.klippy_apis.run_gcode.reset_mock()
		await self.component._build_custom_popup(**kwargs)
		return [call.args[0] for call in self.component.klippy_apis.run_gcode.await_args_list]

	async def test_close_popup_sends_prompt_end(self):
		await self.component.close_popup()
		self.component.klippy_apis.run_gcode.assert_awaited_once_with(self.PROMPT_END)

	async def test_every_popup_includes_close_button(self):
		for buttons in (None, [], [{"label": "RESUME", "action": "RESUME", "severity": "primary"}]):
			with self.subTest(buttons=buttons):
				commands = await self.emit(title="Test", message="line", buttons=buttons)
				self.assertTrue(
					any("action:prompt_button CLOSE|RESPOND type=command msg=action:prompt_end|" in c
						for c in commands),
					commands,
				)

	async def test_explicit_close_button_not_duplicated(self):
		buttons = [
			{"label": "RESUME", "action": "RESUME", "severity": "primary"},
			{"label": "CLOSE", "action": updates_module.PROMPT_END_ACTION, "severity": "secondary"},
		]
		commands = await self.emit(title="Test", message="line", buttons=buttons)
		self.assertEqual(sum("action:prompt_button CLOSE|" in c for c in commands), 1)

	async def test_popup_begin_text_show_and_button_spec_format(self):
		commands = await self.emit(
			title="Updates Available",
			message="first\nsecond",
			custom_msg="Please update",
			buttons=[{"label": "UPDATE ALL", "action": "UBOE_UPDATE_ALL", "severity": "warning"}],
		)
		self.assertTrue(commands[0].startswith('RESPOND TYPE=command MSG="action:prompt_begin Updates Available"'))
		self.assertIn('RESPOND TYPE=command MSG="action:prompt_text first"', commands)
		self.assertIn('RESPOND TYPE=command MSG="action:prompt_text second"', commands)
		self.assertIn('RESPOND TYPE=command MSG="action:prompt_text Please update"', commands)
		self.assertIn(
			'RESPOND TYPE=command MSG="action:prompt_button UPDATE ALL|UBOE_UPDATE_ALL|warning"',
			commands,
		)
		self.assertEqual(commands[-1], 'RESPOND TYPE=command MSG="action:prompt_show"')


if __name__ == "__main__":
	unittest.main()
