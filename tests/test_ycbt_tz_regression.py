"""
Ring-clock-domain regression for YCBT history timestamps (the DST bug).

Record timestamps and watermarks live in the ring's own domain ("local wall
clock read as UTC"), so a host DST transition must neither re-date old records
nor fake a "future" watermark. ``_ring_ms_to_dt`` must apply the zone's rules
for the *record's* date, not the host's current offset.

The HA ``util.dt`` shim installed by conftest is zoneinfo-backed, so the DST
math under test is genuine.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.colmi_ring.ycbt_api import (
    HWM_FUTURE_SKEW_S,
    _hwm_is_future,
    _ring_ms_to_dt,
    _ring_now_ms,
)

ZONE = ZoneInfo("America/Los_Angeles")

# Wall-clock stamps around the 2026 US DST transitions (PST -08:00 / PDT -07:00).
# The old bug applied one offset to every record; these must now carry the offset
# that was in effect *at each record's wall time*.
_DST_CASES = [
    (datetime(2026, 3, 7, 10, 0), -8 * 3600, "before spring-forward"),
    (datetime(2026, 3, 8, 10, 0), -7 * 3600, "after spring-forward"),
    (datetime(2026, 10, 31, 10, 0), -7 * 3600, "before fall-back"),
    (datetime(2026, 11, 1, 10, 0), -8 * 3600, "after fall-back"),
]


@pytest.mark.parametrize(("wall", "expect_off", "label"), _DST_CASES)
def test_offset_is_per_record(wall: datetime, expect_off: int, label: str) -> None:
    ring_ms = int(wall.replace(tzinfo=UTC).timestamp() * 1000)
    aware = _ring_ms_to_dt(ring_ms)
    off = int(aware.utcoffset().total_seconds())
    assert off == expect_off and aware.replace(tzinfo=None) == wall, label


def test_ambiguous_fall_back_resolves_to_first_occurrence() -> None:
    # The repeated wall time resolves to the first (daylight) occurrence.
    amb = _ring_ms_to_dt(
        int(datetime(2026, 11, 1, 1, 30).replace(tzinfo=UTC).timestamp() * 1000)
    )
    assert amb.utcoffset() == timedelta(hours=-7)


def test_ring_now_maps_to_real_now() -> None:
    now_aware = _ring_ms_to_dt(_ring_now_ms())
    delta = abs((now_aware - datetime.now(UTC)).total_seconds())
    assert delta < 2.0


def test_fresh_watermark_not_future() -> None:
    assert not _hwm_is_future(_ring_now_ms())


def test_under_skew_watermark_not_future() -> None:
    assert not _hwm_is_future(_ring_now_ms() + (HWM_FUTURE_SKEW_S - 60) * 1000)


def test_over_skew_watermark_is_future() -> None:
    assert _hwm_is_future(_ring_now_ms() + (HWM_FUTURE_SKEW_S + 60) * 1000)


def test_post_fall_back_record_not_future() -> None:
    # The exact bug: after fall-back, a watermark re-expressed one hour ahead of
    # *epoch* was flagged "future". In the ring domain it is at ring-now.
    assert not _hwm_is_future(
        _ring_now_ms() + 3600 * 1000 - 12 * 3600 * 1000,
    )
