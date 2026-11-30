"""Offline checks for VerticalAngleTracker (the vertical-angle sensor math)."""

from __future__ import annotations

import math

from custom_components.colmi_ring.colmi_codec.motion import AccelSample
from custom_components.colmi_ring.gestures import VerticalAngleTracker

RATE = 20.0


def _dirs(*, elev_deg: float, yaw_deg: float = 0.0, g: float = 1.0) -> AccelSample:
    """Unit gravity direction for a Z axis elevated ``elev_deg`` above horizontal."""
    elev = math.radians(elev_deg)
    yaw = math.radians(yaw_deg)
    z = math.sin(elev)
    horizontal = math.cos(elev)
    return AccelSample(
        horizontal * math.sin(yaw) * g,
        horizontal * math.cos(yaw) * g,
        z * g,
    )


def _run(tracker: VerticalAngleTracker, poses: list[AccelSample], t0: float) -> float:
    for index, pose in enumerate(poses):
        tracker.feed(pose, now=t0 + index / RATE)
    return t0 + len(poses) / RATE


def _hold(elev_deg: float, seconds: float, **kwargs: float) -> list[AccelSample]:
    base = _dirs(elev_deg=elev_deg, **kwargs)
    return [base] * int(seconds * RATE)


def _jitter(elev_deg: float, seconds: float) -> list[AccelSample]:
    """Resting hand: quantization-sized noise on each axis."""
    base = _dirs(elev_deg=elev_deg)
    poses: list[AccelSample] = []
    for index in range(int(seconds * RATE)):
        wiggle = 0.002 * math.sin(index * 1.7)
        poses.append(
            AccelSample(base.x + wiggle, base.y + wiggle * 0.5, base.z + wiggle),
        )
    return poses


def test_flat_reads_about_zero() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _jitter(0.0, 2.0), t0=0.0)
    assert tracker.angle_deg is not None and tracker.angle_deg < 0.5


def test_elevations_read_themselves() -> None:
    tracker = VerticalAngleTracker()
    for target in (30.0, 45.0, 60.0, 80.0):
        _run(tracker, _hold(target, 2.0), t0=100.0)
        assert tracker.angle_deg is not None
        assert abs(tracker.angle_deg - target) < 3.0


def test_up_and_down_both_read_90() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _hold(90.0, 2.0), t0=200.0)
    up = tracker.angle_deg
    _run(tracker, _hold(-90.0, 2.0), t0=300.0)
    down = tracker.angle_deg
    assert up is not None and down is not None
    assert abs(up - 90.0) < 3.0 and abs(down - 90.0) < 3.0


def test_yaw_does_not_move_the_reading() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _hold(45.0, 1.0), t0=400.0)
    before = tracker.angle_deg
    spin = [_dirs(elev_deg=45.0, yaw_deg=index * 5.0) for index in range(int(RATE * 3))]
    _run(tracker, spin, t0=410.0)
    assert tracker.angle_deg is not None and before is not None
    assert abs(tracker.angle_deg - before) < 1.0


def test_linear_acceleration_is_ignored() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _jitter(20.0, 2.0), t0=500.0)
    before = tracker.angle_deg
    _run(tracker, _hold(20.0, 2.0, g=2.5), t0=510.0)
    assert tracker.angle_deg is not None and before is not None
    assert tracker.angle_deg == before


def test_first_trusted_sample_answers() -> None:
    fresh = VerticalAngleTracker()
    first = fresh.feed(_dirs(elev_deg=50.0), now=0.0)
    assert first is not None and abs(first - 50.0) < 1.0


def test_gap_does_not_move_the_reading() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _jitter(25.0, 2.0), t0=600.0)
    before = tracker.angle_deg
    tracker.feed(_dirs(elev_deg=25.0), now=2000.0)
    assert tracker.angle_deg == before


def test_weak_sample_ignored() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _jitter(35.0, 2.0), t0=700.0)
    before = tracker.angle_deg
    tracker.feed(AccelSample(0.05, 0.05, 0.05), now=702.0)
    assert tracker.angle_deg == before


def test_reset_clears_then_answers() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _jitter(35.0, 2.0), t0=700.0)
    tracker.reset()
    assert tracker.angle_deg is None
    again = tracker.feed(_dirs(elev_deg=10.0), now=800.0)
    assert again is not None and abs(again - 10.0) < 1.0


def test_sweep_ends_at_90() -> None:
    tracker = VerticalAngleTracker()
    samples = int(RATE * 40.0)
    step = 90.0 / samples
    _run(tracker, [_dirs(elev_deg=index * step) for index in range(samples)], t0=900.0)
    assert tracker.angle_deg is not None and abs(tracker.angle_deg - 90.0) < 2.0


def test_step_90_to_0_snaps_to_rest() -> None:
    # Adaptive snap: a 90->0 step settles fast, not at the slow-tau pace.
    tracker = VerticalAngleTracker()
    _run(tracker, _hold(90.0, 1.0), t0=1000.0)
    _run(tracker, _hold(0.0, 0.5), t0=1010.0)
    assert tracker.angle_deg is not None and tracker.angle_deg < 10.0
    _run(tracker, _hold(0.0, 1.5), t0=1010.5)
    assert tracker.angle_deg is not None and tracker.angle_deg < 1.5


def test_anchored_upright_reads_90() -> None:
    tracker = VerticalAngleTracker(flat_deg=0.0, vertical_deg=87.0)
    _run(tracker, [AccelSample(-0.053, -0.006, -1.002)] * int(2.0 * RATE), t0=1100.0)
    assert tracker.angle_deg is not None and abs(tracker.angle_deg - 90.0) < 0.5


def test_midpoint_scales_linearly() -> None:
    tracker = VerticalAngleTracker(flat_deg=0.0, vertical_deg=87.0)
    _run(tracker, _hold(43.5, 2.0), t0=1200.0)
    assert tracker.angle_deg is not None and abs(tracker.angle_deg - 45.0) < 0.5


def test_below_flat_anchor_reads_zero() -> None:
    tracker = VerticalAngleTracker(flat_deg=1.5, vertical_deg=90.0)
    _run(tracker, _hold(1.0, 2.0), t0=1300.0)
    assert tracker.angle_deg == 0.0


def test_above_vertical_anchor_saturates_at_90() -> None:
    tracker = VerticalAngleTracker(flat_deg=0.0, vertical_deg=85.0)
    _run(tracker, _hold(90.0, 2.0), t0=1400.0)
    assert tracker.angle_deg == 90.0


def test_default_anchors_are_identity() -> None:
    tracker = VerticalAngleTracker()
    _run(tracker, _hold(45.0, 2.0), t0=1500.0)
    assert tracker.angle_deg is not None and abs(tracker.angle_deg - 45.0) < 0.5
