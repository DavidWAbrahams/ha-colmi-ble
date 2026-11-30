"""Run the multi-check harness scripts through pytest.

These scripts (R08 touch codec, motion reference parity, proximity-credit sim)
each bundle dozens of assertions behind a single ``main()`` or a top-level test
body. Rather than hand-transcribe hundreds of lines (which invites drift from
the reference capture they pin), we drive each script's own entry point and
require it to report success. The Home Assistant import chain is already stubbed
by ``conftest.py``, and each script guards its own bootstrap with
``if "custom_components.colmi_ring" not in sys.modules``, so the two cooperate.

``scripts/`` is not an importable package, so the directory is added to
``sys.path`` and the modules are imported by their file names (exactly as they
import one another, e.g. ``_handover_latency_probe`` does
``import _sticky_source_sim``).
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _load(name: str):
    """Import a scripts/ module fresh enough to have executed its checks."""
    if name in sys.modules:
        return importlib.reload(sys.modules[name])
    return importlib.import_module(name)


def test_r08_touch_codec_selftests() -> None:
    """``_r08_check.main()`` runs ~89 wire-frame and report-decode checks."""
    module = _load("_r08_check")
    assert module.main() == 0


def test_motion_reference_parity() -> None:
    """Parity of our motion codec against the reference web-app (no ring)."""
    module = _load("_motion_ref_parity")
    assert module.main([]) == 0


def test_proximity_credit_sim() -> None:
    """
    ``_sticky_source_sim`` asserts at import (no main): clamp fallbacks and the
    handover/flip-flop scenarios recreated from the field complaint.
    """
    _load("_sticky_source_sim")


def test_handover_latency_probe_runs() -> None:
    """Measurement probe: drives the sim's ``Credit`` and must not raise."""
    _load("_handover_latency_probe")


@pytest.mark.parametrize(
    ("opcode", "payload"),
    [
        (0x3B, [0x02, 0x00, 0x01, 0x02]),  # touchConfig(1, 2)
        (0x3B, [0x02, 0x01, 0x00, 0x00]),  # gestureOff
        (0x3B, [0x02, 0x02, 0x01, 0x01]),  # touchWake(1)
    ],
)
def test_r08_frame_dump_is_well_formed(opcode: int, payload: list[int]) -> None:
    """``_r08_frame_check`` prints the probe hex; the frames must stay 16 bytes
    with a byte-15 checksum equal to sum(bytes 0..14) & 0xFF."""
    module = _load("_r08_frame_check")
    packet = module.make_packet(opcode, bytearray(payload))
    assert len(packet) == 16
    assert packet[15] == sum(packet[:15]) & 0xFF
