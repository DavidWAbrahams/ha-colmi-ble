"""
Tests for the Colmi SpO2 daily-history codec (big-data 0x2A).

Covers the request frame (``bc 2a 01 00 <crc> <days ago>``), the 49-byte
reply block ``[days ago][24 x (min, max)]`` decoding into hourly samples
anchored to UTC midnight of the offset day, and the empty-answer shapes a
ring with no recorded history produces.
"""

from __future__ import annotations

from datetime import timedelta

from custom_components.colmi_ring.colmi_codec import big_data, date_utils, spo2


def _block(days_ago: int, pairs: list[tuple[int, int]]) -> bytes:
    assert len(pairs) == spo2.SLOTS_PER_DAY
    out = bytearray([days_ago])
    for lo, hi in pairs:
        out.extend([lo, hi])
    return bytes(out)


def _pairs_with(index: int, pair: tuple[int, int]) -> list[tuple[int, int]]:
    pairs = [(0, 0)] * spo2.SLOTS_PER_DAY
    pairs[index] = pair
    return pairs


def test_read_packet_frames_the_day_byte() -> None:
    """The request wraps the days-ago byte in a CRC-valid ``bc 2a`` frame."""
    frame = spo2.read_spo2_packet(0)
    assert frame[0] == big_data.LEAD
    assert frame[1] == big_data.TYPE_SPO2
    assert frame[2] == 1 and frame[3] == 0  # payload length 1, LE
    assert frame[big_data.HEADER_LEN :] == bytearray([0])
    crc = frame[4] | (frame[5] << 8)
    assert crc == big_data.crc16(bytearray([0]))


def test_parse_single_block_decodes_hourly_pairs() -> None:
    """One sampled hour decodes to its pair's mean at the right UTC hour."""
    payload = _block(0, _pairs_with(14, (95, 97)))
    logs = spo2.parse_spo2_blocks(payload)
    assert len(logs) == 1
    log = logs[0]
    assert log.timestamp == date_utils.start_of_day(date_utils.now())
    samples = log.samples_with_times()
    # Unsampled hours are skipped entirely; the sampled one reports its mean.
    assert len(samples) == 1
    value, ts = samples[0]
    assert value == 96
    assert ts == log.timestamp + timedelta(hours=14)


def test_parse_keeps_every_sampled_hour() -> None:
    """All sampled pairs survive parsing, oldest hour first."""
    pairs = _pairs_with(3, (97, 99))
    pairs[5] = (94, 94)
    payload = _block(0, pairs)
    samples = spo2.parse_spo2_blocks(payload)[0].samples_with_times()
    assert [v for v, _ in samples] == [98, 94]
    assert samples[0][1].hour == 3
    assert samples[1][1].hour == 5


def test_parse_multiple_blocks_rebase_each_day() -> None:
    """A multi-day payload yields one log per block, rebased by days-ago."""
    payload = _block(1, _pairs_with(2, (90, 92))) + _block(0, _pairs_with(2, (95, 97)))
    logs = spo2.parse_spo2_blocks(payload)
    assert len(logs) == 2
    today = date_utils.start_of_day(date_utils.now())
    assert logs[0].timestamp == today - timedelta(days=1)
    assert logs[1].timestamp == today


def test_parse_short_payload_is_empty() -> None:
    """A ring with no history answers empty/short; that parses to no logs."""
    assert spo2.parse_spo2_blocks(b"") == []
    assert spo2.parse_spo2_blocks(b"\x00\x60\x61") == []


def test_zero_only_block_has_no_samples() -> None:
    """A full block of (0, 0) pairs (ring never sampled) yields no samples."""
    logs = spo2.parse_spo2_blocks(_block(0, [(0, 0)] * spo2.SLOTS_PER_DAY))
    assert len(logs) == 1
    assert logs[0].samples_with_times() == []
