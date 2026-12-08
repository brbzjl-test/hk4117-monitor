"""Thermal palette rendering without temperature interpolation."""

from __future__ import annotations

import io
from typing import Iterable, Optional

from PIL import Image, ImageDraw

from .protocol import RadiometricFrame
from .region import MeasurementRegion


PALETTE_STOPS = (
    (0.00, (8, 5, 30)),
    (0.18, (40, 11, 84)),
    (0.38, (104, 19, 99)),
    (0.57, (174, 41, 55)),
    (0.75, (232, 91, 26)),
    (0.90, (249, 180, 35)),
    (1.00, (255, 246, 164)),
)


def palette(value: float) -> tuple[int, int, int]:
    value = max(0.0, min(1.0, value))
    for (left_x, left), (right_x, right) in zip(PALETTE_STOPS, PALETTE_STOPS[1:]):
        if value <= right_x:
            amount = (value - left_x) / (right_x - left_x)
            return tuple(round(a + (b - a) * amount) for a, b in zip(left, right))
    return PALETTE_STOPS[-1][1]


def render_png(frame: RadiometricFrame, scale: int = 4, region: Optional[MeasurementRegion] = None) -> bytes:
    full_stats = frame.stats()
    stats = frame.stats(region) if region else full_stats
    low, high = stats["min"], stats["max"]
    span = max(high - low, 0.5)
    pixels = [palette((temperature - low) / span) for temperature in frame.temperatures]
    if region:
        # Keep context in grayscale; only the measured area uses the thermal palette.
        x0, y0, x1, y1 = region.bounds(frame.width, frame.height)
        background_low = full_stats["min"]
        background_span = max(full_stats["max"] - background_low, 0.5)
        for index, temperature in enumerate(frame.temperatures):
            y, x = divmod(index, frame.width)
            if not (x0 <= x < x1 and y0 <= y < y1):
                gray = round(255 * max(0.0, min(1.0, (temperature - background_low) / background_span)))
                pixels[index] = (gray, gray, gray)
    image = Image.new("RGB", (frame.width, frame.height))
    image.putdata(pixels)
    image = image.resize((frame.width * scale, frame.height * scale), Image.Resampling.NEAREST)

    draw = ImageDraw.Draw(image)
    if region:
        x0, y0, x1, y1 = region.bounds(frame.width, frame.height)
        draw.rectangle((x0 * scale, y0 * scale, x1 * scale - 1, y1 * scale - 1),
                       outline=(99, 217, 160), width=2)
    for label, color in (("max", (255, 255, 255)), ("min", (80, 220, 255))):
        x, y = stats[f"{label}_x"] * scale, stats[f"{label}_y"] * scale
        radius = max(4, scale + 1)
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline=color, width=2)
        draw.text((x + radius + 2, y - radius), f"{stats[label]:.1f} C", fill=color,
                  stroke_width=2, stroke_fill=(0, 0, 0))

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()


def frame_csv(frame: RadiometricFrame, region: Optional[MeasurementRegion] = None) -> bytes:
    x0, y0, x1, y1 = region.bounds(frame.width, frame.height) if region else (0, 0, frame.width, frame.height)
    rows: Iterable[str] = (
        ",".join(f"{value:.3f}" for value in frame.temperatures[y * frame.width + x0:y * frame.width + x1])
        for y in range(y0, y1)
    )
    return ("\n".join(rows) + "\n").encode("utf-8")
