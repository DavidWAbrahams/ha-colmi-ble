"""Per-model hole-axis resolution and the vertical-angle tracker it feeds."""

from __future__ import annotations

import pytest

from custom_components.colmi_ring.colmi_codec.motion import AccelSample
from custom_components.colmi_ring.const import resolve_hole_axis
from custom_components.colmi_ring.gestures import VerticalAngleTracker


@pytest.mark.parametrize(
    ("option", "name", "want"),
    [
        ("auto", "R08_3090", "y"),
        ("auto", "R8_3090", "y"),
        ("auto", "R8 3090", "y"),
        ("auto", "r08_3090", "y"),
        ("auto", "R02_3090", "z"),
        ("auto", None, "z"),
        ("auto", "", "z"),
        ("x", "R08_3090", "x"),
        ("Y", "R02_3090", "y"),
        ("w", "R08_1", "y"),
        ("w", "R02_1", "z"),
        ("auto", "R080_3090", "z"),
    ],
)
def test_resolve_hole_axis(option: str, name: str | None, want: str) -> None:
    assert resolve_hole_axis(option, name) == want


def test_r08_upright_reads_about_90_deg() -> None:
    # An R08 held upright: gravity along -Y must read ~90 with hole_axis="y".
    tracker = VerticalAngleTracker(hole_axis="y")
    for i in range(5):
        tracker.feed(AccelSample(0.0, -1.0, 0.0), now=float(i))
    assert tracker.angle_deg is not None and tracker.angle_deg > 89.0


def test_r08_flat_reads_about_zero_deg() -> None:
    # The same ring laid flat: gravity along Z must read ~0.
    tracker = VerticalAngleTracker(hole_axis="y")
    for i in range(5):
        tracker.feed(AccelSample(0.0, 0.0, 1.0), now=float(i))
    assert tracker.angle_deg is not None and tracker.angle_deg < 1.0


def test_default_z_axis_unchanged() -> None:
    # With the default (Z) axis the old behaviour is unchanged.
    tracker = VerticalAngleTracker()
    for i in range(5):
        tracker.feed(AccelSample(0.0, 0.0, -1.0), now=float(i))
    assert tracker.angle_deg is not None and tracker.angle_deg > 89.0
