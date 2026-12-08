import importlib.util
import pathlib
import unittest
from unittest.mock import patch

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

    def test_partially_obscured_hole_requires_review(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 199, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 29, (230, 230, 230), -1)
        cv2.circle(image, (505, 390), 20, (20, 20, 20), -1)
        cv2.ellipse(image, (505, 390), (21, 21), 0, 0, 90, (100, 100, 100), 6)
        result = self.vision.detect(image, 100, 4, 0.4)
        self.assertAlmostEqual(result["center"][0], 505, delta=3)
        self.assertAlmostEqual(result["center"][1], 390, delta=3)
        self.assertTrue(result["requires_confirmation"])

    def test_ambiguous_partial_holes_are_rejected(self):
        image = np.full((400, 400), 80, dtype=np.uint8)
        for center in ((150, 200), (250, 200)):
            cv2.circle(image, center, 29, 230, -1)
            cv2.circle(image, center, 20, 20, -1)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.vision.choose_partial_hole(image, 20, (200, 200), 130)

    def test_conflicting_complete_circle_does_not_override_hole_candidate(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 199, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
        original = self.vision.choose_circle

        def incorrect_circle(gray, radius, center, search_radius, label, min_support=0.60):
            if label == "nozzle hole":
                return (0.95, center[0] - 60, center[1], radius)
            return original(gray, radius, center, search_radius, label, min_support)

        with patch.object(self.vision, "choose_circle", side_effect=incorrect_circle):
            result = self.vision.detect(image, 100, 4, 0.4)
        self.assertAlmostEqual(result["center"][0], 505, delta=3)
        self.assertAlmostEqual(result["center"][1], 390, delta=3)
        self.assertTrue(result["requires_confirmation"])

    def test_weak_outer_ring_requires_confirmation(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 199, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
        original = self.vision.choose_circle

        def weak_outer(gray, radius, center, search_radius, label, min_support=0.60):
            result = original(gray, radius, center, search_radius, label, min_support)
            return (0.58, *result[1:]) if label == "outer nozzle" else result

        with patch.object(self.vision, "choose_circle", side_effect=weak_outer):
            result = self.vision.detect(image, 100, 4, 0.4)
        self.assertAlmostEqual(result["center"][0], 505, delta=3)
        self.assertTrue(result["requires_confirmation"])


if __name__ == "__main__":
    unittest.main()
