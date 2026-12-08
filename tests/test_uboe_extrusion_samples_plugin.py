import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


PLUGIN = Path(__file__).resolve().parent.parent / 'orca_plugins/uboe_extrusion_samples_any.py'
GCODE = (
    '; EXECUTABLE_BLOCK_END\n'
    'M73 P0 R100\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=0.2 LAYER=3\n'
    '; UBOE_METADATA EXTR_ID=0 V=10\n'
    'M73 P50 R50\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=0.4 LAYER=4\n'
    '; UBOE_METADATA EXTR_ID=1 V=20\n'
)
DECIMATION_GCODE = (
    '; EXECUTABLE_BLOCK_END\n'
    'M73 P0 R100\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=0.2 LAYER=1\n'
    '; UBOE_METADATA EXTR_ID=0 V=10\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=0.4 LAYER=2\n'
    '; UBOE_METADATA EXTR_ID=0 V=20\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=0.6 LAYER=3\n'
    '; UBOE_METADATA EXTR_ID=1 V=4\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=0.8 LAYER=4\n'
    '; UBOE_METADATA EXTR_ID=0 V=35\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=1.0 LAYER=5\n'
    '; UBOE_METADATA EXTR_ID=1 V=20\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=1.2 LAYER=6\n'
    '; UBOE_METADATA EXTR_ID=0 V=40\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=1.4 LAYER=7\n'
    '; UBOE_METADATA EXTR_ID=1 V=34\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=1.6 LAYER=8\n'
    '; UBOE_METADATA EXTR_ID=0 V=41\n'
    '; BEFORE_LAYER_CHANGE HEIGHT=1.8 LAYER=9\n'
    '; UBOE_METADATA EXTR_ID=1 V=38\n'
)


class ExecutionResult:
    @staticmethod
    def success(message=''):
        return SimpleNamespace(status='success', message=message)

    @staticmethod
    def failure(status, message):
        return SimpleNamespace(status=status, message=message)


class UboeExtrusionPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registered = []
        orca = SimpleNamespace(
            base=object,
            plugin=lambda plugin: plugin,
            register_capability=cls.registered.append,
            slicing=SimpleNamespace(
                SlicingPipelineCapabilityBase=object,
                Step=SimpleNamespace(psGCodePostProcess='post-process'),
            ),
            ExecutionResult=ExecutionResult,
            PluginResult=SimpleNamespace(RecoverableError='error'),
        )
        spec = importlib.util.spec_from_file_location('uboe_extrusion_samples', PLUGIN)
        cls.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'orca': orca}):
            spec.loader.exec_module(cls.module)

    def test_registration_and_export_preserve_sample_schema_and_line_numbers(self):
        self.module.UboeExtrusionSamplesPlugin().register_capabilities()
        self.assertIn(self.module.UboeExtrusionSamples, self.registered)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.gcode'
            path.write_text(GCODE)
            ctx = SimpleNamespace(step='post-process', gcode_path=str(path))
            result = self.module.UboeExtrusionSamples().execute(ctx)
            self.assertEqual(result.status, 'success')
            lines = path.read_text().splitlines()
            points = json.loads(lines[1].split(': ', 1)[1])
            self.assertEqual(points, [
                {'line_number': 5, 'extr_id': 0, 'extruded_volume_mm3': 10.0,
                 'minutes_remaining': 100.0, 'progress_percent': 0.0, 'layer': 3},
                {'line_number': 8, 'extr_id': 1, 'extruded_volume_mm3': 20.0,
                 'minutes_remaining': 50.0, 'progress_percent': 50.0, 'layer': 4},
            ])
            self.assertEqual([lines[point['line_number'] - 1] for point in points],
                             ['; UBOE_METADATA EXTR_ID=0 V=10', '; UBOE_METADATA EXTR_ID=1 V=20'])

    def test_invalid_or_already_processed_input_fails_without_modifying_file(self):
        cases = (
            (GCODE.replace(' EXTR_ID=0 V=10', ' EXTR_ID=0'), 'missing V'),
            (GCODE.replace('M73 P0 R100\n', ''), 'no preceding M73'),
            (GCODE.replace('; BEFORE_LAYER_CHANGE HEIGHT=0.2 LAYER=3\n', ''), 'no preceding BEFORE_LAYER_CHANGE'),
            (GCODE.replace('; EXECUTABLE_BLOCK_END\n', ''), 'EXECUTABLE_BLOCK_END'),
            (GCODE.replace('V=10', 'V=invalid'), 'invalid UBOE_METADATA volume'),
            ('; EXECUTABLE_BLOCK_END\n', 'no UBOE_METADATA'),
            ('; UBOE_EXTRUSION_SAMPLE_POINTS: []\n' + GCODE, 'already exists'),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.gcode'
            for content, message in cases:
                with self.subTest(message=message):
                    path.write_text(content)
                    result = self.module.UboeExtrusionSamples().execute(
                        SimpleNamespace(step='post-process', gcode_path=str(path))
                    )
                    self.assertEqual(result.status, 'error')
                    self.assertIn(message, result.message)
                    self.assertEqual(path.read_text(), content)

    def test_decimation_uses_per_extruder_volume_steps_and_preserves_endpoints(self):
        result = self.module.add_sample_points(DECIMATION_GCODE)
        lines = result.splitlines()
        marker = next(line for line in lines if line.startswith('; UBOE_EXTRUSION_SAMPLE_POINTS: '))
        points = json.loads(marker.split(': ', 1)[1])
        self.assertEqual(
            [(point['extr_id'], point['extruded_volume_mm3']) for point in points],
            [(0, 10.0), (1, 4.0), (0, 35.0), (1, 34.0), (0, 41.0), (1, 38.0)],
        )
        self.assertEqual(
            [lines[point['line_number'] - 1] for point in points],
            [
                '; UBOE_METADATA EXTR_ID=0 V=10',
                '; UBOE_METADATA EXTR_ID=1 V=4',
                '; UBOE_METADATA EXTR_ID=0 V=35',
                '; UBOE_METADATA EXTR_ID=1 V=34',
                '; UBOE_METADATA EXTR_ID=0 V=41',
                '; UBOE_METADATA EXTR_ID=1 V=38',
            ],
        )

    def test_other_pipeline_steps_do_not_touch_files(self):
        result = self.module.UboeExtrusionSamples().execute(
            SimpleNamespace(step='geometry', gcode_path='/not/a/real/file')
        )
        self.assertEqual(result.status, 'success')

    def test_crlf_is_preserved(self):
        original = GCODE.replace('\n', '\r\n')
        result = self.module.add_sample_points(original)
        self.assertNotIn('\n', result.replace('\r\n', ''))
        self.assertEqual(result.count('\r\n'), original.count('\r\n') + 1)


if __name__ == '__main__':
    unittest.main()
