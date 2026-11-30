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
