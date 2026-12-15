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

    def test_mismatched_nozzle_size_is_not_full_auto_eligible(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 199, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
        try:
            result = self.vision.detect(image, 100, 4, 0.6)
        except ValueError:
            return
        matches = all(abs(value - 0.6) <= 0.2 * 0.6
                      for value in result["nozzle_diameter_candidates_mm"])
        self.assertFalse(matches and result["edge_support"] >= 0.6)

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

    def test_partial_hole_with_weak_edges_needs_stronger_contrast(self):
        image = np.full((400, 400), 80, dtype=np.uint8)
        cv2.circle(image, (200, 200), 29, 230, -1)
        cv2.circle(image, (200, 200), 20, 20, -1)
        with patch.object(self.vision, "edge_support", return_value=0.34):
            hole = self.vision.choose_partial_hole(image, 20, (200, 200), 130)
        self.assertAlmostEqual(hole[1], 200, delta=3)
        self.assertAlmostEqual(hole[2], 200, delta=3)

        cv2.circle(image, (200, 200), 29, 100, -1)
        cv2.circle(image, (200, 200), 20, 40, -1)
        with patch.object(self.vision, "edge_support", return_value=0.34):
            with self.assertRaisesRegex(ValueError, "No sufficiently clear"):
                self.vision.choose_partial_hole(image, 20, (200, 200), 130)

    def test_radial_hole_is_stable_under_small_image_and_seed_changes(self):
        image = np.full((400, 400), 80, dtype=np.uint8)
        cv2.circle(image, (215, 190), 32, 230, -1)
        cv2.circle(image, (215, 190), 20, 20, -1)
        rng = np.random.default_rng(42)
        centers = []
        for seed in ((211, 188), (215, 190), (219, 192)):
            noise = rng.integers(-2, 3, size=image.shape, dtype=np.int16)
            noisy = np.clip(image.astype(np.int16) + noise, 0, 255).astype(np.uint8)
            _, x, y, _ = self.vision.choose_radial_hole(noisy, 20, seed, (200, 200), 130)
            centers.append((x, y))
        for x, y in centers:
            self.assertAlmostEqual(x, 215, delta=2)
            self.assertAlmostEqual(y, 190, delta=2)

    def test_radial_hole_rejects_insufficient_contrast(self):
        image = np.full((400, 400), 80, dtype=np.uint8)
        with self.assertRaisesRegex(ValueError, "radial nozzle hole"):
            self.vision.choose_radial_hole(image, 20, (200, 200), (200, 200), 130)

    def test_calibration_preview_maps_positive_x_right_and_positive_y_up(self):
        matrix = [0, 0.01, -0.01, 0]
        reference = [100, 100]
        positive_x = self.vision.calibration_display_point(matrix, reference, [100, 200])
        positive_y = self.vision.calibration_display_point(matrix, reference, [0, 100])
        center = 480
        self.assertGreater(positive_x[0], center)
        self.assertEqual(positive_x[1], center)
        self.assertEqual(positive_y[0], center)
        self.assertLess(positive_y[1], center)

    def test_conflicting_radial_candidate_is_rejected(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 199, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)

        def incorrect_radial(gray, radius, seed, center, search_radius):
            return (100, seed[0] + radius * 2, seed[1], radius)

        with patch.object(self.vision, "choose_radial_hole", side_effect=incorrect_radial):
            with self.assertRaisesRegex(ValueError, "methods disagree"):
                self.vision.detect(image, 100, 4, 0.4)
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

    def test_outer_detection_rejects_smaller_inner_circle(self):
        image = np.full((800, 960), 40, dtype=np.uint8)
        circles = np.array([[[480, 400, 150]]], dtype=np.float32)
        with patch.object(cv2, "HoughCircles", return_value=circles):
            with self.assertRaisesRegex(ValueError, "outer nozzle"):
                self.vision.choose_circle(image, 200, (480, 400), 280, "outer nozzle")

    def test_outer_circle_search_targets_configured_boundary(self):
        image = np.full((800, 960), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 150, 240, 3)
        circles = np.array([[[480, 400, 150]]], dtype=np.float32)
        with patch.object(cv2, "HoughCircles", return_value=circles) as hough:
            self.vision.choose_circle(image, 150, (480, 400), 280, "outer nozzle", targeted=True)
        self.assertEqual(hough.call_args.kwargs["minRadius"], 127)
        self.assertEqual(hough.call_args.kwargs["maxRadius"], 172)
        self.assertEqual(hough.call_args.kwargs["param2"], 25)

    def test_targeted_circle_fallback_requires_review(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 150, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 150, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
        with patch.object(self.vision, "choose_circle", side_effect=[
                ValueError("weak circle"), (0.7, 480, 400, 150)]):
            result = self.vision.detect(image, 100, 3, 0.4)
        self.assertEqual(result["outer_method"], "targeted_circle")
        self.assertTrue(result["requires_confirmation"])

    def test_more_sensitive_ring_search_requires_review(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 150, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 150, (240, 240, 240), 3)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
        with patch.object(self.vision, "choose_circle", side_effect=[
                ValueError("weak circle"), ValueError("weak targeted circle"),
                (0.7, 480, 400, 150)]) as search:
            result = self.vision.detect(image, 100, 3, 0.4)
        self.assertEqual(search.call_args.kwargs["proposal_threshold"], 20)
        self.assertEqual(result["outer_method"], "targeted_circle")
        self.assertTrue(result["requires_confirmation"])

    def test_sensitive_ring_search_rejects_weak_and_ambiguous_edges(self):
        image = np.full((800, 960), 40, dtype=np.uint8)
        circles = np.array([[[300, 300, 150], [650, 300, 150]]], dtype=np.float32)
        with patch.object(cv2, "HoughCircles", return_value=circles), \
                patch.object(self.vision, "edge_support", return_value=0.3):
            with self.assertRaisesRegex(ValueError, "No sufficiently complete"):
                self.vision.choose_circle(image, 150, (480, 400), 300, "outer nozzle",
                                          targeted=True, proposal_threshold=20)
        with patch.object(cv2, "HoughCircles", return_value=circles), \
                patch.object(self.vision, "edge_support", return_value=0.8):
            with self.assertRaises(self.vision.AmbiguousCircleError):
                self.vision.choose_circle(image, 150, (480, 400), 300, "outer nozzle",
                                          targeted=True, proposal_threshold=20)

    def test_ring_without_nozzle_hole_is_rejected(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 150, (170, 170, 170), -1)
        cv2.circle(image, (480, 400), 150, (240, 240, 240), 3)
        with self.assertRaisesRegex(ValueError, "nozzle hole"):
            self.vision.detect(image, 100, 3, 0.4)

    def test_ambiguous_targeted_circle_is_not_overridden_by_color_fallback(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 150, (40, 40, 180), -1)
        with patch.object(self.vision, "choose_circle", side_effect=[
                ValueError("weak circle"), self.vision.AmbiguousCircleError("Ambiguous targeted circle")]):
            with self.assertRaisesRegex(self.vision.AmbiguousCircleError, "Ambiguous targeted"):
                self.vision.detect(image, 100, 3, 0.4)

    def test_missing_ring_reports_edge_and_color_search_failure(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 150, (170, 170, 170), -1)
        with patch.object(self.vision, "choose_circle", side_effect=ValueError("weak circle")), \
                patch.object(self.vision, "choose_saturated_outer", side_effect=ValueError("weak color")):
            with self.assertRaisesRegex(self.vision.OuterNotFoundError, "edge.*color"):
                self.vision.detect(image, 100, 3, 0.4)

    def test_worker_classifies_missing_ring_but_not_ambiguity(self):
        request = {"operation": "detect", "image": "image", "pixels_per_mm": 100,
                   "outer_diameter": 3, "nozzle_diameter": 0.4, "max_hole_offset_mm": 1.5}
        for error, expected in ((self.vision.OuterNotFoundError("missing"), "outer_not_found"),
                                (self.vision.AmbiguousCircleError("ambiguous"), None)):
            with self.subTest(error=error), patch.object(self.vision.json, "load", return_value=request), \
                    patch.object(self.vision.json, "dump") as dump, \
                    patch.object(self.vision, "decode_image", return_value=np.zeros((100, 100, 3), dtype=np.uint8)), \
                    patch.object(self.vision, "detect", side_effect=error), \
                    patch.object(self.vision, "preview", return_value="image"):
                self.vision.main()
                self.assertEqual(dump.call_args.args[0].get("error_code"), expected)

    def test_ambiguous_sensitive_circle_does_not_fall_back_to_color(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 150, (40, 40, 180), -1)
        with patch.object(self.vision, "choose_circle", side_effect=[
                ValueError("weak circle"), ValueError("weak targeted circle"),
                self.vision.AmbiguousCircleError("Ambiguous sensitive circle")]), \
                patch.object(self.vision, "choose_saturated_outer") as color:
            with self.assertRaisesRegex(self.vision.AmbiguousCircleError, "Ambiguous sensitive"):
                self.vision.detect(image, 100, 3, 0.4)
            color.assert_not_called()

    def test_red_outer_fallback_always_requires_review(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (40, 40, 180), -1)
        cv2.circle(image, (480, 400), 160, (170, 170, 170), -1)
        cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
        original = self.vision.choose_circle

        def no_outer(gray, radius, center, search_radius, label, min_support=0.60, targeted=False,
                     proposal_threshold=None):
            if label == "outer nozzle":
                raise ValueError("No sufficiently complete outer nozzle circle found")
            return original(gray, radius, center, search_radius, label, min_support, targeted, proposal_threshold)

        with patch.object(self.vision, "choose_circle", side_effect=no_outer):
            result = self.vision.detect(image, 100, 4, 0.4)
        self.assertAlmostEqual(result["outer"][2], 200, delta=2)
        self.assertAlmostEqual(result["center"][0], 505, delta=3)
        self.assertTrue(result["requires_confirmation"])

    def test_colored_outer_fallback_is_not_tied_to_hue(self):
        for color in ((40, 40, 180), (180, 40, 40), (40, 180, 40), (180, 40, 180)):
            with self.subTest(color=color):
                image = np.full((800, 960, 3), 40, dtype=np.uint8)
                cv2.circle(image, (480, 400), 200, color, -1)
                cv2.circle(image, (480, 400), 160, (170, 170, 170), -1)
                cv2.circle(image, (505, 390), 20, (10, 10, 10), -1)
                with patch.object(self.vision, "choose_circle", side_effect=ValueError("weak circle")):
                    result = self.vision.detect(image, 100, 4, 0.4)
                self.assertAlmostEqual(result["outer"][2], 200, delta=2)
                self.assertEqual(result["outer_method"], "saturated_color")
                self.assertTrue(result["requires_confirmation"])

    def test_colored_outer_fallback_rejects_multiple_candidates(self):
        image = np.full((500, 700, 3), 40, dtype=np.uint8)
        cv2.circle(image, (200, 250), 90, (180, 40, 40), -1)
        cv2.circle(image, (500, 250), 90, (40, 180, 40), -1)
        with self.assertRaisesRegex(self.vision.AmbiguousCircleError, "Ambiguous"):
            self.vision.choose_saturated_outer(image, 90, (350, 250), 250)

    def test_colored_outer_fallback_rejects_grayscale_objects(self):
        image = np.full((500, 700, 3), 40, dtype=np.uint8)
        cv2.circle(image, (350, 250), 90, (180, 180, 180), -1)
        with self.assertRaisesRegex(ValueError, "colored outer nozzle"):
            self.vision.choose_saturated_outer(image, 90, (350, 250), 250)

    def test_ambiguous_outer_circle_is_not_overridden_by_red_fallback(self):
        image = np.full((800, 960, 3), 40, dtype=np.uint8)
        cv2.circle(image, (480, 400), 200, (40, 40, 180), -1)
        with patch.object(self.vision, "choose_circle",
                          side_effect=self.vision.AmbiguousCircleError("Ambiguous outer")):
            with self.assertRaisesRegex(ValueError, "Ambiguous outer"):
                self.vision.detect(image, 100, 4, 0.4)


if __name__ == "__main__":
    unittest.main()
