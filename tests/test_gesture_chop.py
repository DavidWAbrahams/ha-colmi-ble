"""Offline checks for the hand-chop stream gesture.

The chop is a raised pose that becomes flat: the hole axis must be held above
the raised band to arm the gesture, then land below the flat band quickly (by
the flip's rate-scaled transition window) and stay there for the chop hold.
Simulated at 1 Hz (stock firmware) and 4 Hz (fast firmware).
"""

from __future__ import annotations

from custom_components.colmi_ring.colmi_codec.motion import AccelSample
from custom_components.colmi_ring.gestures import (
    GESTURE_CHOP,
    GESTURE_STILL,
    GestureEvent,
    StreamGestureDetector,
)

CHOP_HOLD_S = 2.0
# Long enough that the other stream gestures stay out of these captures, so
# every assertion below is about the chop alone.
OTHER_HOLD_S = 60.0

UP = AccelSample(0.0, 0.0, 1.0)  # hole axis vertical: elevation 90
SIDE = AccelSample(1.0, 0.0, 0.0)  # hole axis horizontal: elevation 0
MID = AccelSample(0.707, 0.0, 0.707)  # elevation ~45: the gap between bands


def _held(pose: AccelSample, seconds: float, rate: float) -> list[AccelSample]:
    """``seconds`` of one stationary pose at ``rate`` samples per second."""
    return [pose] * round(seconds * rate)


def _stream(
    detector: StreamGestureDetector,
    samples: list[AccelSample],
    rate: float,
    t0: float = 0.0,
) -> list[tuple[GestureEvent, float]]:
    """Feed samples spaced 1/rate apart; return ``(event, time)`` pairs."""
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


def _new_detector() -> StreamGestureDetector:
    return StreamGestureDetector(
        still_hold_s=OTHER_HOLD_S,
        flip_hold_s=OTHER_HOLD_S,
        raised_hold_s=OTHER_HOLD_S,
        chop_hold_s=CHOP_HOLD_S,
    )


def _chop_sequence(
    seconds_up: float, seconds_flat: float, rate: float
) -> list[AccelSample]:
    """Raised hold, instant drop (one shaking sample), flat hold."""
    shake = AccelSample(0.9, 0.0, 0.9)  # 1.27 g: the drop is never calm
    return _held(UP, seconds_up, rate) + [shake] + _held(SIDE, seconds_flat, rate)


def test_chop_fires_at_1hz() -> None:
    det = _new_detector()
    fired = _stream(det, _chop_sequence(4.0, 4.0, 1.0), rate=1.0)
    chops = _times_of(fired, GESTURE_CHOP)
    assert len(chops) == 1, f"times={chops}"
    event = _events_of(fired, GESTURE_CHOP)[0]
    assert event.hold_s >= CHOP_HOLD_S and event.angle_deg < 1.0, (
        f"hold_s={event.hold_s} angle_deg={event.angle_deg}"
    )
    assert not _times_of(fired, GESTURE_STILL), "no stillness event stole the capture"


def test_chop_fires_at_4hz() -> None:
    det = _new_detector()
    fired = _stream(det, _chop_sequence(4.0, 4.0, 4.0), rate=4.0)
    assert len(_times_of(fired, GESTURE_CHOP)) == 1


def test_flat_alone_is_not_a_chop() -> None:
    det = _new_detector()
    fired = _stream(det, _held(SIDE, 8.0, 1.0), rate=1.0)
    assert not _times_of(fired, GESTURE_CHOP)


def test_slow_lowering_is_not_a_chop() -> None:
    # 3 s parked at 45 degrees, inside the gap between bands, ages the window out.
    det = _new_detector()
    slow = _held(UP, 4.0, 1.0) + _held(MID, 3.0, 1.0) + _held(SIDE, 4.0, 1.0)
    fired = _stream(det, slow, rate=1.0)
    assert not _times_of(fired, GESTURE_CHOP)


def test_halfway_down_is_not_a_chop() -> None:
    det = _new_detector()
    fired = _stream(det, _held(UP, 4.0, 1.0) + _held(MID, 6.0, 1.0), rate=1.0)
    assert not _times_of(fired, GESTURE_CHOP)


def test_barely_raised_hand_cannot_chop() -> None:
    det = _new_detector()
    fired = _stream(det, _chop_sequence(1.0, 4.0, 1.0), rate=1.0)
    assert not _times_of(fired, GESTURE_CHOP)


def test_two_back_to_back_chops_both_fire() -> None:
    det = _new_detector()
    double = _chop_sequence(4.0, 4.0, 1.0) + _chop_sequence(4.0, 4.0, 1.0)
    fired = _stream(det, double, rate=1.0)
    assert len(_times_of(fired, GESTURE_CHOP)) == 2
