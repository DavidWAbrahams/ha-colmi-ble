"""
Today's-log future-slot zeroing for ``colmi_codec.hr``.

For *today's* log the ``heart_rates`` property zeroes future slots, but the
boundary math is off by one: the slot that has already started (and can hold the
ring's newest sample) is erased, delaying the HR sensor by a whole grid. These
vectors freeze the clock and assert the freshest sample survives.

The script monkeypatches ``hr.datetime`` and ``date_utils.now``; an autouse
fixture restores both so the frozen clock never leaks into other tests.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from colmi_codec import date_utils, hr
from colmi_codec.packet import checksum


class _FrozenDatetime(datetime):
    """datetime that answers now() from a fixed instant (constructor intact)."""

    frozen: datetime

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, ANN202
        return cls.frozen.astimezone(tz) if tz is not None else cls.frozen


@pytest.fixture(autouse=True)
def _restore_clock_globals() -> Iterator[None]:
    real_hr_datetime = hr.datetime  # type: ignore[attr-defined]
    real_date_utils_now = date_utils.now
    try:
        yield
    finally:
        hr.datetime = real_hr_datetime  # type: ignore[attr-defined]
        date_utils.now = real_date_utils_now


def _pkt(sub_type: int, body: list[int]) -> bytearray:
    p = bytearray(16)
    p[0] = hr.CMD_READ_HEART_RATE
    p[1] = sub_type
    for i, b in enumerate(body):
        p[2 + i] = b
    p[15] = checksum(p)
    return p


def _first_data_packet(ts: datetime, values: list[int]) -> bytearray:
    assert len(values) == 9
    body = list(struct.pack("<l", int(ts.timestamp()))) + values
    return _pkt(0x01, body)


def _data_packet(sub: int, values: list[int]) -> bytearray:
    assert len(values) == 13
    return _pkt(sub, values)


def _freeze(now: datetime) -> datetime:
    """Pin hr.py's and date_utils' clocks to ``now`` for one check."""
    _FrozenDatetime.frozen = now
    hr.datetime = _FrozenDatetime  # type: ignore[attr-defined]
    date_utils.now = lambda: now  # type: ignore[assignment]
    return now


def _log_filled_today(
    now: datetime, grid: int, samples: dict[int, int]
) -> hr.HeartRateLog:
    """Drive a today-anchored log with given per-slot samples to completion."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    parser = hr.HeartRateLogParser()

    top = max(samples, default=0)
    n_data = 1 if top <= 8 else (top - 9) // 13 + 2  # data packets incl. sub 1
    size = 1 + n_data
    assert size - 1 >= 1

    assert parser.parse(_pkt(0x00, [size, grid])) is None
    first = [samples.get(i, 0) for i in range(9)]
    out = parser.parse(_first_data_packet(midnight, first))
    if isinstance(out, hr.HeartRateLog):
        return out
    for sub in range(2, size):
        vals = [samples.get(9 + (sub - 2) * 13 + i, 0) for i in range(13)]
        out = parser.parse(_data_packet(sub, vals))
        if out is not None:
            assert isinstance(out, hr.HeartRateLog), f"parser returned {out!r}"
            return out
    raise AssertionError("log never completed")


def test_current_slot_sample_survives() -> None:
    """The in-progress slot (just past its boundary) must not be zeroed."""
    # 14:37 on a 60-min grid: slot 14 started at 14:00 and already holds the
    # ring's 14:00 sample. Slot 13 holds the older 13:00 sample.
    now = _freeze(datetime.now(tz=UTC).replace(hour=14, minute=37, second=0))
    log = _log_filled_today(now, grid=60, samples={13: 70, 14: 71})

    hr_rates = log.heart_rates
    assert hr_rates[13] == 70, f"13:00 sample lost: slot13={hr_rates[13]}"
    assert hr_rates[14] == 71, (
        "14:00 sample erased by the future-slot zeroing: "
        f"slot14={hr_rates[14]} (expected 71)"
    )
    # Slots that have genuinely not started must still be zeroed.
    assert all(v == 0 for v in hr_rates[15:]), (
        f"not-yet-started slots not zeroed: {hr_rates[15:18]}"
    )


def test_midnight_boundary() -> None:
    """At 00:00 the day's first slot has started; its sample must survive."""
    # 30 seconds past midnight: minutes_so_far() = 0 + 1, so the buggy //
    # divides 1 by the grid and zeroes slot 0 too - the whole day.
    now = _freeze(datetime.now(tz=UTC).replace(hour=0, minute=0, second=0))
    midnight = now.replace(second=30, microsecond=0)
    now = _freeze(midnight)
    log = _log_filled_today(now, grid=60, samples={0: 65})

    hr_rates = log.heart_rates
    assert hr_rates[0] == 65, (
        "00:00 sample erased at midnight: slot0="
        f"{hr_rates[0]} (expected 65); everything: {hr_rates[:3]}"
    )
    assert all(v == 0 for v in hr_rates[1:]), "future slots must stay zero"
