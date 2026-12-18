"""
Colmi all-day blood-oxygen (SpO2) monitoring preference, command 0x2C.

This is the toggle that decides whether the ring samples a blood-oxygen value
into its day at all - and therefore whether any SpO2 ``big-data`` history
(type ``0x2A``, see :mod:`big_data`) exists for the SpO2 sensor to read. It is
a normal 16-byte command on the main channel, not a big-data frame.

Like the ``0x38`` HRV preference and unlike the ``0x3A`` temperature one, it
carries no extra sub-type byte: read with ``[0x01]`` and write with
``[0x02, enable]``. The answer's byte 2 is ``0x01`` when on; the ring answers
the write with the same frame as a read, so that byte is its own confirmation
of the new state.

The ring fixes the sampling cadence itself (observed at about one value per
hour); there is no interval byte in any verified ``0x2C`` frame, so - like HRV
- the preference exposes only the on/off flag.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import big_data, date_utils
from .packet import make_packet

logger = logging.getLogger(__name__)

CMD_AUTO_SPO2_PREF = 44  # 0x2C
PREF_READ = 0x01
PREF_WRITE = 0x02


def read_spo2_pref_packet() -> bytearray:
    """Ask the ring whether all-day blood-oxygen monitoring is enabled."""
    return make_packet(CMD_AUTO_SPO2_PREF, bytearray([PREF_READ]))


def write_spo2_pref_packet(enabled: bool) -> bytearray:
    """Turn the ring's all-day blood-oxygen monitoring (and history) on/off."""
    return make_packet(
        CMD_AUTO_SPO2_PREF, bytearray([PREF_WRITE, 0x01 if enabled else 0x00])
    )


def parse_spo2_pref_reply(packet: bytearray) -> bool:
    """
    Read the enable byte of a 0x2C answer (read reply or write echo).

    Byte 2 == 0x01 means on, mirroring the other no-sub-type auto-monitor
    commands: there is no sub-type byte to shift the flag further along.
    """
    raw = packet[2]
    if raw not in (0x00, 0x01):
        logger.warning(
            "Unexpected value in blood-oxygen preference byte %s, defaulting to false",
            raw,
        )
    return raw == 0x01


# --------------------------------------------------------------------------
# Daily SpO2 history: big-data type 0x2A
# --------------------------------------------------------------------------
#
# The blood-oxygen log rides the "big-data" channel (see :mod:`big_data`) like
# the temperature and sleep histories: a request is a single "days ago" byte
# wrapped in a ``bc 2a`` frame, and the reply is one 49-byte *block* per
# requested day:
#
#     ``<days ago> <24 x (min, max)>``
#
# Each of the 24 pairs is one whole hour of the UTC day (paired slot 0 =
# 00:00-00:59, ..., slot 23 = 23:00-23:59) with the ring's low and high
# readings in percent; a ``(0, 0)`` pair means "no sample" (the ring only
# samples when worn and its SpO2 monitoring is on). Field-captured real
# replies decode a pair such as ``(95, 97)`` to 96% - the ring app reports the
# mean of the pair, which is what :meth:`Spo2Log.samples_with_times` returns.
# A ring that has never sampled answers with a short or empty payload, which
# parses to no logs.
#
# Like the temperature day log, the block carries no timestamps of its own
# beyond the ``days ago`` offset, so the hourly slots are anchored to UTC
# midnight of the offset day (the integration syncs the ring clock to UTC
# before reading).

SLOTS_PER_DAY = 24
PAIR_LEN = 2
# One block per day, laid out as [days ago][24 x (min, max)].
BLOCK_LEN = 1 + SLOTS_PER_DAY * PAIR_LEN
# Request payloads: today's block.
REQUEST_TODAY = 0


def read_spo2_packet(days_ago: int = REQUEST_TODAY) -> bytearray:
    """
    Build the ``bc 2a`` request for a day ``days_ago`` before today.

    The big-data payload is the single day-offset byte; ``0`` asks for the
    current UTC day (the only one that yields today's in-progress block).
    """
    return big_data.build_request(big_data.TYPE_SPO2, bytearray([days_ago & 0xFF]))


@dataclass
class Spo2Log:
    """
    Blood-oxygen (min, max) pairs for one UTC day, one pair per hour.

    ``pairs`` holds the ring's raw bytes (0 meaning no sample) and
    ``timestamp`` is the start of the day the pairs begin at (UTC).
    """

    pairs: list[tuple[int, int]]
    timestamp: datetime

    def samples_with_times(self) -> list[tuple[int, datetime]]:
        """(percent, start-of-hour) pairs for sampled hours, oldest first."""
        out: list[tuple[int, datetime]] = []
        for i, (lo, hi) in enumerate(self.pairs):
            if lo == 0 and hi == 0:
                continue
            value = round((lo + hi) / 2) if lo and hi else (lo or hi)
            out.append((value, self.timestamp + timedelta(hours=i)))
        return out


def parse_spo2_blocks(payload: bytes | bytearray) -> list[Spo2Log]:
    """
    Decode a ``bc 2a`` reply payload into one :class:`Spo2Log` per day.

    The payload is a run of :data:`BLOCK_LEN`-byte blocks; a short payload
    (a ring with nothing recorded answers empty) yields an empty list. Each
    block's ``days ago`` byte rebases its hours to the right UTC day.
    """
    logs: list[Spo2Log] = []
    if len(payload) < BLOCK_LEN:
        logger.debug("SpO2 reply carries no full block (%d bytes)", len(payload))
        return logs
    start_of_today = date_utils.start_of_day(date_utils.now())
    for offset in range(0, len(payload) - BLOCK_LEN + 1, BLOCK_LEN):
        block = payload[offset : offset + BLOCK_LEN]
        days_ago = block[0]
        pairs = [(block[1 + 2 * i], block[2 + 2 * i]) for i in range(SLOTS_PER_DAY)]
        logs.append(
            Spo2Log(
                pairs=pairs,
                timestamp=start_of_today - timedelta(days=days_ago),
            )
        )
    return logs
