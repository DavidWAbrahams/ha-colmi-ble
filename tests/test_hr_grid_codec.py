"""Slot-grid handling for the daily heart-rate log (``colmi_codec.hr``).

The 0x15 header's byte 3 declares the slot grid in minutes, which varies by
firmware (R02 reports 5; the R08 reports its sampling interval). A coarse-grid
log stamped on a 5-min grid is the R08 HR bug; these vectors pin the grid.
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta

from colmi_codec import hr
from colmi_codec.packet import checksum


def _pkt(sub_type: int, body: list[int]) -> bytearray:
    """Build a 16-byte 0x15 packet: cmd, sub_type, body..., pad, crc."""
    p = bytearray(16)
    p[0] = hr.CMD_READ_HEART_RATE
    p[1] = sub_type
    for i, b in enumerate(body):
        p[2 + i] = b
    p[15] = checksum(p)
    return p


def _header(size: int, grid: int) -> bytearray:
    """sub_type 0 header: byte 2 = total packet count, byte 3 = grid minutes."""
    return _pkt(0x00, [size, grid])


def _data_packet(sub: int, values: list[int]) -> bytearray:
    """Data packets after the first carry 13 values in bytes 2..14."""
    assert len(values) == 13
    return _pkt(sub, values)


def _first_data_packet(ts: datetime, values: list[int]) -> bytearray:
    """First data packet: 4-byte LE timestamp in bytes 2..5, 9 values in 6..14."""
    assert len(values) == 9
    body = list(struct.pack("<l", int(ts.timestamp()))) + values
    return _pkt(0x01, body)


def _yesterday_midnight() -> datetime:
    today = datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=1)


def test_r08_10min_grid() -> None:
    """An R08 10-min log must stamp slots 10 minutes apart, not 5."""
    parser = hr.HeartRateLogParser()
    midnight = _yesterday_midnight()

    size = 12  # header + 11 data packets; 9 + 10*13 = 139 slots of 144
    assert parser.parse(_header(size, grid=10)) is None
    assert parser.range == 10

    values = [0] * 9
    values[3] = 62  # slot 3 -> 00:30
    assert parser.parse(_first_data_packet(midnight, values)) is None

    log = None
    for sub in range(2, size):
        vals = [0] * 13
        if sub == 6:
            # slot = 9 + (6-2)*13 + 0 = 61 -> 10:10
            vals[0] = 71
        if sub == 7:
            # slot = 9 + 65 = 74 -> 12:20 (last sample of the day so far)
            vals[0] = 68
        log = parser.parse(_data_packet(sub, vals))
        if log is not None:
            assert sub == size - 1, "parser terminated early"
            break
    assert isinstance(log, hr.HeartRateLog), f"expected HeartRateLog, got {log}"
    assert log.range == 10, f"grid lost: {log.range}"

    timed = {ts: bpm for bpm, ts in log.heart_rates_with_times() if bpm > 0}
    assert timed == {
        midnight + timedelta(minutes=30): 62,
        midnight + timedelta(minutes=610): 71,  # 10:10
        midnight + timedelta(minutes=740): 68,  # 12:20
    }, f"slot timestamps wrong: {sorted(timed.items())}"


def test_bridge_60min_golden() -> None:
    """R08-Access-Bridge golden vectors: 2-packet 60-min-grid log."""
    parser = hr.HeartRateLogParser()
    # Their header: 15 00 02 3C ... (2 packets, 60-minute grid)
    assert parser.parse(bytearray.fromhex("1500023C000000000000000000000053")) is None
    assert parser.range == 60
    # sub_type 1 is the last of the 2 packets, so it must terminate.
    result = parser.parse(bytearray.fromhex("1501802A546A46470000000000000000 0B"))
    assert isinstance(result, hr.HeartRateLog), f"expected HeartRateLog, got {result}"
    timed = [(bpm, ts) for bpm, ts in result.heart_rates_with_times() if bpm > 0]
    assert [bpm for bpm, _ in timed] == [70, 71], f"values wrong: {timed}"
    t0, t1 = (ts for _, ts in timed)
    assert t1 - t0 == timedelta(minutes=60), f"60-min grid lost: {t1 - t0}"


def test_r02_5min_golden() -> None:
    """The legacy R02 header (grid byte 5) keeps the historical 288/5-min grid."""
    parser = hr.HeartRateLogParser()
    assert (
        parser.parse(
            bytearray(b"\x15\x00\x18\x05\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x002")
        )
        is None
    )
    assert parser.range == 5

    midnight = _yesterday_midnight()
    size = 0x18
    vals = [0] * 9
    vals[0] = 65  # slot 0 -> 00:00
    assert parser.parse(_first_data_packet(midnight, vals)) is None
    log = None
    for sub in range(2, size):
        vals = [0] * 13
        if sub == 3:
            vals[10] = 77  # slot = 9 + 13 + 10 = 32 -> 02:40
        log = parser.parse(_data_packet(sub, vals))
        if log is not None:
            break
    assert isinstance(log, hr.HeartRateLog), f"expected HeartRateLog, got {log}"
    assert log.range == 5
    assert len(log.heart_rates) == 288, "R02 day must stay 288 slots"
    timed = {ts: bpm for bpm, ts in log.heart_rates_with_times() if bpm > 0}
    assert timed[midnight] == 65
    assert timed[midnight + timedelta(minutes=160)] == 77


def test_implausible_range_falls_back() -> None:
    parser = hr.HeartRateLogParser()
    assert parser.parse(_header(size=24, grid=0)) is None
    assert parser.range == 5, "grid 0 must fall back to the legacy 5-min grid"
