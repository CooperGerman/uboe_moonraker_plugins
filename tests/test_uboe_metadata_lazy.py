import asyncio
import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest.mock import Mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
	"uboe_metadata_lazy_test", ROOT / "uboe_metadata.py"
)
uboe_metadata = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(uboe_metadata)


POINTS = [
	{
		"line_number": 10,
		"extruded_volume_mm3": 1.5,
		"minutes_remaining": 20.0,
		"progress_percent": 10.0,
		"layer": 2,
		"extr_id": 0,
	},
	{
		"line_number": 20,
		"extruded_volume_mm3": 3.0,
		"minutes_remaining": 10.0,
		"progress_percent": 50.0,
		"layer": 8,
		"extr_id": 0,
	},
]


class LazyExtrusionPointsTests(unittest.IsolatedAsyncioTestCase):
	def _write_gcode(self, directory: pathlib.Path) -> pathlib.Path:
		path = directory / "test.gcode"
		path.write_text(
			"G1 X1\n"
			"; EXECUTABLE_BLOCK_END\n"
			"; UBOE_EXTRUSION_SAMPLE_POINTS: "
			+ json.dumps(POINTS, separators=(",", ":"))
			+ "\n"
		)
		return path

	def test_reference_is_small_and_points_load_without_rescan(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			path = self._write_gcode(pathlib.Path(temp_dir))
			points, reference = (
				uboe_metadata.extract_extrusion_sample_points_with_reference(
					str(path)
				)
			)

			self.assertEqual(len(points), 2)
			self.assertEqual(reference["count"], 2)
			self.assertEqual(reference["source"], "gcode_footer")
			self.assertLess(len(json.dumps(reference)), 200)
			self.assertNotIn("points", reference)

			lazy_points = (
				uboe_metadata.extract_extrusion_sample_points_from_reference(
					str(path), reference
				)
			)
			self.assertEqual(lazy_points.to_dict(), points.to_dict())

	async def test_component_coalesces_concurrent_loads_and_releases_cache(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			directory = pathlib.Path(temp_dir)
			path = self._write_gcode(directory)
			_points, reference = (
				uboe_metadata.extract_extrusion_sample_points_with_reference(
					str(path)
				)
			)
			reference.update({"uuid": "file-uuid", "modified": 123.0})
			metadata = {
				"extrusion_sample_points_ref": reference,
				"processed_by_uboe": True,
			}
			storage = Mock()
			storage.get.return_value = metadata
			component = uboe_metadata.UboeMetadata.__new__(
				uboe_metadata.UboeMetadata
			)
			component.file_manager = Mock()
			component.file_manager.get_metadata_storage.return_value = storage
			component.file_manager.get_directory.return_value = str(directory)
			component._extrusion_points_cache = {}
			component._extrusion_points_loads = {}

			first, second = await asyncio.gather(
				component.load_extrusion_sample_points(path.name),
				component.load_extrusion_sample_points(path.name),
			)

			self.assertIs(first, second)
			self.assertEqual(len(first), 2)
			self.assertEqual(len(component._extrusion_points_cache), 1)
			self.assertEqual(component._extrusion_points_loads, {})

			component.release_extrusion_sample_points(path.name)
			self.assertEqual(component._extrusion_points_cache, {})

	def test_stale_reference_rescans_and_returns_refreshed_location(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			path = self._write_gcode(pathlib.Path(temp_dir))
			_points, reference = (
				uboe_metadata.extract_extrusion_sample_points_with_reference(
					str(path)
				)
			)
			original_offset = reference["offset"]
			path.write_bytes(b"; inserted line\n" + path.read_bytes())

			points, refreshed = (
				uboe_metadata.load_extrusion_sample_points_from_reference(
					str(path), reference
				)
			)

			self.assertEqual(len(points), 2)
			self.assertGreater(refreshed["offset"], original_offset)
			self.assertEqual(
				refreshed["file_size"],
				path.stat().st_size,
			)


if __name__ == "__main__":
	unittest.main()
