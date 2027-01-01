"""Finding pockets by their edges, where the sprocket holes cannot be seen: real frames from
version 2 Photon feeders on a LumenPnP's front rail, and the paper tape frames whose holes
say where the pockets are (tests/data/vision/README.md)."""

import math
from pathlib import Path

import cv2
import numpy as np
import pytest

from picnicplace.camera.source import Image
from picnicplace.vision.pockets import find_pocket_rhythm
from tests.test_tape_frames import MM_PER_PX as BACK_MM_PER_PX
from tests.test_tape_frames import PICK as BACK_PICK
from tests.test_tape_frames import _frame as back_frame  # pyright: ignore[reportPrivateUsage]
from tests.test_tape_frames import _pockets as back_pockets  # pyright: ignore[reportPrivateUsage]

FRAMES = Path(__file__).parent / "data" / "vision"
MM_PER_PX = 0.01059562780069793
PICK = (200.0, 540.0)
"""The slot's pick location: the frames are columns 760 to 1159 of 1920 x 1080 frames
taken there."""
PITCH = 4.0
SLACK = (0.05, 0.6)
"""As the feeder service gives: the outline along the tape plus these, as the pocket's
length."""


def _frame(name: str) -> Image:
    frame = cv2.imread(str(FRAMES / f"lumenpnp-v2-{name}.webp"))
    assert frame is not None
    return np.asarray(frame, dtype=np.uint8)


def _find(image: Image, pick: tuple[float, float], mm: float, along: float, across: float):
    return find_pocket_rhythm(
        image,
        pick,
        90.0,
        PITCH / mm,
        ((along + SLACK[0]) / mm, (along + SLACK[1]) / mm),
        0.6 * across / mm,
    )


@pytest.mark.parametrize(
    ("name", "along", "across", "expected"),
    [
        # The tape feeds up the picture; down it is back along the tape, toward the reel.
        ("film", 2.70, 4.10, 1.70),  # a 1210 capacitor half under the cover film
        ("short", 0.95, 2.45, 1.40),  # 0603 ferrites, the feeder stopped short
        ("between", 0.95, 2.45, 1.74),  # 0603 capacitors, the pick between two pockets
        ("paper-0805", 1.40, 2.85, -0.72),  # 0805 resistors in white paper
        ("diode", 1.40, 2.70, 1.46),  # SOD-323 diodes, black in black embossed tape
        ("sot23-6", 2.90, 3.40, 0.13),  # SOT-23-6, bright leads, the pocket's own edges faint
    ],
)
def test_version_2_pockets_found_by_their_edges(
    name: str, along: float, across: float, expected: float
) -> None:
    """Each pocket is where it was judged by eye in the frame (its part's middle), to
    within 0.15 mm, though the sprocket holes are hidden under the feeder's window."""
    found = _find(_frame(name), PICK, MM_PER_PX, along, across)
    assert found is not None
    assert found.along * MM_PER_PX == pytest.approx(expected, abs=0.15)


@pytest.mark.parametrize(
    ("name", "along", "across"),
    [
        ("land-diode", 1.40, 2.70),  # SOD-323 diodes, black in black embossed tape
        ("land-1206", 1.75, 4.05),  # 1206 resistors
    ],
)
def test_the_land_between_two_pockets_is_not_taken_for_one(
    name: str, along: float, across: float
) -> None:
    """A pocket about half a pitch long is as long as the land beside it, and edged the
    same way. In these looks the part lay at the pick location, and the land 2 mm from it
    was picked instead, and came up empty (a real LumenPnP, 2026-12-18)."""
    found = _find(_frame(name), PICK, MM_PER_PX, along, across)
    assert found is not None
    assert found.along * MM_PER_PX == pytest.approx(0.0, abs=0.45)


def test_a_pocket_half_a_pitch_off_is_either_neighbor() -> None:
    """A 1206 resistor's black embossed tape stopped with the pick between two pockets,
    2 mm from each: the one found is one of the two."""
    found = _find(_frame("half-pitch"), PICK, MM_PER_PX, 1.75, 4.05)
    assert found is not None
    off = found.along * MM_PER_PX
    assert min(abs(off + 1.97), abs(off - 2.03)) < 0.15


def test_no_pockets_on_the_bed() -> None:
    """Beside the feeder, on the machine's bed, nothing is taken for pockets."""
    assert _find(_frame("bed"), PICK, MM_PER_PX, 0.95, 2.45) is None


@pytest.mark.parametrize(
    "name",
    [
        "tape-full-28",
        "tape-full-32",
        "tape-half-pitch",
        "tape-loose-up",
        "tape-loose-flipped",
        "tape-loose-edge",
        "tape-empty",
    ],
)
def test_pockets_found_by_their_edges_agree_with_the_holes(name: str) -> None:
    """On paper tape whose holes show, the pocket found by its edges is the one the holes
    say, to within 0.15 mm (the two may be either side of half a pitch)."""
    image = back_frame(name)
    pockets, _ = back_pockets(image)
    from_holes = (pockets[0][1] - BACK_PICK[1]) * BACK_MM_PER_PX
    found = _find(image, BACK_PICK, BACK_MM_PER_PX, 0.95, 2.45)
    assert found is not None
    off = found.along * BACK_MM_PER_PX - from_holes
    assert abs(math.remainder(off, PITCH)) < 0.15
