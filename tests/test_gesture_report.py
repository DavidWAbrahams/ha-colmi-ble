"""
Offline check of ``_accel_probe.report_camera_gesture``.

Running the probe needs a real ring, but deciding what a capture *means* is pure
logic over a packet list. This feeds the reporter synthetic captures for each
firmware behaviour it has to tell apart - most importantly "the firmware has no
camera-button gesture" versus "the gesture works, but RAW mode silences it".

The probe is imported by path (its only third-party dependency, ``bleak``, is
present) rather than copied, so the check keeps testing the real reporter.
"""

from __future__ import annotations

import importlib.util
import sys
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load_probe() -> Any:
    path = _ROOT / "scripts" / "_accel_probe.py"
    spec = importlib.util.spec_from_file_location("_accel_probe", path)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load_probe()

GESTURE = bytes([probe.CMD_CAMERA_GESTURE, 0x04, 0x06])


def _capture(
    alone: int,
    with_raw: int | None,
    *,
    alone_disabled: int = 0,
    with_raw_disabled: int = 0,
) -> Any:
    """A capture whose gesture windows hold the given numbers of 0x02 packets."""
    capture = probe.Capture()
    clock = 1000.0

    def phase(label: str, seconds: float, gestures: int | None) -> None:
        nonlocal clock
        capture.marks.append((clock, label))
        for index in range(gestures or 0):
            capture.packets.append(
                probe.Packet(
                    t=clock + 0.5 + index * 0.1, data=GESTURE, char="6e400003"
                ),
            )
        clock += seconds

    phase("passive", 5, 0)
    phase("gesture_alone_on", 12, alone)
    phase("gesture_alone_off", 6, alone_disabled)
    phase("raw_stream", 20, 0)
    if with_raw is not None:
        phase("gesture_with_raw_on", 12, with_raw)
        phase("gesture_with_raw_off", 6, with_raw_disabled)
    return capture


def _no_gesture_phase() -> Any:
    """A capture from a run that died before the gesture was ever armed."""
    capture = probe.Capture()
    capture.marks.append((1000.0, "passive"))
    capture.marks.append((1005.0, "raw_stream"))
    return capture


def _text(capture: Any) -> str:
    buf = StringIO()
    import contextlib

    with contextlib.redirect_stdout(buf):
        probe.report_camera_gesture(capture)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("capture", "expect"),
    [
        (_capture(3, 4), "coexists with RAW mode"),
        (_capture(3, 0), "mutually exclusive"),
        (_capture(0, 0), "no camera-button gesture at all"),
        (_capture(0, 2), "wrong way round"),
        (_capture(0, None), "inconclusive"),
        (_no_gesture_phase(), "(gesture phases not reached)"),
        (
            _capture(2, 1, alone_disabled=3, with_raw_disabled=4),
            "0x02 packets: 2 while enabled, 3 while disabled",
        ),
        (
            _capture(2, 1, alone_disabled=3, with_raw_disabled=4),
            "0x02 packets: 1 while enabled, 4 while disabled",
        ),
    ],
)
def test_report_camera_gesture(capture: Any, expect: str) -> None:
    assert expect in _text(capture)
