"""Checks for the R09-family timed raw stream (0x69 type 13) codec + gate.

Covers the parts that need no ring: the start/stop frames, the packet decode
(layout, bounds, negative axes), and the model-name gate deciding which stream
generation a ring gets. Behaviour that needs a ring belongs to the field probe.
"""

from __future__ import annotations

import pytest

from custom_components.colmi_ring.colmi_codec import motion
from custom_components.colmi_ring.const import (
    realtime_vertical_slot,
    supports_realtime_motion_stream,
)


def _checksum(packet: bytearray) -> int:
    # Mirrors colmi_codec.packet.checksum: sum of the first 15 bytes.
    return sum(packet[:15]) & 0xFF


def test_start_frame_shape() -> None:
    start = motion.get_realtime_stream_start_packet(120)
    # 69 0d 78 00 ...  (120 s little-endian), 16 bytes, valid checksum.
    assert start[0] == 0x69 and start[1] == 0x0D, start.hex()
    assert start[2] == 0x78 and start[3] == 0x00, start.hex()
    assert len(start) == 16
    assert start[-1] == _checksum(start), start.hex()


def test_start_duration_clamped() -> None:
    big = motion.get_realtime_stream_start_packet(65535)
    assert big[2] == 0xFF and big[3] == 0xFF, big.hex()
    low = motion.get_realtime_stream_start_packet(1)
    assert low[2] == 0x0A and low[3] == 0x00, low.hex()  # clamps up to 10 s
    high = motion.get_realtime_stream_start_packet(99999)
    assert high[2] == 0xFF and high[3] == 0xFF, high.hex()  # clamps to 65535 s


def test_stop_frame_shape() -> None:
    stop = motion.get_realtime_stream_stop_packet()
    # 69 06 04 ... - start type 6, action stop; the verified stop.
    assert stop[0] == 0x69 and stop[1] == 0x06 and stop[2] == 0x04, stop.hex()
    assert len(stop) == 16
    assert stop[-1] == _checksum(stop), stop.hex()


def _frame(
    *,
    ptype: int = 0x0D,
    error: int = 0,
    seq: int = 0,
    status: int = 0x61,
    opt_a: int = 1000,
    opt_b: int = 2000,
    ax: int = 0,
    ay: int = 0,
    az: int = 0,
) -> bytearray:
    """Build a 16-byte 0x69 type-13 packet from named fields."""
    pkt = bytearray(16)
    pkt[0] = 0x69
    pkt[1] = ptype
    pkt[2] = error
    pkt[3] = seq
    pkt[4] = status
    pkt[5] = opt_a & 0xFF
    pkt[6] = (opt_a >> 8) & 0xFF
    pkt[7] = opt_b & 0xFF
    pkt[8] = (opt_b >> 8) & 0xFF
    for offset, value in ((9, ax), (11, ay), (13, az)):
        raw = value & 0xFFFF
        pkt[offset] = raw & 0xFF
        pkt[offset + 1] = (raw >> 8) & 0xFF
    pkt[15] = _checksum(pkt)
    return pkt


def test_sample_axis_remap_and_signs() -> None:
    scale = motion.REALTIME_ACCEL_LSB_PER_G
    # _frame writes ax/ay/az to wire offsets 9/11/13; the decoder relabels them
    # so ax->x, ay->z (hole/vertical axis), az->y.
    sample = motion.parse_realtime_accel_packet(_frame(ax=1000, ay=-1000, az=20000))
    assert sample is not None
    assert abs(sample.x - 1000.0 / scale) < 1e-9, str(sample.x)
    assert abs(sample.y - 20000.0 / scale) < 1e-9, str(sample.y)
    assert abs(sample.z + 1000.0 / scale) < 1e-9, str(sample.z)


def test_finger_up_gravity_on_z() -> None:
    # Gravity is the middle slot: a ring held finger-up reads ~1 g on z, ~0 x/y.
    upright = motion.parse_realtime_accel_packet(_frame(ay=256))
    assert upright is not None
    assert abs(upright.z - 1.0) < 1e-9
    assert abs(upright.x) < 1e-12
    assert abs(upright.y) < 1e-12


def test_r08_first_slot_gravity_on_z() -> None:
    # R08: hole axis is the FIRST s16 slot (offset 9); vertical_slot=9 normalises
    # gravity onto z (x takes slot 11, y slot 13).
    r08 = motion.parse_realtime_accel_packet(_frame(ax=256), vertical_slot=9)
    assert r08 is not None
    assert abs(r08.z - 1.0) < 1e-9
    assert abs(r08.x) < 1e-12
    assert abs(r08.y) < 1e-12


def test_vertical_slot_table() -> None:
    assert realtime_vertical_slot("R08_5703") == 9
    assert realtime_vertical_slot("R09_5703") == 11
    assert realtime_vertical_slot(None) == 11


def test_s16_extremes() -> None:
    scale = motion.REALTIME_ACCEL_LSB_PER_G
    edge = motion.parse_realtime_accel_packet(_frame(ax=-32768, ay=32767, az=0))
    assert edge is not None
    assert edge.x == -32768.0 / scale
    assert edge.z == 32767.0 / scale


def test_at_rest_magnitude_about_1g() -> None:
    # A calibrated scale puts a resting ring (raw magnitude ~256) near 1 g.
    at_rest = motion.parse_realtime_accel_packet(_frame(ax=-63, ay=242, az=45))
    assert at_rest is not None
    assert abs(at_rest.magnitude_g - 0.993) < 0.01, f"{at_rest.magnitude_g:.3f} g"


def test_rejects_other_packets() -> None:
    hr = bytearray(_frame(ax=5, ay=5, az=5))
    hr[1] = 0x01  # HR real-time type, not 13
    assert motion.parse_realtime_accel_packet(hr) is None
    # Wrong type 14 (SpO2 pair) is not consumed as motion.
    assert motion.parse_realtime_accel_packet(_frame(ptype=0x0E)) is None
    # A truncated frame must not raise on the hot path.
    assert motion.parse_realtime_accel_packet(bytearray([0x69, 0x0D, 0x00])) is None


@pytest.mark.parametrize(
    "name", ["R08_5703", "R8_5703", "R09_5703"]
)
def test_gate_on(name: str) -> None:
    assert supports_realtime_motion_stream(name)


@pytest.mark.parametrize(
    "name",
    [
        "R2_ABCD",
        "R3_ABCD",
        "R6_ABCD",
        "R07",
        "R10_ABCD",
        "R11_ABCD",
        "R12_ABCD",
        "",
        None,
        "Colmi Ring",
        "09",
    ],
)
def test_gate_off(name: str | None) -> None:
    assert not supports_realtime_motion_stream(name)
