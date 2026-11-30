"""Real-time (0x69/0x6A) codec checks: start sub-bytes and 0x6A parse."""

from __future__ import annotations

from colmi_codec import real_time as rt


def _frame(prefix: list[int]) -> bytearray:
    """Whole-frame prefix (cmd byte first) padded to 16 bytes + checksum."""
    packet = bytearray(16)
    for i, b in enumerate(prefix):
        packet[i] = b
    packet[15] = sum(packet[:15]) & 0xFF
    return packet


def test_parse_stop_reading_value() -> None:
    # [6A, kind=10, value=47, error=0] -> Reading(47)
    ok = _frame([106, 10, 47, 0])
    assert rt.parse_stop_reading(ok) == rt.Reading(
        kind=rt.RealTimeReading.HRV, value=47
    )


def test_parse_stop_reading_error() -> None:
    # [6A, kind=10, value=0, error=1] -> ReadingError(1) ("not worn")
    err = _frame([106, 10, 0, 1])
    assert rt.parse_stop_reading(err) == rt.ReadingError(
        kind=rt.RealTimeReading.HRV, code=1
    )


def test_parse_stop_reading_zero() -> None:
    # [6A, kind=0, value=0, error=0] -> Reading(0) ("no value")
    zero = _frame([106, 10, 0, 0])
    assert rt.parse_stop_reading(zero) == rt.Reading(
        kind=rt.RealTimeReading.HRV, value=0
    )


def test_parse_stop_reading_unknown_kind_is_none() -> None:
    # Unknown kind -> None (ignored, must not raise in dispatch)
    weird = _frame([106, 99, 5, 0])
    assert rt.parse_stop_reading(weird) is None


def test_start_packet_sub_bytes() -> None:
    assert rt.get_start_packet(rt.RealTimeReading.HEART_RATE)[2] == rt.Action.START
    assert (
        rt.get_start_packet(rt.RealTimeReading.HRV)[2]
        == rt.VENDOR_START_SUBTYPE
        == 0x25
    )
