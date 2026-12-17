"""Find a tape's pockets by their edges, for tape whose sprocket holes cannot be seen.

A version 2 Photon feeder's window covers the sprocket holes (seen on a real LumenPnP's
front rail: 0603 and 0805 parts in white paper tape, SOD-323 diodes, a 1210 capacitor and a
1206 resistor in black embossed tape). The pockets themselves still show: each is edged
across the tape, front and back, its length apart, and the pattern repeats every pitch. So
the frame is sampled along the pocket line, the brightness's edges found, and the place and
length that put a pair of edges on every pocket in view are taken: the pockets' middles.

The length is looked for only near the pocket's own (the part's, plus a little): the land
between two pockets is edged the same way, and is the pitch less a pocket long.
"""

import math
from dataclasses import dataclass

import cv2
import numpy as np

from picnicplace.camera.source import Image

MIN_SCORE = 5.0
"""Pockets are found if their edges are, on average, this many times as sharp as the
line's median edge. On a real LumenPnP's version 2 feeders, pockets scored 5.4 to 27 (the
lowest: SOT-23-6 parts whose bright leads have sharper edges than their pockets); on the
bed beside them, where there is no tape, no place scored over 4.2."""


@dataclass(frozen=True)
class PocketRhythm:
    along: float
    """Pixels along the line from its start to the middle of the pocket nearest it (within
    half a pitch either way)."""
    length: float
    """The pocket's length along the line, in pixels."""
    score: float
    """How sharp its edges are, against the line's median edge: see ``MIN_SCORE``."""


def find_pocket_rhythm(
    image: Image,
    start: tuple[float, float],
    angle: float,
    pitch_px: float,
    length_px: tuple[float, float],
    band_px: float,
) -> PocketRhythm | None:
    """The pockets along a line through ``start`` (pixels) at ``angle`` (degrees in the
    image, from its x axis toward its y axis), a pitch apart, between ``length_px`` long
    (shortest, longest), sampled in a band ``band_px`` wide. None if no pockets stand out
    (``MIN_SCORE``)."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    gray = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray).astype(np.float32)
    h, w = gray.shape
    a = math.radians(angle)
    ux, uy = math.cos(a), math.sin(a)
    half_len = math.hypot(w, h) / 2
    half_band = max(2.0, band_px / 2)
    t = np.arange(-half_len, half_len + 1, dtype=np.float32)
    s = np.arange(-half_band, half_band + 1, dtype=np.float32)
    tt, ss = np.meshgrid(t, s)
    map_x = (start[0] + tt * ux - ss * uy).astype(np.float32)
    map_y = (start[1] + tt * uy + ss * ux).astype(np.float32)
    strip = cv2.remap(gray, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    inside = ((map_x >= 0) & (map_x <= w - 1) & (map_y >= 0) & (map_y <= h - 1)).all(axis=0)
    along = t[inside]
    shortest, longest = length_px
    if len(along) < longest + 2:
        return None  # not even one pocket in view (on 8 mm pitch there may be only one)
    profile = strip[:, inside].mean(axis=0)
    profile = cv2.GaussianBlur(profile.reshape(1, -1), (0, 0), 3).ravel()
    sloped: np.ndarray = np.gradient(profile)
    edges: np.ndarray = np.abs(sloped)
    # A few very sharp edges (a part's shining end, the feeder's window) must not outweigh
    # the pockets' many.
    edges = np.minimum(edges, np.percentile(edges, 97))
    typical = float(np.median(edges)) + 1e-6
    first, last = float(along[0]), float(along[-1])

    best: tuple[float, float, float] | None = None
    for middle in np.arange(0.0, pitch_px, 1.0):
        ks = np.arange(
            math.floor((first - middle) / pitch_px) - 1, math.ceil((last - middle) / pitch_px) + 2
        )
        centers = middle + ks * pitch_px
        for length in np.arange(shortest, longest + 1.0, 2.0):
            front, back = centers - length / 2, centers + length / 2
            whole = (front >= first) & (back <= last)
            if not whole.any():
                continue
            near: np.ndarray = front[whole]
            far: np.ndarray = back[whole]
            sharp: np.ndarray = np.interp(near, along, edges) + np.interp(far, along, edges)
            score = float(np.mean(sharp)) / (2 * typical)
            if best is None or score > best[0]:
                best = (score, float(middle), float(length))
    if best is None or best[0] < MIN_SCORE:
        return None
    score, middle, length = best
    nearest = (middle + pitch_px / 2) % pitch_px - pitch_px / 2
    return PocketRhythm(along=nearest, length=length, score=score)
