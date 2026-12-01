"""Checks for the sleep codec (``big_data`` + ``sleep``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from colmi_codec import big_data, date_utils, sleep

# Fixed clock for deterministic day anchoring: the codec anchors sessions to
# UTC midnight of date_utils.now(), so the test pins that to one instant.
NOW = datetime(2026, 11, 11, 10, 30, 0, tzinfo=UTC)
MIDNIGHT = datetime(2026, 11, 11, 0, 0, 0, tzinfo=UTC)


def _pin_now(monkeypatch) -> None:
    monkeypatch.setattr(date_utils, "now", lambda: NOW)


def _u16(value: int) -> list[int]:
    return [value & 0xFF, (value >> 8) & 0xFF]


def _session(days_ago: int, start_min: int, end_min: int, stages: list[tuple[int, int]]) -> list[int]:
    """Lay out one session: days-ago, byte-count, start u16, end u16, stages."""
    session_bytes = 4 + 2 * len(stages)
    body = [days_ago, session_bytes, *_u16(start_min), *_u16(end_min)]
    for stage_type, minutes in stages:
        body += [stage_type, minutes]
    return body


def test_request_frame() -> None:
    # A today request is the single payload byte 0 wrapped in a bc 27 frame.
    frame = sleep.read_sleep_packet(0)
    assert frame[0] == big_data.LEAD
    assert frame[1] == big_data.TYPE_SLEEP
    assert frame[2:4] == bytearray([0x01, 0x00])  # payload length 1
    crc = big_data.crc16(bytearray([0x00]))
    assert frame[4:6] == bytearray([crc & 0xFF, (crc >> 8) & 0xFF])
    assert frame[6] == 0x00
    # days_ago selects the single payload byte.
    assert sleep.read_sleep_packet(2)[6] == 0x02


def test_stage_labels() -> None:
    assert sleep.STAGE_LABELS[sleep.STAGE_LIGHT] == "light"
    assert sleep.STAGE_LABELS[sleep.STAGE_DEEP] == "deep"
    assert sleep.STAGE_LABELS[sleep.STAGE_REM] == "rem"
    assert sleep.STAGE_LABELS[sleep.STAGE_AWAKE] == "awake"


def test_empty_payload_yields_no_sessions(monkeypatch) -> None:
    _pin_now(monkeypatch)
    assert sleep.parse_sleep_sessions(b"") == []
    # The ring's short "nothing recorded" answer: a count with no session body.
    assert sleep.parse_sleep_sessions(bytearray([0x00])) == []
    # A session promised but its bytes never arrived.
    assert sleep.parse_sleep_sessions(bytearray([0x01, 0x00, 0x28])) == []


def test_single_session_decode(monkeypatch) -> None:
    _pin_now(monkeypatch)
    # start 120 (02:00) .. end 240 (04:00): stages sum to the 120-minute span.
    payload = bytearray([0x01, *_session(0, 120, 240, [
        (sleep.STAGE_LIGHT, 30),
        (sleep.STAGE_DEEP, 60),
        (sleep.STAGE_REM, 30),
    ])])
    sessions = sleep.parse_sleep_sessions(payload)
    assert len(sessions) == 1, f"expected one session, got {len(sessions)}"
    s = sessions[0]
    assert s.start_time == MIDNIGHT + timedelta(minutes=120)
    assert s.end_time == MIDNIGHT + timedelta(minutes=240)
    assert [st.label for st in s.stages] == ["light", "deep", "rem"]
    assert [st.duration_sec for st in s.stages] == [30 * 60, 60 * 60, 30 * 60]
    # Each stage begins where the previous ended.
    for prev, nxt in zip(s.stages, s.stages[1:], strict=False):
        assert nxt.start_time == prev.end_time
    # Stages sum exactly to the session span (sleep-architecture invariant).
    total = sum(st.duration_sec for st in s.stages)
    assert total == int((s.end_time - s.start_time).total_seconds())


def test_days_ago_and_overnight_anchor(monkeypatch) -> None:
    _pin_now(monkeypatch)
    # days_ago=1, and start>end (began before UTC midnight): the session and its
    # first stage are anchored a day before the offset day's midnight.
    payload = bytearray([0x01, *_session(1, 1380, 60, [
        (sleep.STAGE_LIGHT, 60),
        (sleep.STAGE_DEEP, 60),
        (sleep.STAGE_LIGHT, 60),
    ])])
    (s,) = sleep.parse_sleep_sessions(payload)
    # offset day = NOW - 1 day at midnight = 2026-11-10 00:00.
    offset_midnight = datetime(2026, 11, 10, 0, 0, 0, tzinfo=UTC)
    assert s.start_time == offset_midnight + timedelta(minutes=1380 - 1440)
    assert s.start_time == offset_midnight - timedelta(minutes=60)
    assert s.end_time == offset_midnight + timedelta(minutes=60)


def test_zero_minute_record_skipped(monkeypatch) -> None:
    _pin_now(monkeypatch)
    payload = bytearray([0x01, *_session(0, 100, 200, [
        (sleep.STAGE_DEEP, 50),
        (sleep.STAGE_AWAKE, 0),  # ignored: advances nothing
        (sleep.STAGE_LIGHT, 50),
    ])])
    (s,) = sleep.parse_sleep_sessions(payload)
    assert [st.label for st in s.stages] == ["deep", "light"]
    # The skipped record did not consume clock time: stages stay contiguous.
    assert s.stages[0].end_time == s.stages[1].start_time


def test_stage_at_selects_containing_window(monkeypatch) -> None:
    _pin_now(monkeypatch)
    payload = bytearray([0x01, *_session(0, 120, 240, [
        (sleep.STAGE_LIGHT, 30),
        (sleep.STAGE_DEEP, 60),
        (sleep.STAGE_REM, 30),
    ])])
    (s,) = sleep.parse_sleep_sessions(payload)
    # Mid-deep: 03:00.
    mid = s.stage_at(MIDNIGHT + timedelta(minutes=180))
    assert mid is not None and mid.label == "deep"
    # Boundary at a stage start resolves to the stage beginning there.
    edge = s.stage_at(MIDNIGHT + timedelta(minutes=150))
    assert edge is not None and edge.label == "deep"
    # Outside any window -> None.
    assert s.stage_at(MIDNIGHT + timedelta(minutes=300)) is None
    assert s.stage_at(MIDNIGHT + timedelta(minutes=60)) is None


def test_multiple_sessions_in_one_payload(monkeypatch) -> None:
    _pin_now(monkeypatch)
    payload = bytearray(
        [0x02]
        + _session(0, 120, 180, [(sleep.STAGE_DEEP, 60)])
        + _session(1, 120, 240, [(sleep.STAGE_LIGHT, 120)])
    )
    sessions = sleep.parse_sleep_sessions(payload)
    assert len(sessions) == 2, f"two sessions expected, got {len(sessions)}"
    assert sessions[0].stages[0].label == "deep"
    assert sessions[1].stages[0].label == "light"
    assert sessions[1].start_time < sessions[0].start_time
