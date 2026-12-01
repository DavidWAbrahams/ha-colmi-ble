"""
Colmi sleep history, big-data type ``0x27``.

The sleep log rides the "big-data" channel (see :mod:`big_data`), not the
16-byte command channel: a request is a single "days ago" byte wrapped in a
``bc 27`` frame, and the reply is a compact run of one or more *sessions*
(one per recorded night). Each session is a header followed by a sequence of
five-minute stage records, so a decoded night looks like textbook sleep
architecture: alternating light, deep and REM stages that together span the
session's start-to-end window.

The payload (already stripped of the ``bc 27 <len> <crc>`` header by the
reassembler) lays out as::

    <sessions: u8>
    repeat <sessions> times:
        <days ago: u8>
        <session bytes: u8>       # bytes of the start+end+stages region below
        <start: u16 LE>           # minutes after UTC midnight
        <end: u16 LE>             # minutes after UTC midnight
        repeat (session bytes - 4) / 2 times:
            <stage type: u8>      # see STAGE_LIGHT/DEEP/REM/AWAKE below
            <stage minutes: u8>   # 0 = ignore this record

The stage minutes of a session add up to the start-to-end span. A ``start``
greater than ``end`` means the night began before UTC midnight, so the
session's first stage is anchored a day earlier than the ``days ago`` offset
suggests. A ring with nothing recorded answers with a payload shorter than a
whole session, which parses to no sessions.

Verified on a real R09 with a recorded night (protocol doc, 2026-11): the
layout decodes correctly, and the reported stages sum exactly to the session
length.

Like the day-logs for temperature and stress, the payload carries no absolute
timestamps of its own beyond the ``days ago`` offset and the minutes-after-
midnight clock, so sessions are anchored to UTC midnight of the offset day
(the integration syncs the ring clock to UTC before reading).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import big_data, date_utils

logger = logging.getLogger(__name__)

# The four sleep stages the ring distinguishes. The wire values and their
# meaning are pinned by firmware observation: a real night decodes into
# plausible cycles with these labels.
STAGE_LIGHT = 0x02
STAGE_DEEP = 0x03
STAGE_REM = 0x04
STAGE_AWAKE = 0x05

# Wire stage value -> the stable label this integration reports. Kept in
# wire order so a consumer can enumerate every known stage.
STAGE_LABELS: dict[int, str] = {
    STAGE_LIGHT: "light",
    STAGE_DEEP: "deep",
    STAGE_REM: "rem",
    STAGE_AWAKE: "awake",
}

# Bytes a session header occupies in the payload before its stage records:
# days-ago (1) + session-bytes (1) + start u16 (2) + end u16 (2). The
# session-bytes field counts the start+end+stages region (see SESSION_BODY
# overhead below), which is four bytes plus two per stage.
SESSION_HEADER_LEN = 6
# The start + end timestamps the session-bytes count includes before stages.
SESSION_TIME_BYTES = 4
# Each stage record is a type byte and a minutes byte.
STAGE_RECORD_LEN = 2
# A session must claim at least its start+end timestamps to be usable.
MIN_SESSION_BYTES = SESSION_TIME_BYTES

# Request payloads: the current day, versus completed days.
REQUEST_TODAY = 0

MINUTES_PER_DAY = 1440


def read_sleep_packet(days_ago: int = REQUEST_TODAY) -> bytearray:
    """
    Build the ``bc 27`` request for sleep recorded ``days_ago`` before today.

    The big-data payload is the single day-offset byte; ``0`` asks for the
    current day (the only one that yields the in-progress night while sleeping).
    """
    return big_data.build_request(
        big_data.TYPE_SLEEP, bytearray([days_ago & 0xFF])
    )


@dataclass(frozen=True)
class SleepStage:
    """One stage inside a sleep session, already anchored to wall-clock time."""

    type: int
    start_time: datetime
    end_time: datetime

    @property
    def label(self) -> str | None:
        """The reported label for this stage, or None for an unknown type."""
        return STAGE_LABELS.get(self.type)

    @property
    def duration_sec(self) -> int:
        """How long this stage runs, in whole seconds."""
        return int((self.end_time - self.start_time).total_seconds())


@dataclass
class SleepSession:
    """
    One decoded night from the ``bc 27`` history.

    ``start_time``/``end_time`` are the session's window (UTC). ``stages`` are
    the per-stage records, in order, each with its own anchored time window.
    """

    start_time: datetime
    end_time: datetime
    stages: list[SleepStage] = field(default_factory=list)

    def stage_at(self, when: datetime) -> SleepStage | None:
        """
        Return the stage covering ``when``, or None if outside any stage.

        Stages are checked in time order; the last one that begins at or before
        ``when`` and still extends past it wins, so boundary moments resolve to
        the stage that contains them.
        """
        match: SleepStage | None = None
        for stage in self.stages:
            if stage.start_time <= when < stage.end_time:
                match = stage
                # Stages run in order, but keep scanning: a zero-minute gap
                # between records could put a later stage in range too.
        return match


def parse_sleep_sessions(payload: bytes | bytearray) -> list[SleepSession]:
    """
    Decode a ``bc 27`` reply payload into one :class:`SleepSession` per night.

    ``payload`` is the big-data frame's contents, already stripped of its
    ``bc 27 <len> <crc>`` header. A payload too short to hold even one session
    header (the ring's "nothing recorded" answer) yields an empty list.
    """
    if len(payload) < 1 + SESSION_HEADER_LEN:
        logger.debug("sleep reply too short to hold a session (%d bytes)", len(payload))
        return []

    sessions: list[SleepSession] = []
    count = payload[0]
    index = 1
    start_of_today = date_utils.start_of_day(date_utils.now())

    for _ in range(count):
        # A truncated tail (fewer bytes left than a session header needs) ends
        # the walk: the ring promised more than it sent, and the remainder is
        # not decodable.
        if index + SESSION_HEADER_LEN > len(payload):
            logger.debug("sleep reply truncated before a promised session")
            break
        days_ago = payload[index]
        session_bytes = payload[index + 1]
        start_min = payload[index + 2] | (payload[index + 3] << 8)
        end_min = payload[index + 4] | (payload[index + 5] << 8)

        if session_bytes < MIN_SESSION_BYTES:
            # The session claims fewer bytes than its own start+end timestamps;
            # the length byte is corrupt, and there is no reliable way to
            # resynchronise mid-stream, so stop rather than misparse the tail.
            logger.debug("sleep session claims an impossible length %d", session_bytes)
            break

        midnight = start_of_today - timedelta(days=days_ago)
        # A start that runs past the end means the night began before this
        # midnight, so anchor the session (and its first stage) a day earlier.
        if start_min > end_min:
            start_dt = midnight + timedelta(minutes=start_min - MINUTES_PER_DAY)
        else:
            start_dt = midnight + timedelta(minutes=start_min)
        end_dt = midnight + timedelta(minutes=end_min)
        # Stage records begin after the six-byte header and fill the rest of
        # the session_bytes region (which already counted the four time bytes).
        stages_start = index + SESSION_HEADER_LEN
        stage_bytes = session_bytes - SESSION_TIME_BYTES
        sessions.append(
            _build_session(start_dt, end_dt, payload, stages_start, stage_bytes)
        )

        # Advance past this session: the two bytes (days-ago + session-bytes)
        # plus the session_bytes region it describes.
        index += 2 + session_bytes

    return sessions


def _build_session(
    start_dt: datetime,
    end_dt: datetime,
    payload: bytes | bytearray,
    stages_start: int,
    stage_bytes: int,
) -> SleepSession:
    """
    Build one session from its anchored window and stage bytes.

    ``start_dt``/``end_dt`` are the session's already-anchored UTC window (the
    caller handles the before-midnight case). Stage records are read relative
    to ``start_dt``, each advancing a running clock by its minutes; a
    zero-minute record is skipped (it advances nothing and would otherwise
    produce empty stages).
    """
    stages: list[SleepStage] = []
    stage_clock = start_dt
    # Stages occupy the session's stage_bytes region, clamped to what arrived.
    end = min(stages_start + stage_bytes, len(payload))
    cursor = stages_start
    while cursor + STAGE_RECORD_LEN <= end:
        stage_type = payload[cursor]
        stage_minutes = payload[cursor + 1]
        cursor += STAGE_RECORD_LEN
        if stage_minutes <= 0:
            continue
        stage_end = stage_clock + timedelta(minutes=stage_minutes)
        stages.append(SleepStage(stage_type, stage_clock, stage_end))
        stage_clock = stage_end

    return SleepSession(start_time=start_dt, end_time=end_dt, stages=stages)
