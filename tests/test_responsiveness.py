"""
Unit tests for the responsiveness work: transaction splitting, fast polls,
conditional post-stream refresh, and user-priority lock yielding.

These exercise the *logic* added for making the integration responsive to
user input (button presses, setting toggles, wave/touch switches) rather than
letting background polls starve it. Home Assistant is stubbed by conftest's
auto-dummy finder, so the classes are imported for real and driven with fakes
where a full HA runtime is not available.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.colmi_ring.api import (
    ColmiRingApiClient,
    ColmiRingApiClientBusyError,
    SharedLink,
)
from custom_components.colmi_ring.coordinator import (
    ColmiRingDataUpdateCoordinator,
    _Sighting,
)
from custom_components.colmi_ring.motion_manager import MotionManager
from custom_components.colmi_ring.touch_manager import TouchManager

# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------


class _FakeHass:
    """Minimal HomeAssistant stand-in: records created tasks, no event loop."""

    def __init__(self) -> None:
        self.created_tasks: list[tuple[Any, str]] = []

    def async_create_task(self, coro, name: str = "") -> None:  # noqa: ANN001
        # Close the coroutine so asyncio does not warn about it never being
        # awaited; we only care that the task was *created*, not run. The
        # coordinator's async_request_refresh may be an auto-dummy returning
        # None under conftest, so tolerate a non-coroutine value.
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        self.created_tasks.append((coro, name))


class _FakeMotion:
    """Motion manager stand-in exposing only ``holds_link``."""

    def __init__(self, holds: bool) -> None:
        self.holds_link = holds


def _make_coordinator(holds_link: bool = False) -> ColmiRingDataUpdateCoordinator:
    """Build a coordinator with the attributes the tests touch.

    ``DataUpdateCoordinator.__init__`` is an auto-dummy under conftest, so the
    instance has none of the real attributes; the ones the logic under test
    reads/writes are set here directly. ``async_request_refresh`` is stubbed
    with a coroutine function so callers that hand it to the event loop get a
    real (closable) coroutine instead of an auto-dummy None.
    """
    coord = ColmiRingDataUpdateCoordinator.__new__(ColmiRingDataUpdateCoordinator)
    coord._pending_fast_poll = False
    coord._notice_poll_at = None
    coord.motion = _FakeMotion(holds_link) if holds_link else None
    coord.ring_busy = None
    coord.link_busy = False
    coord._link_busy_listeners = []
    coord.data = None

    async def _refresh() -> None:
        return None

    coord.async_request_refresh = _refresh  # type: ignore[method-assign]
    return coord


# ---------------------------------------------------------------------------
# 1. Session teardown never kicks a poll
# ---------------------------------------------------------------------------


def _make_motion_manager() -> tuple[MotionManager, _FakeHass]:
    """MotionManager wired just enough for its teardown paths to run.

    The timer-cancel methods touch timers and probes the teardown logic does
    not care about, so they are replaced with no-ops on the instance.
    """
    hass = _FakeHass()
    manager = MotionManager.__new__(MotionManager)
    manager._hass = hass
    manager._coordinator = _make_coordinator()
    manager._session = None
    manager._wave_session = None
    manager._want_stream = True
    manager._want_wave = True
    manager.is_streaming = True
    manager.is_listening = True
    manager._state_listeners = []
    manager._wave_state_listeners = []
    manager._sample_listeners = []
    manager._cancel_stream_timers = lambda: None  # type: ignore[method-assign]
    manager._cancel_wave_auto_off = lambda: None  # type: ignore[method-assign]
    return manager, hass


def test_motion_stream_teardown_creates_no_refresh() -> None:
    """Ending the RAW stream or the wave listener must not trigger a poll.

    The post-stream catch-up poll was removed entirely: a session end carries
    no new data - the ring kept measuring exactly as between two scheduled
    polls, and the next scheduled tick fetches whatever accumulated.
    """
    manager, hass = _make_motion_manager()

    manager.async_notify_stream_finished()

    assert hass.created_tasks == []
    assert manager.is_streaming is False
    assert manager._want_stream is False

    manager.async_notify_wave_finished()

    assert hass.created_tasks == []
    assert manager.is_listening is False
    assert manager._want_wave is False


def _make_touch_manager() -> tuple[TouchManager, _FakeHass]:
    """TouchManager wired just enough for its teardown paths to run.

    ``TouchManager.__init__`` reads config entries and coordinator options,
    none of which the teardown logic under test touches; the attributes the
    teardown actually reads/writes are set here directly.
    """
    hass = _FakeHass()
    manager = TouchManager.__new__(TouchManager)
    manager._hass = hass
    manager._coordinator = _make_coordinator()
    manager._session = None
    manager._timer = None
    manager._tap_timer = None
    manager._pending_tap = None
    manager._pending_tap_count = 0
    manager._want_touch = True
    manager.is_listening = True
    manager._state_listeners = []
    manager._event_listeners = []
    return manager, hass


def test_touch_teardown_creates_no_refresh() -> None:
    """Ending a touch session must not, on its own, trigger a poll.

    Touch is a shared lease: polling continues normally while it runs, so no
    poll was blocked and a session end carries no new sensor data.
    """
    manager, hass = _make_touch_manager()

    # The task-side teardown (session ended on its own, or after request_stop).
    manager.async_notify_touch_finished()

    assert hass.created_tasks == []
    assert manager.is_listening is False
    assert manager._want_touch is False

    # And the "turned off while still connecting" path in async_stop.
    manager2, hass2 = _make_touch_manager()
    manager2.async_stop(reason="user")

    assert hass2.created_tasks == []
    assert manager2.is_listening is False


def test_holds_link_gate_skips_poll_quietly() -> None:
    """The coordinator's holds_link gate keeps last values and schedules nothing.

    Drives the real ``_async_update_data`` gate branch with a motion manager
    that holds the link. The gate returns the frozen data; it no longer sets
    any catch-up flag (the post-stream refresh it existed for is gone), and
    the rest of the poll is short-circuited, so no client is needed.
    """
    hass = _FakeHass()
    coord = _make_coordinator(holds_link=True)
    coord.hass = hass
    coord.data = {"heart_rate": 70}  # last known values to return

    # _async_update_data returns early on holds_link before touching the
    # client, so this is safe to call with no runtime_data configured.
    result = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        coord._async_update_data()
    )

    # The gate returns the last known data unchanged, and creates no task.
    # (The old _poll_blocked_by_stream catch-up flag it used to set is gone;
    # asserting its absence is impossible here because conftest's stub base
    # class fabricates any attribute, so the no-task check is the assertion.)
    assert result == {"heart_rate": 70}
    assert hass.created_tasks == []


# ---------------------------------------------------------------------------
# 2. Fast (doorbell) poll flag
# ---------------------------------------------------------------------------


def test_pending_fast_poll_starts_false() -> None:
    coord = _make_coordinator()
    assert coord._pending_fast_poll is False


def test_doorbell_sets_pending_fast_poll() -> None:
    """A new-data doorbell marks the next poll as fast (skip history groups).

    The cooldown and busy gates must not be in the way for this test, so the
    coordinator is built with no motion and nothing busy.
    """
    hass = _FakeHass()
    coord = _make_coordinator()
    coord.hass = hass

    coord.async_note_new_data("heart rate")

    assert coord._pending_fast_poll is True
    # A refresh task was scheduled (its body is closed by the fake hass).
    assert len(hass.created_tasks) == 1


def test_doorbell_cooldown_suppresses_second_fast_poll() -> None:
    """The 60s cooldown coalesces a burst of announcements into one poll."""
    hass = _FakeHass()
    coord = _make_coordinator()
    coord.hass = hass

    coord.async_note_new_data("heart rate")
    first_count = len(hass.created_tasks)
    coord.async_note_new_data("heart rate")  # within cooldown
    second_count = len(hass.created_tasks)

    assert first_count == 1
    assert second_count == 1  # no second task created


def test_doorbell_skipped_while_ring_busy() -> None:
    """No doorbell poll while an on-demand measurement owns the ring."""
    hass = _FakeHass()
    coord = _make_coordinator()
    coord.hass = hass
    coord.ring_busy = "heart rate"

    coord.async_note_new_data("heart rate")

    assert len(hass.created_tasks) == 0
    assert coord._pending_fast_poll is False


# ---------------------------------------------------------------------------
# 2b. Partial-poll carry-forward in the coordinator merge
# ---------------------------------------------------------------------------


_PREV = {
    "stress": 42,
    "stress_timestamp": "stress-ts",
    "hrv": 55,
    "hrv_timestamp": "hrv-ts",
    "hrv_entries": [("hrv", "entry")],
    "skin_temperature": 31.5,
    "skin_temperature_timestamp": "temp-ts",
    "sleep_stage": "deep",
    "sleep_stage_timestamp": "sleep-ts",
    "spo2": 96,
    "spo2_timestamp": "spo2-ts",
    "sport_bins": [("bin", 1)],
    "prev_day": "2026-12-17",
}


def _make_merging_coordinator(new_data: dict) -> ColmiRingDataUpdateCoordinator:
    """Coordinator whose poll returns ``new_data`` over ``_PREV`` last-known.

    Stubs the gates and overlay hooks so only the carry-forward merge in
    ``_async_update_data`` runs for real.
    """
    coord = _make_coordinator()
    coord.data = dict(_PREV)

    async def _flags():  # noqa: ANN202
        return False, False, False, False

    async def _try_poll(**_kwargs):  # noqa: ANN003, ANN202
        return new_data

    coord._ring_absent = lambda: False  # type: ignore[method-assign]
    coord._async_backfill_flags = _flags  # type: ignore[method-assign]
    coord._async_try_poll = _try_poll  # type: ignore[method-assign]
    coord._heart_rate_is_stale = lambda _d: False  # type: ignore[method-assign]
    coord._apply_poll_interval = lambda _d: None  # type: ignore[method-assign]
    coord.backfill = None
    coord.spo2_reading = None
    coord.hrv_reading = None
    coord.hr_live = None
    return coord


def test_partial_full_poll_carries_history_forward() -> None:
    """A full poll that yielded to a user transaction must not blank history.

    The client marks such a poll with ``poll_partial``: the coordinator carries
    the previous stress/hrv/temperature/sleep/spo2 values forward instead of
    letting the sensors drop to unknown until the next uncontended poll.
    """
    partial = {
        "poll_partial": True,
        "stress": None,
        "stress_timestamp": None,
        "hrv": None,
        "hrv_timestamp": None,
        "hrv_entries": [],
        "skin_temperature": None,
        "skin_temperature_timestamp": None,
        "sleep_stage": None,
        "sleep_stage_timestamp": None,
        "spo2": None,
        "spo2_timestamp": None,
        "sport_bins": [],
        "prev_day": None,
    }
    coord = _make_merging_coordinator(partial)

    result = asyncio.new_event_loop().run_until_complete(coord._async_update_data())

    for key, value in _PREV.items():
        assert result[key] == value, f"partial poll blanked {key}"


def test_full_complete_poll_does_not_carry_history_forward() -> None:
    """A complete poll's None history is real (ring has none): do not carry.

    Without the ``poll_partial`` marker the merge must pass the None through,
    so a ring whose monitoring switch is off stops showing stale values.
    """
    complete = {
        "poll_partial": False,
        "stress": None,
        "hrv": None,
        "skin_temperature": None,
        "sleep_stage": None,
        "spo2": None,
        "hrv_entries": [],
        "hr_entries": [],
        "sport_bins": [],
        "prev_day": None,
    }
    coord = _make_merging_coordinator(complete)

    result = asyncio.new_event_loop().run_until_complete(coord._async_update_data())

    for key in ("stress", "hrv", "skin_temperature", "sleep_stage", "spo2"):
        assert result[key] is None, f"complete poll carried stale {key} forward"


# ---------------------------------------------------------------------------
# 3. Fast poll returns the right shape (async_get_data fast path)
# ---------------------------------------------------------------------------


class _FakeConn:
    """Records the commands a poll group issues; answers with canned values.

    The ``*_pref`` knobs answer the group-2 monitoring-preference queries, so a
    test can put the ring's Monitor X switches off and watch the poll skip the
    matching history read.
    """

    def __init__(
        self,
        *,
        hrv_pref: bool = True,
        temp_pref: bool = True,
        spo2_pref: bool = True,
        stress_pref: bool = True,
    ) -> None:
        self.commands: list[str] = []
        self._prefs = {
            "hrv": hrv_pref,
            "temp": temp_pref,
            "spo2": spo2_pref,
            "stress": stress_pref,
        }

    async def get_hr_log_settings(self):  # noqa: ANN201
        self.commands.append("hr_settings")
        return None

    async def get_battery(self):  # noqa: ANN201
        self.commands.append("battery")

        class _Info:
            battery_level = 80
            charging = False

        return _Info()

    async def get_steps(self, _target):  # noqa: ANN001, ANN201
        self.commands.append("steps")
        return []

    async def set_time(self, _ts):  # noqa: ANN001, ANN201
        self.commands.append("set_time")
        # A capability bitmap with everything supported, so no group is gated
        # off and the test exercises the full fast-path key set.
        return {
            "mSupportHrv": True,
            "mSupportTemperature": True,
            "mSupportBloodOxygen": True,
            "mSupportPressure": True,
            "mNewSleepProtocol": True,
        }

    async def get_heart_rate_log(self, _target=None):  # noqa: ANN001, ANN201
        # The real method takes an optional target day (the group-4 previous-day
        # backfill passes one); accept it so the extension path works.
        self.commands.append("hr_log")
        return None

    async def get_hrv_pref(self):  # noqa: ANN201
        self.commands.append("hrv_pref")
        return self._prefs["hrv"]

    async def get_temp_pref(self):  # noqa: ANN201
        self.commands.append("temp_pref")
        return self._prefs["temp"]

    async def get_spo2_pref(self):  # noqa: ANN201
        self.commands.append("spo2_pref")
        return self._prefs["spo2"]

    async def get_stress_pref(self):  # noqa: ANN201
        self.commands.append("stress_pref")
        return self._prefs["stress"]

    # History reads (groups 3a/3b). The full poll reaches these; the fast
    # poll must never. They record the call and answer with None so the
    # poll's "empty history" branch runs without a real ring.
    async def get_stress_log(self):  # noqa: ANN201
        self.commands.append("stress")
        return None

    async def get_hrv_log(self, days_ago=0):  # noqa: ANN001, ANN201
        self.commands.append("hrv_history")
        return None

    async def get_temperature_log(self):  # noqa: ANN201
        self.commands.append("temperature")
        return []

    async def get_sleep_log(self):  # noqa: ANN201
        self.commands.append("sleep")
        return None

    async def get_spo2_log(self):  # noqa: ANN201
        self.commands.append("spo2_history")
        return []


def _make_client(
    conn: _FakeConn, *, user_waiting: bool = False
) -> ColmiRingApiClient:
    """Build a client whose shared link yields ``conn`` for every acquire."""
    client = ColmiRingApiClient.__new__(ColmiRingApiClient)
    client._ring_address = "AA:BB:CC:DD:EE:FF"
    client._measuring = None
    client._pipeline_poll = False
    # Slot/cache attributes the history readers touch (group 3a/3b). None
    # means "never read", so the first full poll attempts each read once.
    client._stress_reading = None
    client._stress_slot = None
    client._hrv_log = None
    client._hrv_slot = None
    client._temp_log = None
    client._temp_slot = None
    client._sleep_log = None
    client._sleep_slot = None
    client._spo2_log = None
    client._spo2_slot = None
    # Cached settings/prefs (see SETTINGS_RECONCILE_S): None + never-read
    # means the first poll reconciles, matching the serial-command fakes.
    client._settings_cache = None
    client._hrv_pref_cache = None
    client._temp_pref_cache = None
    client._spo2_pref_cache = None
    client._stress_pref_cache = None
    client._config_read_at = None
    # Cached capability bitmap: None means "never read", so the first poll
    # fetches it via set_time; subsequent polls reuse the cache.
    client._capability_cache = None

    client._link = _link_for(conn, user_waiting=user_waiting)
    return client


def _link_for(conn: _FakeConn, *, user_waiting: bool = False) -> Any:  # noqa: ANN401
    """A fake link yielding ``conn`` for every acquire (with lock stats).

    ``user_waiting`` mirrors SharedLink.user_waiting so a test can drive the
    poll's "skip history groups when a user transaction is queued" branch.
    """

    class _FakeLink:
        # Counter the poll's final DEBUG line reports; mirror SharedLink.
        def lock_wait_stats(self):  # noqa: ANN202
            return 0, 0.0, 0.0

        @property
        def user_waiting(self) -> bool:
            return user_waiting

        def acquire(self, purpose, wait_s):  # noqa: ANN001, ARG002
            class _Ctx:
                async def __aenter__(self_inner):  # noqa: N805
                    return conn

                async def __aexit__(self_inner, *exc):  # noqa: N805
                    return False

            return _Ctx()

    return _FakeLink()


def test_fast_poll_skips_history_groups() -> None:
    """A fast poll runs groups 1+2 only and never touches the history reads.

    The stress/HRV/temperature/sleep commands (groups 3a/3b) must not appear
    in the recorded command list, and the returned dict must carry None for
    every history key while keeping the live values.
    """
    conn = _FakeConn()
    client = _make_client(conn)

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=True)
    )

    # Group 1 + 2 quick commands ran...
    assert "battery" in conn.commands
    assert "steps" in conn.commands
    # set_time only runs on the first poll (to fetch the capability bitmap);
    # subsequent polls use the cached bitmap and skip it. In this test the
    # client is freshly created, so _capability_cache is None and set_time
    # should have run.
    assert "set_time" in conn.commands
    assert "hr_log" in conn.commands
    # ...and the history reads did not.
    history_cmds = {"stress", "hrv_history", "temperature", "sleep", "spo2_history"}
    assert not (history_cmds & set(conn.commands)), (
        f"fast poll issued history commands: {conn.commands}"
    )
    # Nor did it re-read the cached settings/prefs: those reconcile only on
    # scheduled polls (SETTINGS_RECONCILE_S); a doorbell poll must be quick.
    config_cmds = {"hr_settings", "hrv_pref", "temp_pref", "spo2_pref"}
    assert not (config_cmds & set(conn.commands)), (
        f"fast poll re-read cached config: {conn.commands}"
    )

    # Live values are present; history keys are None.
    assert result["battery_level"] == 80
    assert result["heart_rate"] is None  # fake HR log returned None
    for key in (
        "stress",
        "stress_timestamp",
        "hrv",
        "hrv_timestamp",
        "skin_temperature",
        "skin_temperature_timestamp",
        "sleep_stage",
        "sleep_stage_timestamp",
        "spo2",
        "spo2_timestamp",
        "prev_day",
    ):
        assert result[key] is None, f"fast poll left a non-None {key}"
    # The partial marker tells the coordinator to carry the previous history
    # forward rather than blanking the sensors on a doorbell poll.
    assert result["poll_partial"] is True


def test_poll_skips_entirely_when_user_waiting_before_group1() -> None:
    """A poll that starts while a user transaction is queued runs no groups.

    The user-priority yield checks the flag before *every* group, including
    group 1, so a poll that begins while a button press / settings write is
    waiting for the tx lock (link.user_waiting) issues no commands at all and
    returns the all-None partial shape. The next scheduled poll refreshes the
    data; the user's transaction lands without competing with the poll.
    """
    conn = _FakeConn()
    client = _make_client(conn, user_waiting=True)

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    # No group ran: not even the quick group-1 commands.
    assert conn.commands == [], (
        f"poll yielded before group 1 but still issued: {conn.commands}"
    )
    # Every value is the partial shape's None / empty default.
    assert result["battery_level"] is None
    assert result["heart_rate"] is None
    for key in ("stress", "hrv", "skin_temperature", "sleep_stage", "prev_day"):
        assert result[key] is None, f"user-waiting poll left a non-None {key}"
    assert result["hr_entries"] == []
    assert result["sport_bins"] == []
    # The coordinator relies on this marker to carry the previous values
    # forward: a full poll that yields is a partial result, so without it the
    # blanked history keys would reach the sensors as unknown.
    assert result["poll_partial"] is True


def test_full_poll_includes_history_keys() -> None:
    """A full poll (fast=False) carries the history keys in its result dict.

    The fake connection answers None for the history reads, but the keys must
    be present (not missing) so the coordinator's merge logic can rely on
    them. This is the contrast case to the fast poll above. No user
    transaction is waiting, so the history groups run.
    """
    conn = _FakeConn()
    client = _make_client(conn, user_waiting=False)

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    # Every history key is present in a full poll's result, and the SpO2
    # big-data read ran alongside the other history reads.
    for key in (
        "stress",
        "stress_timestamp",
        "hrv",
        "hrv_timestamp",
        "skin_temperature",
        "skin_temperature_timestamp",
        "sleep_stage",
        "sleep_stage_timestamp",
        "spo2",
        "spo2_timestamp",
        "prev_day",
        "hrv_entries",
    ):
        assert key in result, f"full poll result missing {key}"
    assert "spo2_history" in conn.commands, (
        f"full poll did not read the SpO2 history: {conn.commands}"
    )
    # A complete poll is not partial: its None history values are real (the
    # ring reported nothing) and the coordinator must not carry old values.
    assert result["poll_partial"] is False


def test_full_poll_skips_history_reads_whose_monitoring_is_off() -> None:
    """A history read stays skipped while its ring monitoring pref is False.

    Each history-monitor-specific poll step (stress 0x37, HRV 0x39, temperature
    0x25, SpO2 0x2A) is gated on the matching all-day monitoring preference, not
    just the capability bit: a ring whose Monitor Stress / HRV / Temperature /
    SpO2 switch is off records no history for that metric, so probing it is
    wasted link time. Sleep stays capability-gated: there is no monitoring
    switch for it.
    """
    conn = _FakeConn(
        hrv_pref=False, temp_pref=False, spo2_pref=False, stress_pref=False
    )
    client = _make_client(conn, user_waiting=False)

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    skipped = {"stress", "hrv_history", "temperature", "spo2_history"}
    # None of the pref-gated reads ran...
    assert not (skipped & set(conn.commands)), (
        f"poll read history whose monitoring is off: {conn.commands}"
    )
    # ...but the ungated sleep read still did (no monitoring switch exists).
    assert "sleep" in conn.commands, (
        f"poll skipped sleep despite no monitoring gate: {conn.commands}"
    )
    # The skipped reads contribute their None / empty values.
    for key in (
        "stress",
        "hrv",
        "skin_temperature",
        "spo2",
    ):
        assert result[key] is None, f"poll left a non-None {key}"
    assert result["hrv_entries"] == []


def test_poll_skips_spo2_history_from_cached_pref_false() -> None:
    """The SpO2 skip also works from the pref cache, without a reconcile.

    Between reconciles (SETTINGS_RECONCILE_S) the poll serves the preference
    caches instead of re-querying the ring. A cached False for SpO2 must still
    keep the 0x2A read out of the poll - and the pref queries themselves stay
    out of a non-reconcile poll.
    """
    conn = _FakeConn()  # ring would answer True, but reconcile is skipped
    client = _make_client(conn, user_waiting=False)
    client._spo2_pref_cache = False
    client._config_read_at = time.monotonic()  # cache is fresh: no reconcile

    asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    assert "spo2_history" not in conn.commands, (
        f"poll read SpO2 history despite cached pref False: {conn.commands}"
    )
    assert "spo2_pref" not in conn.commands, "non-reconcile poll re-read the pref"
    # The other reads, whose cached prefs are None (unknown), still run: only
    # a definite False skips, so rings that never answered a pref stay probed.
    for cmd in ("stress", "hrv_history", "temperature", "sleep"):
        assert cmd in conn.commands, f"poll unexpectedly skipped {cmd}"


def _make_flipping_client(conn: _FakeConn, flip_at: str) -> ColmiRingApiClient:
    """Build a client whose link reports ``user_waiting`` True after ``flip_at``.

    ``flip_at`` names the last command that runs with the flag False; from the
    next boundary check on, the flag is True. This drives the poll's mid-group
    yield checks (between the sub-groups of groups 3a and 3b) the way a real
    user transaction arriving mid-poll would.
    """
    state = {"waiting": False}
    client = _make_client(conn)

    class _FakeLink:
        def lock_wait_stats(self):  # noqa: ANN202
            return 0, 0.0, 0.0

        @property
        def user_waiting(self) -> bool:
            return state["waiting"]

        def acquire(self, purpose, wait_s):  # noqa: ANN001, ARG002
            class _Ctx:
                async def __aenter__(self_inner):  # noqa: N805
                    return conn

                async def __aexit__(self_inner, *exc):  # noqa: N805
                    return False

            return _Ctx()

    client._link = _FakeLink()

    # Flip the flag the moment the named command is recorded, so the boundary
    # check that follows it sees the user transaction as waiting.
    class _FlippingCommands(list):
        def append(self, cmd):  # noqa: ANN001, D102
            super().append(cmd)
            if cmd == flip_at:
                state["waiting"] = True

    conn.commands = _FlippingCommands()
    return client


def test_poll_stops_after_stress_when_user_waits_mid_group3a() -> None:
    """A user transaction arriving after the stress read stops the HRV read.

    Group 3a is subdivided into two acquires (stress, then HRV) with a yield
    check between them. When ``user_waiting`` flips True after the stress
    command, the poll must not start the HRV read: the user's action lands
    after at most the stress read already in flight.
    """
    conn = _FakeConn()
    client = _make_flipping_client(conn, "stress")

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    # Groups 1, 2 and the stress read ran...
    for cmd in ("battery", "steps", "hr_log", "stress"):
        assert cmd in conn.commands, f"expected {cmd} in {conn.commands}"
    # ...but the poll yielded at the stress/HRV boundary: neither the HRV read
    # nor anything in group 3b or 4 ran.
    for cmd in ("hrv_history", "temperature", "sleep"):
        assert cmd not in conn.commands, f"poll ran {cmd} after yielding"
    # The partial result keeps the live values and clears the history keys.
    assert result["battery_level"] == 80
    for key in ("hrv", "skin_temperature", "sleep_stage", "prev_day"):
        assert result[key] is None, f"partial poll left a non-None {key}"


def test_poll_stops_after_temperature_when_user_waits_mid_group3b() -> None:
    """A user transaction arriving after the temperature read stops the sleep read.

    Group 3b is subdivided into two acquires (temperature, then sleep) with a
    yield check between them. When ``user_waiting`` flips True after the
    temperature command, the poll must not start the sleep big-data read: the
    user's action lands after at most the temperature read already in flight.
    """
    conn = _FakeConn()
    client = _make_flipping_client(conn, "temperature")

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    # Groups 1, 2, the stress/HRV reads and the temperature read ran...
    for cmd in ("battery", "steps", "hr_log", "stress", "hrv_history", "temperature"):
        assert cmd in conn.commands, f"expected {cmd} in {conn.commands}"
    # ...but the poll yielded at the temperature/sleep boundary.
    assert "sleep" not in conn.commands, "poll ran sleep after yielding"
    # The partial result keeps the live values and clears the history keys.
    assert result["battery_level"] == 80
    for key in ("sleep_stage", "prev_day"):
        assert result[key] is None, f"partial poll left a non-None {key}"


def test_poll_stops_after_sleep_when_user_waits_mid_group3b_spo2() -> None:
    """A user transaction arriving after the sleep read stops the SpO2 read.

    The SpO2 read is its own acquire at the end of group 3b with a yield check
    before it, so a user transaction that lands while sleep is in flight is
    served next: neither the 0x2A read nor the group-4 backfill runs.
    """
    conn = _FakeConn()
    client = _make_flipping_client(conn, "sleep")

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    # Groups 1, 2 and everything up to the sleep read ran...
    for cmd in ("battery", "steps", "hr_log", "stress", "hrv_history",
                "temperature", "sleep"):
        assert cmd in conn.commands, f"expected {cmd} in {conn.commands}"
    # ...but the poll yielded at the sleep/SpO2 boundary.
    assert "spo2_history" not in conn.commands, "poll ran SpO2 after yielding"
    # The partial result keeps the live values and clears the history keys.
    assert result["battery_level"] == 80
    for key in ("spo2", "prev_day"):
        assert result[key] is None, f"partial poll left a non-None {key}"


def test_poll_stops_after_group2_when_user_waits_during_quick_groups() -> None:
    """A user transaction landing mid groups 1-2 stops a full poll there.

    The early exit ``if fast or user_waiting`` after the quick groups has
    never been exercised with ``fast=False``: the before-group-1 test returns
    even earlier, and the mid-group flips happen inside group 3. A flip right
    after the heart-rate log (group 2's last command) drives exactly that
    branch: the live values are kept, no history read runs, and the result is
    partial so the coordinator carries previous history forward.
    """
    conn = _FakeConn()
    client = _make_flipping_client(conn, "hr_log")

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False)
    )

    # The quick groups ran...
    for cmd in ("battery", "steps", "set_time", "hr_log"):
        assert cmd in conn.commands, f"expected {cmd} in {conn.commands}"
    # ...but the poll yielded before the first history group.
    history_cmds = {"stress", "hrv_history", "temperature", "sleep", "spo2_history"}
    assert not (history_cmds & set(conn.commands)), (
        f"poll ran history after yielding at the group-2 boundary: {conn.commands}"
    )
    # Live values present, history cleared, partial marker set.
    assert result["battery_level"] == 80
    for key in ("stress", "hrv", "skin_temperature", "sleep_stage", "spo2", "prev_day"):
        assert result[key] is None, f"partial poll left a non-None {key}"
    assert result["poll_partial"] is True


def test_poll_stops_before_backfill_when_user_waits_after_spo2() -> None:
    """A user transaction arriving after the SpO2 read stops the group-4 backfill.

    The final yield check sits between group 3b and the previous-day backfill
    extension, and no flipping test ever reaches it (earlier flips return
    first). Driving it with ``include_previous_day=True`` makes group 4
    observable: a complete poll reads the HR log twice (today + yesterday),
    while one that yields at this boundary reads it only for today.
    """
    conn = _FakeConn()
    client = _make_flipping_client(conn, "spo2_history")

    result = asyncio.new_event_loop().run_until_complete(
        client.async_get_data(fast=False, include_previous_day=True)
    )

    # Everything through the SpO2 read ran...
    for cmd in ("battery", "steps", "hr_log", "stress", "hrv_history",
                "temperature", "sleep", "spo2_history"):
        assert cmd in conn.commands, f"expected {cmd} in {conn.commands}"
    # ...but group 4's previous-day queries (a second hr_log, steps and
    # hrv_history) never started.
    assert conn.commands.count("hr_log") == 1, (
        f"backfill extension ran despite yielding: {conn.commands}"
    )
    assert conn.commands.count("steps") == 1
    assert conn.commands.count("hrv_history") == 1
    assert result["prev_day"] is None
    assert result["poll_partial"] is True

    # Contrast: the same poll without a waiting user runs the extension, so
    # the count marker above really distinguishes the boundary, not a poll
    # that never reaches group 4 for other reasons.
    conn_full = _FakeConn()
    client_full = _make_client(conn_full, user_waiting=False)
    asyncio.new_event_loop().run_until_complete(
        client_full.async_get_data(fast=False, include_previous_day=True)
    )
    assert conn_full.commands.count("hr_log") == 2, (
        f"complete poll did not extend to the previous day: {conn_full.commands}"
    )


# ---------------------------------------------------------------------------
# 4. User-priority lock yielding (_user_waiting)
# ---------------------------------------------------------------------------


def _make_shared_link() -> SharedLink:
    """Build a SharedLink without running __init__ (which needs a real hass)."""
    link = SharedLink.__new__(SharedLink)
    link._address = "AA:BB:CC:DD:EE:FF"
    link._hass = _FakeHass()
    link._conn = None
    link._connect_lock = asyncio.Lock()
    link._tx_lock = asyncio.Lock()
    link._tx_holder = ""
    link._tx_active = 0
    link._on_busy = None
    link._user_waiting = False
    link._users = 0
    link._exclusive = False
    link._idle_handle = None
    return link


def test_user_waiting_starts_false() -> None:
    link = _make_shared_link()
    assert link._user_waiting is False


def test_busy_error_names_the_blocker() -> None:
    """The busy error identifies the blocked purpose and the holder."""
    link = _make_shared_link()
    link._tx_holder = "poll"

    err = link._busy("blink", "another transaction")

    assert isinstance(err, ColmiRingApiClientBusyError)
    message = str(err)
    # New phrasing: "<purpose> transaction was blocked by a pending <holder>".
    assert "blink transaction was blocked by a pending poll transaction" in message


def test_busy_error_generic_when_no_holder_known() -> None:
    """With no recorded holder, the message falls back to the generic form."""
    link = _make_shared_link()
    link._tx_holder = ""

    err = link._busy("blink", "an exclusive session")

    assert "blink transaction was blocked by an exclusive session" in str(err)


def test_user_purpose_set_is_complete() -> None:
    """Every user-initiated purpose is in the priority set.

    Guards against a new user action being added without it being recognised
    as user-priority (which would let a poll starve it, and would also keep
    it out of the long idle window). The set lives in api.USER_PURPOSES and
    acquire() checks membership in it, so the test asserts the constant
    directly rather than scraping acquire()'s source.
    """
    from custom_components.colmi_ring import api as api_module

    expected = {
        "blink",
        "reboot",
        "settings",
        "spo2",
        "live-hr",
        "hrv",
        "battery",
        "set-time",
        "probe",
    }
    assert api_module.USER_PURPOSES == expected


def test_idle_tiers_use_the_two_constants() -> None:
    """The idle disconnect has a short automated tier and a long human tier."""
    from custom_components.colmi_ring import api as api_module

    assert api_module.LINK_IDLE_DISCONNECT_S == 20.0
    assert api_module.USER_LINK_IDLE_DISCONNECT_S == 60.0
    # The human tier must be the longer one, or warmth would be pointless.
    assert api_module.USER_LINK_IDLE_DISCONNECT_S > api_module.LINK_IDLE_DISCONNECT_S


# ---------------------------------------------------------------------------
# 4b. Link busy tracking (the "Busy" binary sensor's source)
# ---------------------------------------------------------------------------


def test_note_tx_reports_busy_only_while_exchanges_run() -> None:
    """_note_tx flips ``busy`` (and the callback) across the first/last edge."""
    seen: list[bool] = []
    link = _make_shared_link()
    link._on_busy = seen.append

    assert link.busy is False
    link._note_tx(1)
    assert link.busy is True
    # A second concurrent exchange must not re-announce "busy".
    link._note_tx(1)
    link._note_tx(-1)
    assert link.busy is True
    assert seen == [True]
    link._note_tx(-1)
    assert link.busy is False
    assert seen == [True, False]


def test_set_exclusive_reports_busy() -> None:
    """An exclusive lease (the RAW stream) reads busy for its whole life."""
    seen: list[bool] = []
    link = _make_shared_link()
    link._on_busy = seen.append

    link._set_exclusive(True)
    assert link.busy is True
    # Setting the same value twice must not re-announce.
    link._set_exclusive(True)
    assert seen == [True]
    link._set_exclusive(False)
    assert link.busy is False
    assert seen == [True, False]


def test_coordinator_link_busy_listener_receives_and_unsubscribes() -> None:
    """async_set_link_busy pushes each flip to listeners; unsubscribe works."""
    coord = _make_coordinator()
    seen: list[bool] = []
    unsub = coord.add_link_busy_listener(seen.append)

    coord.async_set_link_busy(True)
    coord.async_set_link_busy(True)  # deduplicated: no second push
    assert coord.link_busy is True
    assert seen == [True]
    coord.async_set_link_busy(False)
    assert seen == [True, False]

    unsub()
    coord.async_set_link_busy(True)
    assert seen == [True, False]


def test_coordinator_link_busy_survives_a_bad_listener() -> None:
    """One raising listener must not strand the others or the flag."""

    def _boom(_busy: bool) -> None:
        msg = "bad listener"
        raise RuntimeError(msg)

    coord = _make_coordinator()
    seen: list[bool] = []
    coord.add_link_busy_listener(_boom)
    coord.add_link_busy_listener(seen.append)

    coord.async_set_link_busy(True)
    assert coord.link_busy is True
    assert seen == [True]


# ---------------------------------------------------------------------------
# 5. Coordinator preference patching (setting toggle fast path)
# ---------------------------------------------------------------------------


def test_async_patch_preferences_merges_into_data() -> None:
    """Patching merges the new values and leaves the rest untouched."""
    coord = _make_coordinator()
    coord.data = {
        "heart_rate": 70,
        "hrv_monitoring": False,
        "temperature_monitoring": True,
    }

    patched: dict[str, Any] = {}

    def _capture(data):  # noqa: ANN001
        patched.update(data)

    coord.async_set_updated_data = _capture  # type: ignore[method-assign]

    coord.async_patch_preferences(hrv_monitoring=True)

    assert patched["hrv_monitoring"] is True
    assert patched["heart_rate"] == 70  # untouched
    assert patched["temperature_monitoring"] is True  # untouched


def test_async_patch_preferences_noop_without_data() -> None:
    """Patching before any poll has data is a safe no-op."""
    coord = _make_coordinator()
    coord.data = None

    called = False

    def _capture(data):  # noqa: ANN001, ARG001
        nonlocal called
        called = True

    coord.async_set_updated_data = _capture  # type: ignore[method-assign]

    coord.async_patch_preferences(hrv_monitoring=True)

    assert called is False


# ---------------------------------------------------------------------------
# 6. Client API signature parity (regression guard)
# ---------------------------------------------------------------------------


def test_both_clients_accept_fast_keyword() -> None:
    """Both client families' ``async_get_data`` accept the same keywords.

    The coordinator calls ``async_get_data(include_previous_day=...,
    fast=...)`` on whichever client the entry uses, so a parameter added to
    one family but not the other raises ``TypeError`` at poll time (the bug
    behind "YcbtRingApiClient.async_get_data() got an unexpected keyword
    argument 'fast'"). This guards the two signatures stay in step.
    """
    import inspect

    from custom_components.colmi_ring.api import ColmiRingApiClient
    from custom_components.colmi_ring.ycbt_api import YcbtRingApiClient

    colmi_params = set(
        inspect.signature(ColmiRingApiClient.async_get_data).parameters
    )
    ycbt_params = set(
        inspect.signature(YcbtRingApiClient.async_get_data).parameters
    )

    # Every keyword the coordinator passes must exist on both clients.
    for keyword in ("include_previous_day", "fast"):
        assert keyword in colmi_params, f"Colmi client missing {keyword}"
        assert keyword in ycbt_params, f"YCBT client missing {keyword}"


# ---------------------------------------------------------------------------
# 7. Cached settings/prefs reconcile cadence (over-polling fix #1)
# ---------------------------------------------------------------------------


def test_full_poll_caches_config_and_skips_next_reconcile() -> None:
    """The second full poll within the reconcile window must not re-ask.

    Poll 1 reads the HR settings and the three monitoring preferences and
    stamps the read; poll 2 (same client, window still fresh) must issue
    neither the 0x16 nor the 0x38/0x3A/0x2C queries, yet still report the
    cached preference states in its result.
    """
    conn = _FakeConn()
    client = _make_client(conn)

    asyncio.new_event_loop().run_until_complete(client.async_get_data())

    assert "hr_settings" in conn.commands
    assert "hrv_pref" in conn.commands
    assert "temp_pref" in conn.commands
    assert "spo2_pref" in conn.commands
    assert client._config_read_at is not None

    conn2 = _FakeConn()
    client2 = client  # same caches, fresh connection recorder
    client2._link = _link_for(conn2)
    result = asyncio.new_event_loop().run_until_complete(client2.async_get_data())

    config_cmds = {"hr_settings", "hrv_pref", "temp_pref", "spo2_pref"}
    issued = config_cmds & set(conn2.commands)
    assert not issued, f"second poll re-read cached config: {sorted(issued)}"
    # Cached states still reported (the fakes answer True to every pref).
    assert result["hrv_monitoring"] is True
    assert result["temperature_monitoring"] is True
    assert result["spo2_monitoring"] is True


# ---------------------------------------------------------------------------
# 8. Absent-ring poll gate (over-polling fix #3)
# ---------------------------------------------------------------------------


class _FakeConnectedClient:
    """Client stand-in exposing only the ``connected`` property."""

    def __init__(self, connected: bool) -> None:
        self.connected = connected


def _make_presence_coordinator(
    connected: bool, sight_age_s: float | None
) -> ColmiRingDataUpdateCoordinator:
    """Coordinator wired for the absent-ring gate.

    ``sight_age_s=None`` leaves the advertisement pool empty; a number seeds
    one sighting that old.
    """
    coord = _make_coordinator()
    coord.data = {"heart_rate": 65}
    coord._poll_skipped_absent = False
    coord._sightings = deque()
    coord._seen_listeners = []
    if sight_age_s is not None:
        coord._sightings.append(
            _Sighting(
                when=time.monotonic() - sight_age_s, source="AA:BB:CC:00:00:01",
                signal=-60,
            ),
        )
    coord.config_entry = SimpleNamespace(  # type: ignore[attr-defined]
        options={},
        runtime_data=SimpleNamespace(client=_FakeConnectedClient(connected)),
    )
    coord.hass = _FakeHass()
    return coord


def test_absent_gate_skips_poll_without_link_or_advertisements() -> None:
    """Disconnected and silence beyond the pool window: the poll is skipped."""
    coord = _make_presence_coordinator(connected=False, sight_age_s=None)

    result = asyncio.new_event_loop().run_until_complete(coord._async_update_data())

    # The last known data is returned untouched (no client exists to poll:
    # reaching one would raise AttributeError), and the skip is recorded.
    assert result == {"heart_rate": 65}
    assert coord._poll_skipped_absent is True


def test_absent_gate_false_for_recent_advertisement_or_open_link() -> None:
    """A fresh advertisement, or any open link, keeps polling alive."""
    fresh = _make_presence_coordinator(connected=False, sight_age_s=10.0)
    assert fresh._ring_absent() is False

    stale = _make_presence_coordinator(connected=False, sight_age_s=10_000.0)
    assert stale._ring_absent() is True

    linked = _make_presence_coordinator(connected=True, sight_age_s=None)
    assert linked._ring_absent() is False


def test_advertisement_after_absent_skip_schedules_catch_up() -> None:
    """The first advertisement following an absent-skip wakes the poll now."""
    coord = _make_presence_coordinator(connected=False, sight_age_s=None)
    coord._poll_skipped_absent = True

    coord.async_note_ring_seen("AA:BB:CC:00:00:01", -55)

    assert coord._poll_skipped_absent is False
    assert len(coord.hass.created_tasks) == 1
    assert coord.hass.created_tasks[0][1] == "colmi_ring_back_in_range_refresh"


def test_advertisement_without_pending_skip_schedules_nothing() -> None:
    """Normal advertisements while polling is healthy wake no extra poll."""
    coord = _make_presence_coordinator(connected=False, sight_age_s=1.0)

    coord.async_note_ring_seen("AA:BB:CC:00:00:01", -55)

    assert coord.hass.created_tasks == []
