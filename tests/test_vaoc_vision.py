import importlib.util
import pathlib
import unittest

try:
    import cv2
    import numpy as np
except ImportError:
    cv2 = None
    np = None


@unittest.skipIf(cv2 is None, "OpenCV is not available in this interpreter")
class VisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = pathlib.Path(__file__).resolve().parents[1] / "tools" / "vaoc_vision.py"
        spec = importlib.util.spec_from_file_location("vaoc_vision", path)
        cls.vision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.vision)

    def test_detects_hole_offset_from_outer_circle(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 199, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
        result = self.vision.detect(image, 100, 4, 0.4)
        self.assertAlmostEqual(result["center"][0], 505, delta=2)
        self.assertAlmostEqual(result["center"][1], 390, delta=2)

    def test_blank_image_is_rejected(self):
        image = np.full((800, 960, 3), 50, dtype=np.uint8)
        with self.assertRaisesRegex(ValueError, "insufficient contrast"):
            self.vision.detect(image, 100, 4, 0.4)

    def test_search_radius_allows_offset_but_rejects_outside_configured_limit(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 199, (240, 240, 240), 3)
        cv2.circle(image, (600, 400), 20, (10, 10, 10), -1)
        result = self.vision.detect(image, 100, 4, 0.4, 1.5)
        self.assertAlmostEqual(result["center"][0], 600, delta=2)
        with self.assertRaisesRegex(ValueError, "nozzle hole"):
            self.vision.detect(image, 100, 4, 0.4, 0.5)


if __name__ == "__main__":
    unittest.main()
