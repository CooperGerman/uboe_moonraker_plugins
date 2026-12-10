#!/usr/bin/env python3
"""Image recognition worker for the VAOC Moonraker component."""

import base64
import json
import math
import sys

import cv2
import numpy as np


class AmbiguousCircleError(ValueError):
    pass


class OuterNotFoundError(ValueError):
    pass


def decode_image(data):
    image = cv2.imdecode(
        np.frombuffer(base64.b64decode(data, validate=True), dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    if image is None:
        raise ValueError("Camera snapshot is not a readable image")
    return image


def edge_support(edges, circle):
    x, y, radius = circle
    angles = np.linspace(0, 2 * math.pi, 120, endpoint=False)
    xs = np.rint(x + radius * np.cos(angles)).astype(int)
    ys = np.rint(y + radius * np.sin(angles)).astype(int)
    valid = (xs >= 0) & (xs < edges.shape[1]) & (ys >= 0) & (ys < edges.shape[0])
    return float(np.count_nonzero(edges[ys[valid], xs[valid]])) / len(angles)


def choose_circle(gray, radius, center, search_radius, label, min_support=0.60, targeted=False,
                  proposal_threshold=None):
    blurred = cv2.GaussianBlur(gray, (5, 5), 1.0)
    edges = cv2.Canny(blurred, 50, 140)
    edges = cv2.dilate(edges, np.ones((3, 3), dtype=np.uint8))
    circles = cv2.HoughCircles(
        blurred, cv2.HOUGH_GRADIENT, dp=1, minDist=max(radius * 0.6, 8),
        param1=100, param2=max(12, min(proposal_threshold if proposal_threshold is not None
                           else 25 if targeted else 35, radius * 0.35)),
        minRadius=max(3, int(radius * (0.85 if targeted else 0.75))),
        maxRadius=max(4, int(radius * (1.15 if targeted else 1.25))),
    )
    candidates = []
    if circles is not None:
        height, width = gray.shape
        for circle in circles[0]:
            x, y, r = (float(value) for value in circle)
            if label == "outer nozzle":
                step = max(1, round(radius * 0.015))
                best = None
                for dx in range(-2 * step, 2 * step + 1, step):
                    for dy in range(-2 * step, 2 * step + 1, step):
                        for dr in range(-3 * step, 3 * step + 1, step):
                            candidate = (x + dx, y + dy, r + dr)
                            if not radius * 0.85 <= candidate[2] <= radius * 1.15:
                                continue
                            support = edge_support(edges, candidate)
                            if best is None or support > best[0]:
                                best = (support, *candidate)
                if best is None:
                    continue
                _, x, y, r = best
            if (
                math.hypot(x - center[0], y - center[1]) > search_radius
                or x - r < 0 or y - r < 0 or x + r >= width or y + r >= height
                or (label == "outer nozzle" and not radius * 0.85 <= r <= radius * 1.15)
            ):
                continue
            support = edge_support(edges, (x, y, r))
            if support >= min_support:
                candidates.append((support, x, y, r))
    candidates.sort(reverse=True)
    if not candidates:
        raise ValueError(f"No sufficiently complete {label} circle found")
    if len(candidates) > 1 and candidates[0][0] - candidates[1][0] < 0.12:
        raise AmbiguousCircleError(f"Ambiguous {label} circles found")
    return candidates[0]


def choose_saturated_outer(image, radius, center, search_radius):
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (0, 65, 65), (179, 255, 255))
    size = max(3, round(radius * 0.035)) | 1
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((size, size), dtype=np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    height, width = mask.shape
    candidates = []
    for contour in contours:
        (x, y), r = cv2.minEnclosingCircle(contour)
        area = cv2.contourArea(contour)
        perimeter = cv2.arcLength(contour, True)
        if (not radius * 0.85 <= r <= radius * 1.15
                or math.hypot(x - center[0], y - center[1]) > search_radius
                or x - r < 0 or y - r < 0 or x + r >= width or y + r >= height
                or area < 0.15 * math.pi * r * r
                or perimeter <= 0 or 4 * math.pi * area / (perimeter * perimeter) < 0.45):
            continue
        candidates.append((x, y, r))
    if not candidates:
        raise ValueError("No sufficiently circular colored outer nozzle ring found")
    if len(candidates) != 1:
        raise AmbiguousCircleError("Ambiguous colored outer nozzle rings found")
    return (0.55, *candidates[0])


def choose_partial_hole(gray, radius, center, search_radius):
    blurred = cv2.GaussianBlur(gray, (5, 5), 1.0)
    edges = cv2.dilate(cv2.Canny(blurred, 50, 140), np.ones((3, 3), dtype=np.uint8))
    circles = cv2.HoughCircles(
        blurred, cv2.HOUGH_GRADIENT, dp=1, minDist=max(radius * 0.6, 8),
        param1=100, param2=8, minRadius=max(3, int(radius * 0.75)),
        maxRadius=max(4, int(radius * 1.25)),
    )
    candidates = []
    height, width = gray.shape
    for circle in [] if circles is None else circles[0]:
        x, y, r = (float(value) for value in circle)
        if math.hypot(x - center[0], y - center[1]) > search_radius:
            continue
        half = math.ceil(r * 1.6)
        x0, y0 = int(x) - half, int(y) - half
        x1, y1 = int(x) + half + 1, int(y) + half + 1
        if x0 < 0 or y0 < 0 or x1 > width or y1 > height:
            continue
        yy, xx = np.ogrid[y0:y1, x0:x1]
        distance = (xx - x) ** 2 + (yy - y) ** 2
        patch = gray[y0:y1, x0:x1]
        core = patch[distance < (r * 0.6) ** 2]
        rim = patch[(distance > r ** 2) & (distance < (r * 1.6) ** 2)]
        support = edge_support(edges, (x, y, r))
        contrast = float(np.mean(rim) - np.mean(core))
        if support >= 0.3 and contrast >= (80 if support < 0.4 else 50):
            candidates.append((contrast + 30 * support, support, x, y, r))
    candidates.sort(reverse=True)
    if not candidates:
        raise ValueError("No sufficiently clear partial nozzle hole found")
    best = candidates[0]
    for candidate in candidates[1:]:
        if math.hypot(candidate[2] - best[2], candidate[3] - best[3]) > 1.25 * radius:
            if best[0] - candidate[0] < 20:
                raise ValueError("Ambiguous partial nozzle hole candidates")
            break
    return best[1:]


def choose_radial_hole(gray, radius, seed, center, search_radius):
    source = cv2.GaussianBlur(gray, (5, 5), 1.0).astype(np.float32)
    height, width = gray.shape
    half = max(1, round(radius * 0.6))
    offsets = np.unique(np.rint(np.linspace(-half, half, min(31, 2 * half + 1))).astype(int))
    dx, dy = np.meshgrid(offsets, offsets)
    xs = np.rint(seed[0] + dx.ravel()).astype(np.float32)
    ys = np.rint(seed[1] + dy.ravel()).astype(np.float32)
    angles = np.linspace(0, 2 * math.pi, 96, endpoint=False)
    cosines, sines = np.cos(angles), np.sin(angles)
    step = max(1, round(radius * 0.12))
    best = None
    for r in np.linspace(radius * 0.75, radius * 1.25, 7):
        extent = r + step + 1
        valid = ((xs - center[0]) ** 2 + (ys - center[1]) ** 2 <= search_radius ** 2)
        valid &= (xs >= extent) & (xs < width - extent)
        valid &= (ys >= extent) & (ys < height - extent)
        if not np.any(valid):
            continue
        candidate_x, candidate_y = xs[valid], ys[valid]
        samples = []
        for sample_radius in (r - step, r + step):
            map_x = (candidate_x[:, None] + sample_radius * cosines).astype(np.float32)
            map_y = (candidate_y[:, None] + sample_radius * sines).astype(np.float32)
            samples.append(cv2.remap(source, map_x, map_y, cv2.INTER_LINEAR))
        scores = np.mean(np.clip(samples[1] - samples[0], -30, 100), axis=1)
        index = int(np.argmax(scores))
        candidate = (float(scores[index]), float(candidate_x[index]), float(candidate_y[index]), float(r))
        if best is None or candidate[0] > best[0]:
            best = candidate
    if best is None or best[0] < 40:
        raise ValueError("No sufficiently clear radial nozzle hole found")
    return best


def detect(image, pixels_per_mm, outer_diameter, nozzle_diameter, max_hole_offset=1.5):
    height, width = image.shape[:2]
    scale = min(1.0, 960 / width)
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    if float(gray.std()) < 8:
        raise ValueError("Camera image has insufficient contrast")
    outer_radius = outer_diameter * pixels_per_mm * scale / 2
    if outer_radius < 8 or outer_radius > min(gray.shape) / 2:
        raise ValueError("Outer diameter is incompatible with the image scale")
    center = (gray.shape[1] / 2, gray.shape[0] / 2)
    outer_search = min(gray.shape) * 0.35
    try:
        outer = choose_circle(gray, outer_radius, center, outer_search,
                              "outer nozzle", min_support=0.55)
        outer_method = "circle"
    except AmbiguousCircleError:
        raise
    except ValueError:
        for threshold in (25, 20):
            try:
                outer = choose_circle(gray, outer_radius, center, outer_search,
                                      "outer nozzle", min_support=0.55, targeted=True,
                                      proposal_threshold=threshold)
                outer_method = "targeted_circle"
                break
            except AmbiguousCircleError:
                raise
            except ValueError:
                continue
        else:
            try:
                outer = choose_saturated_outer(small, outer_radius, center, outer_search)
            except AmbiguousCircleError:
                raise
            except ValueError as exc:
                raise OuterNotFoundError("No sufficiently supported outer ring found by edge or color searches") from exc
            outer_method = "saturated_color"
    _, ox, oy, outer_r = outer
    ox, oy, outer_r = ox / scale, oy / scale, outer_r / scale
    radius = nozzle_diameter * pixels_per_mm / 2
    if radius < 5 or radius > outer_r * 0.5:
        raise ValueError("Nozzle diameter is incompatible with the image scale")
    search_radius = min(outer_r - radius * 1.25, max_hole_offset * pixels_per_mm)
    if search_radius <= 0:
        raise ValueError("Nozzle hole search area is too small")
    half = math.ceil(search_radius + radius * 1.25 + 5)
    x0 = max(0, int(ox) - half)
    y0 = max(0, int(oy) - half)
    x1 = min(width, int(ox) + half)
    y1 = min(height, int(oy) + half)
    crop = cv2.cvtColor(image[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    if crop.size == 0:
        raise ValueError("Outer nozzle crop is empty")
    hole = choose_partial_hole(crop, radius, (ox - x0, oy - y0), search_radius)
    _, x, y, r = choose_radial_hole(crop, radius, hole[1:3],
                                    (ox - x0, oy - y0), search_radius)
    if math.hypot(x - hole[1], y - hole[2]) > radius:
        raise ValueError("Nozzle hole localization methods disagree")
    return {
        "center": [x + x0, y + y0],
        "radius": r,
        "outer": [ox, oy, outer_r],
        "outer_method": outer_method,
        "edge_support": hole[0],
        "nozzle_diameter_candidates_mm": [2 * hole[3] / pixels_per_mm, 2 * r / pixels_per_mm],
        "requires_confirmation": True,
        "width": width,
        "height": height,
    }


def detect_calibration_hole(image, pixels_per_mm, nozzle_diameter, search_radius_mm=1.5):
    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if float(gray.std()) < 8:
        raise ValueError("Camera image has insufficient contrast")
    radius = nozzle_diameter * pixels_per_mm / 2
    center = (width / 2, height / 2)
    search_radius = search_radius_mm * pixels_per_mm
    hole = choose_partial_hole(gray, radius, center, search_radius)
    _, x, y, refined_radius = choose_radial_hole(gray, radius, hole[1:3], center, search_radius)
    if math.hypot(x - hole[1], y - hole[2]) > radius:
        raise ValueError("Nozzle hole localization methods disagree")
    return {
        "center": [x, y],
        "radius": refined_radius,
        "edge_support": hole[0],
        "requires_confirmation": True,
        "width": width,
        "height": height,
    }


def calibration_display_point(pixel_to_xy, reference, point, size=960, scale=70):
    a, b, c, d = pixel_to_xy
    dx, dy = point[0] - reference[0], point[1] - reference[1]
    machine_x = a * dx + b * dy
    machine_y = c * dx + d * dy
    return (round(size / 2 + scale * machine_x),
            round(size / 2 - scale * machine_y))


def calibration_preview(image, pixel_to_xy, reference, point, hole_diameter_mm,
                        outer_diameter_mm, size=960):
    a, b, c, d = pixel_to_xy
    scale = min(70, (size - 48) / max(outer_diameter_mm, 1))
    cx, cy = reference
    transform = np.array([
        [scale * a, scale * b, size / 2 - scale * (a * cx + b * cy)],
        [-scale * c, -scale * d, size / 2 + scale * (c * cx + d * cy)],
    ], dtype=np.float64)
    aligned = cv2.warpAffine(
        image, transform, (size, size), flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(23, 25, 28),
    )
    px, py = calibration_display_point(pixel_to_xy, reference, point, size, scale)
    radius = max(3, round(hole_diameter_mm * scale / 2))
    cv2.line(aligned, (size // 2, 0), (size // 2, size - 1), (255, 255, 255), 1)
    cv2.line(aligned, (0, size // 2), (size - 1, size // 2), (255, 255, 255), 1)
    cv2.circle(aligned, (px, py), radius, (0, 255, 0), 2)
    ok, encoded = cv2.imencode(".jpg", aligned, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise ValueError("Could not encode axis-aligned calibration preview")
    return base64.b64encode(encoded).decode("ascii")


def preview(image, detection=None, target=None, crop_half=None):
    height, width = image.shape[:2]
    x0 = y0 = 0
    if target is not None and crop_half is not None:
        x0 = max(0, round(target[0] - crop_half))
        y0 = max(0, round(target[1] - crop_half))
        x1 = min(width, round(target[0] + crop_half))
        y1 = min(height, round(target[1] + crop_half))
        image = image[y0:y1, x0:x1]
    scale = min(1.0, 960 / image.shape[1])
    preview_image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    if detection:
        center = (round((detection["center"][0] - x0) * scale),
                  round((detection["center"][1] - y0) * scale))
        outer = detection.get("outer")
        if outer is not None:
            cv2.circle(preview_image, (round((outer[0] - x0) * scale), round((outer[1] - y0) * scale)),
                       round(outer[2] * scale), (0, 180, 255), 2)
        cv2.circle(preview_image, center, max(2, round(detection["radius"] * scale)),
                   (0, 255, 0), 2)
    if target:
        x, y = round((target[0] - x0) * scale), round((target[1] - y0) * scale)
        cv2.line(preview_image, (x, 0), (x, preview_image.shape[0] - 1), (0, 255, 0), 1)
        cv2.line(preview_image, (0, y), (preview_image.shape[1] - 1, y), (0, 255, 0), 1)
    ok, encoded = cv2.imencode(".jpg", preview_image, [cv2.IMWRITE_JPEG_QUALITY, 82])
    if not ok:
        raise ValueError("Could not encode annotated snapshot")
    return base64.b64encode(encoded).decode("ascii")


def main():
    request = json.load(sys.stdin)
    image = decode_image(request["image"])
    if request["operation"] == "detect":
        try:
            result = detect(image, request["pixels_per_mm"], request["outer_diameter"],
                            request["nozzle_diameter"], request["max_hole_offset_mm"])
        except OuterNotFoundError as exc:
            result = {"error": str(exc), "error_code": "outer_not_found"}
        except ValueError as exc:
            result = {"error": str(exc)}
        result["preview"] = preview(image, result if "center" in result else None)
    elif request["operation"] == "calibration_detect":
        try:
            result = detect_calibration_hole(
                image, request["pixels_per_mm"], request["nozzle_diameter"],
                request.get("search_radius_mm", 1.5),
            )
        except ValueError as exc:
            result = {"error": str(exc)}
        result["preview"] = preview(
            image, result if "center" in result else None,
            target=(image.shape[1] / 2, image.shape[0] / 2),
        )
    elif request["operation"] == "calibration_preview":
        result = {"preview": calibration_preview(
            image, request["pixel_to_xy"], request["reference"], request["point"],
            request["hole_diameter_mm"], request["outer_diameter_mm"],
        )}
    elif request["operation"] == "preview":
        result = {"preview": preview(image, request.get("detection"), request.get("target"),
                                     request.get("crop_half"))}
    else:
        raise ValueError("Unknown vision operation")
    json.dump(result, sys.stdout, allow_nan=False)


if __name__ == "__main__":
    main()
