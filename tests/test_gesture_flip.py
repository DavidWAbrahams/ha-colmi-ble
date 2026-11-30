"""Offline checks for StreamGestureDetector's still / flip / raised-hand gestures.

Simulates the two stream gestures the way the real stream behaves -- 1 Hz (stock
R02 firmware) and 4 Hz (fast firmware) -- and checks stillness, flip, the
raised-hand elevation gate, the diagnostics MotionManager logs, and the pose
separation helper.
"""

from __future__ import annotations

from custom_components.colmi_ring.colmi_codec.motion import AccelSample
from custom_components.colmi_ring.gestures import (
    GESTURE_FLIP,
    GESTURE_RAISED_HAND,
    GESTURE_STILL,
    SOURCE_STREAM,
    GestureEvent,
    StreamGestureDetector,
    _separation_deg,
)

HOLD_S = 2.0
RAISED_HOLD_S = 4.0

UP = AccelSample(0.0, 0.0, 1.0)  # palm up
DOWN = AccelSample(0.0, 0.0, -1.0)  # palm down: 180 degrees from UP
SIDE = AccelSample(1.0, 0.0, 0.0)  # 90 degrees from both palm poses
WAVE_A = AccelSample(0.9, 0.0, 0.9)  # |a| = 1.27 g: clearly accelerating
WAVE_B = AccelSample(-0.9, 0.0, -0.9)  # alternates so nothing ever settles


def _held(pose: AccelSample, seconds: float, rate: float) -> list[AccelSample]:
    return [pose] * round(seconds * rate)


def _waving(seconds: float, rate: float) -> list[AccelSample]:
    """``seconds`` of shaking: alternating vectors that never settle down."""
    return [
        WAVE_A if index % 2 == 0 else WAVE_B for index in range(round(seconds * rate))
    ]


def _stream(
    detector: StreamGestureDetector,
    samples: list[AccelSample],
    rate: float,
    t0: float = 0.0,
) -> list[tuple[GestureEvent, float]]:
    fired: list[tuple[GestureEvent, float]] = []
    dt = 1.0 / rate
    for index, sample in enumerate(samples):
        now = t0 + index * dt
        fired.extend((event, now) for event in detector.feed(sample, now=now))
    return fired


def _times_of(fired: list[tuple[GestureEvent, float]], gesture: str) -> list[float]:
    return [now for event, now in fired if event.gesture == gesture]


def _events_of(
    fired: list[tuple[GestureEvent, float]], gesture: str
) -> list[GestureEvent]:
    return [event for event, _ in fired if event.gesture == gesture]


def test_stillness_arms_holds_and_rearms() -> None:
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    fired = _stream(
        detector,
        _held(UP, 6.0, 1.0) + _waving(3.0, 1.0) + _held(UP, 4.0, 1.0),
        rate=1.0,
    )
    stills = _times_of(fired, GESTURE_STILL)
    # One event per calm episode, HOLD_S in, re-armed by motion.
    assert len(stills) == 2, f"times={stills}"
    assert abs(stills[0] - HOLD_S) < 1e-9, f"first={stills[:1]}"
    assert abs(stills[1] - 11.0) < 1e-9, f"times={stills}"
    assert not _times_of(fired, GESTURE_FLIP), "no flip without a pose change"


def test_flip_fires_at_1hz_with_payload() -> None:
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    fired = _stream(
        detector,
        _held(UP, 3.0, 1.0) + _waving(1.0, 1.0) + _held(DOWN, 3.0, 1.0),
        rate=1.0,
    )
    flips = _times_of(fired, GESTURE_FLIP)
    assert len(flips) == 1, f"times={flips}"
    flip = _events_of(fired, GESTURE_FLIP)[0]
    assert flip.source == SOURCE_STREAM and abs(flip.angle_deg - 180.0) < 1e-9
    assert abs(flip.hold_s - HOLD_S) < 1e-9
    assert abs(flips[0] - 6.0) < 1e-9, f"t={flips[0]}"


def test_slow_rotation_does_not_flip() -> None:
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    fired = _stream(
        detector,
        _held(UP, 3.0, 1.0) + _waving(8.0, 1.0) + _held(DOWN, 3.0, 1.0),
        rate=1.0,
    )
    assert not _times_of(fired, GESTURE_FLIP)


def test_no_flip_across_stream_gap() -> None:
    # A stream gap (reconnect) makes the transition unknowable.
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    fired = _stream(detector, _held(UP, 3.0, 1.0), rate=1.0)
    fired += _stream(detector, _held(DOWN, 3.0, 1.0), rate=1.0, t0=23.0)
    assert not _times_of(fired, GESTURE_FLIP)


def test_back_to_back_flips_both_fire() -> None:
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    fired = _stream(
        detector,
        _held(UP, 3.0, 1.0)
        + _waving(1.0, 1.0)
        + _held(DOWN, 3.0, 1.0)
        + _waving(1.0, 1.0)
        + _held(UP, 3.0, 1.0),
        rate=1.0,
    )
    flips = _times_of(fired, GESTURE_FLIP)
    assert (
        len(flips) == 2 and abs(flips[0] - 6.0) < 1e-9 and abs(flips[1] - 10.0) < 1e-9
    ), f"times={flips}"


def test_flip_fires_at_4hz() -> None:
    # The fixed 1 s transition floor binds instead of the dt term.
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    fired = _stream(
        detector,
        _held(UP, 2.5, 4.0) + _waving(0.5, 4.0) + _held(DOWN, 2.5, 4.0),
        rate=4.0,
    )
    assert len(_times_of(fired, GESTURE_FLIP)) == 1


def test_orthogonal_poses_never_flip() -> None:
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    fired = _stream(
        detector,
        _held(UP, 3.0, 1.0)
        + _waving(1.0, 1.0)
        + _held(SIDE, 3.0, 1.0)
        + _waving(1.0, 1.0)
        + _held(DOWN, 3.0, 1.0),
        rate=1.0,
    )
    assert not _times_of(fired, GESTURE_FLIP)


def test_stream_diagnostics() -> None:
    # The once-per-session log MotionManager reads: sample rate + rest magnitude.
    detector = StreamGestureDetector(still_hold_s=HOLD_S, flip_hold_s=HOLD_S)
    _stream(detector, _held(UP, 3.0, 1.0), rate=1.0)
    rate_hz = detector.sample_rate_hz
    magnitude = detector.rest_magnitude_g()
    assert rate_hz is not None and 0.9 <= rate_hz <= 1.1, f"rate={rate_hz}"
    assert magnitude is not None and 0.9 <= magnitude <= 1.2, f"magnitude={magnitude}"


def test_separation_keeps_full_range() -> None:
    # Regression: pose separation must NOT fold 180 deg to 0 the way the old
    # abs()-based angle helper did -- a palm flip *is* that 180 degrees.
    assert abs(_separation_deg(UP, DOWN) - 180.0) < 1e-9
    assert abs(_separation_deg(UP, SIDE) - 90.0) < 1e-6


def test_raised_hand_fires_with_payload() -> None:
    # The stillness gesture plus an elevation gate: UP reads 90, SIDE reads 0.
    detector = StreamGestureDetector(
        still_hold_s=10.0, flip_hold_s=HOLD_S, raised_hold_s=RAISED_HOLD_S
    )
    fired = _stream(detector, _held(UP, 6.0, 1.0), rate=1.0)
    raised = _times_of(fired, GESTURE_RAISED_HAND)
    assert len(raised) == 1 and abs(raised[0] - RAISED_HOLD_S) < 1e-9, f"times={raised}"
    event = _events_of(fired, GESTURE_RAISED_HAND)[0]
    assert (
        abs(event.angle_deg - 90.0) < 1e-6 and abs(event.hold_s - RAISED_HOLD_S) < 1e-6
    )


def test_calm_but_flat_is_not_raised() -> None:
    detector = StreamGestureDetector(
        still_hold_s=10.0, flip_hold_s=HOLD_S, raised_hold_s=RAISED_HOLD_S
    )
    fired = _stream(detector, _held(SIDE, 8.0, 1.0), rate=1.0)
    assert not _times_of(fired, GESTURE_RAISED_HAND)


def test_lowering_hand_rearms_the_gesture() -> None:
    # The second raise earns its own full hold, not time banked from the first.
    detector = StreamGestureDetector(
        still_hold_s=10.0, flip_hold_s=HOLD_S, raised_hold_s=RAISED_HOLD_S
    )
    fired = _stream(
        detector,
        _held(UP, 3.0, 1.0) + _held(SIDE, 6.0, 1.0) + _held(UP, 6.0, 1.0),
        rate=1.0,
    )
    raised = _times_of(fired, GESTURE_RAISED_HAND)
    assert len(raised) == 1 and abs(raised[0] - 13.0) < 1e-9, f"times={raised}"


def test_shaking_hand_never_raises() -> None:
    # Negative: a shaking hand is not calm, however high it points.
    detector = StreamGestureDetector(
        still_hold_s=10.0, flip_hold_s=HOLD_S, raised_hold_s=RAISED_HOLD_S
    )
    fired = _stream(detector, _waving(8.0, 1.0), rate=1.0)
    assert not _times_of(fired, GESTURE_RAISED_HAND)
