"""Golden-burst checks for ``colmi_codec.stress`` (the 0x37 log parser)."""

from __future__ import annotations

from colmi_codec import stress
from colmi_codec.packet import checksum


def _pkt(payload: list[int]) -> bytearray:
    """Build a 16-byte packet: cmd, then payload bytes, pad, crc."""
    p = bytearray(16)
    p[0] = stress.CMD_READ_STRESS
    for i, b in enumerate(payload):
        p[1 + i] = b
    p[15] = checksum(p)
    return p


def test_request_packet() -> None:
    p = stress.read_stress_packet()
    assert len(p) == 16, "request must be 16 bytes"
    assert p[0] == 55, f"cmd byte {p[0]}"
    assert p[1] == 0, "request has no payload"
    # checksum() sums the whole packet, CRC byte included (0 when computed).
    assert p[15] == sum(p[0:15]) & 255


def test_full_burst_slot_mapping() -> None:
    parser = stress.StressLogParser()

    # Header: 51 points, 30-minute slots.
    assert parser.parse(_pkt([0x00, 51, 30])) is None

    # Packet 1: byte 2 = start offset (0), 12 values in bytes 3..14.
    vals1 = list(range(1, 13))  # slots 0..11 -> 1..12
    assert parser.parse(_pkt([0x01, 0x00] + vals1)) is None

    # Packets 2..4: 13 values each in bytes 2..14.
    vals2 = list(range(20, 33))  # slots 12..24
    vals3 = [0] * 13  # slots 25..37 all zero (no samples)
    vals4 = list(range(40, 53))  # slots 38..50, trimmed to slot 47
    assert parser.parse(_pkt([0x02] + vals2)) is None
    assert parser.parse(_pkt([0x03] + vals3)) is None
    log = parser.parse(_pkt([0x04] + vals4))
    assert isinstance(log, stress.StressLog), f"expected StressLog, got {log!r}"

    assert len(log.values) == 48, f"48 slots, got {len(log.values)}"
    assert log.values[0:12] == vals1, "packet 1 -> slots 0..11"
    assert log.values[12:25] == vals2, "packet 2 -> slots 12..24"
    assert log.values[25:38] == [0] * 13, "packet 3 -> zero slots kept"
    assert log.values[38:48] == vals4[:10], "packet 4 -> slots 38..47 (trimmed)"

    samples = log.samples_with_times()
    assert samples[0] == (1, log.timestamp), "first sample at midnight"
    assert samples[-1] == (49, log.timestamp.replace(hour=23, minute=30)), (
        f"last slot 47 -> 23:30, got {samples[-1]}"
    )
    assert len(samples) == 12 + 13 + 10, f"non-zero slots only: {len(samples)}"
    # A sample time must land on a 30-minute boundary.
    mid = samples[12]
    assert mid[1].hour == 6 and mid[1].minute == 0 and mid[0] == 20, (
        f"slot 12 -> 06:00, got {mid}"
    )


def test_empty_answer_is_nodata() -> None:
    parser = stress.StressLogParser()
    res = parser.parse(_pkt([0xFF]))
    assert isinstance(res, stress.NoData), f"expected NoData, got {res!r}"


def test_parser_state_resets_after_completion_or_nodata() -> None:
    parser = stress.StressLogParser()
    parser.parse(_pkt([0x00, 51, 30]))
    parser.parse(_pkt([0x01, 0x00] + [7] * 12))
    # Ring answers "empty" mid-burst: parser must recover.
    assert isinstance(parser.parse(_pkt([0xFF])), stress.NoData)
    # Then a clean burst right after must not carry old values.
    parser.parse(_pkt([0x00, 51, 30]))
    parser.parse(_pkt([0x01, 0x00] + [0] * 12))
    parser.parse(_pkt([0x02] + [0] * 13))
    parser.parse(_pkt([0x03] + [0] * 13))
    log = parser.parse(_pkt([0x04] + [50] + [0] * 12))
    assert isinstance(log, stress.StressLog)
    # Packet 4 lands at slots 38..50; nothing from the aborted burst survives.
    assert log.values[0] == 0 and log.values[38] == 50, (
        f"clean re-parse: {log.values[38]}"
    )
    assert all(v == 0 for i, v in enumerate(log.values) if i != 38)
