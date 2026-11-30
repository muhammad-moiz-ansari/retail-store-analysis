"""Employee uniform colour: a manager picks it (hex), the role classifier needs an HSV range (OpenCV scale:
H 0-179, S and V 0-255). Pure functions, no database and no OpenCV import."""

from __future__ import annotations

import colorsys
import re

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
HUE_BAND = 10  # OpenCV hue units either side of the picked hue (about 20 degrees of the colour wheel)
GREY_SATURATION = 40  # below this the hue is noise: the colour is black, grey or white and only brightness tells
GREY_BAND = 55  # brightness units either side for a grey, black or white uniform
MIN_SATURATION = 70  # a coloured uniform must be at least this saturated (washed-out cloth is not the bib)
MIN_VALUE = 70


def normalise_hex(value: object) -> str:
    """'#RRGGBB' in upper case, or ValueError."""
    text = str(value or "").strip()
    if not HEX.match(text):
        raise ValueError("colour must be a hex value like #1A2B3C")
    return text.upper()


def hex_to_hsv(value: str) -> tuple[int, int, int]:
    r, g, b = (int(normalise_hex(value)[i:i + 2], 16) / 255 for i in (1, 3, 5))
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    return round(h * 179), round(s * 255), round(v * 255)


def hsv_range(value: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """(lower, upper) HSV bounds for the role classifier's bib_hsv_lower / bib_hsv_upper.

    Coloured uniform: the picked hue plus or minus HUE_BAND, with a saturation and brightness floor. Red wraps round the
    ends of OpenCV's hue scale and one range cannot span the wrap, so a red near 0 or 179 is clipped at the end (the
    side across the wrap is not matched).
    Black, grey or white uniform: any hue, low saturation, brightness near the picked value. Black in particular also
    matches dark clothing on customers; the classifier combines this with its other factors, so check the role results."""
    h, s, v = hex_to_hsv(value)
    if s < GREY_SATURATION:
        return (0, 0, max(0, v - GREY_BAND)), (179, GREY_SATURATION + 20, min(255, v + GREY_BAND))
    return (max(0, h - HUE_BAND), MIN_SATURATION, MIN_VALUE), (min(179, h + HUE_BAND), 255, 255)


def uniform_config(value: str) -> dict[str, list[int]]:
    """The InteractionConfig fields this colour sets, ready for a --config JSON file."""
    lower, upper = hsv_range(value)
    return {"bib_hsv_lower": list(lower), "bib_hsv_upper": list(upper)}
