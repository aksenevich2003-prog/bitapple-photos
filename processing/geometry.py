"""Deterministic rotation and crop for the approved editorial framing revision."""

import math
from PIL import Image


def apply_geometry(image, *, retained_fraction=0.88, clockwise_degrees=1.2):
    """Return (framed_image, geometry_record); never modify the source image.

    The original-size canvas is rotated clockwise, then a central rectangle
    retaining 88% of each dimension is extracted. No resizing or invented
    border content is used. A two-pixel source margin protects bicubic samples
    from the rotation's fill region. Extreme aspect ratios fail explicitly.
    """
    if image.mode not in {"RGB", "L"}:
        raise ValueError("Geometry supports only RGB or L source images")
    if not math.isfinite(retained_fraction) or not 0 < retained_fraction < 1:
        raise ValueError("retained_fraction must be finite and between 0 and 1")
    if not math.isfinite(clockwise_degrees) or not 0 < clockwise_degrees < 5:
        raise ValueError("clockwise_degrees must be finite, positive and below 5")

    width, height = image.size
    crop_width = round(width * retained_fraction)
    crop_height = round(height * retained_fraction)
    if min(crop_width, crop_height) < 8:
        raise ValueError("Image is too small for the approved framing")
    left = (width - crop_width) // 2
    top = (height - crop_height) // 2
    right, bottom = left + crop_width, top + crop_height
    center_x, center_y = width / 2.0, height / 2.0

    # Match Pillow.rotate's inverse matrix for the requested negative angle.
    inverse_angle = -math.radians((-clockwise_degrees) % 360.0)
    cosine = round(math.cos(inverse_angle), 15)
    sine = round(math.sin(inverse_angle), 15)
    corners = []
    for x, y in ((left, top), (right, top), (right, bottom), (left, bottom)):
        dx, dy = x - center_x, y - center_y
        corners.append((cosine * dx + sine * dy + center_x,
                        -sine * dx + cosine * dy + center_y))
    margin = 2.0
    if any(not (margin <= x <= width - margin and margin <= y <= height - margin)
           for x, y in corners):
        raise ValueError("Manual review required: crop would sample the rotation border")

    rotated = image.rotate(-clockwise_degrees, resample=Image.Resampling.BICUBIC,
                           expand=False)
    try:
        result = rotated.crop((left, top, right, bottom))
    finally:
        rotated.close()
    geometry = {
        "input_width": width,
        "input_height": height,
        "output_width": crop_width,
        "output_height": crop_height,
        "retained_dimension_fraction": retained_fraction,
        "rotation_clockwise_degrees": clockwise_degrees,
        "rotation_resampling": "BICUBIC",
        "crop_box": [left, top, right, bottom],
        "resize_after_crop": False,
        "verified_source_margin_px": margin,
        "inverse_mapped_crop_corners": [[round(x, 6), round(y, 6)] for x, y in corners],
    }
    return result, geometry
