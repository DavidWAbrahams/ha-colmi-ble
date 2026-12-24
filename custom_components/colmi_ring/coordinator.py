"""DataUpdateCoordinator for colmi_ring."""

from __future__ import annotations

import asyncio
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import area_registry as area_registry_helper
from homeassistant.helpers import device_registry as device_registry_helper
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    ColmiRingApiClientAuthenticationError,
    ColmiRingApiClientBusyError,
    ColmiRingApiClientError,
)
from .colmi_codec import battery, date_utils, notifications
from .colmi_codec.hr_settings import HeartRateLogSettings
from .const import (
    CONF_AUTO_ASSIGN_AREA,
    CONF_BACKFILL_ON_RECONNECT,
    CONF_DEVICE_FAMILY,
    CONF_HR_STALE_POLLS,
    CONF_POLL_MAX_INTERVAL,
    CONF_PROXIMITY_MIN_RSSI,
    CONF_PROXIMITY_SAMPLES_N,
    CONF_PROXIMITY_TOP_K,
    CONF_PROXIMITY_VOTE_MARGIN,
    CONF_YCBT_MONITOR_INTERVAL,
    DEFAULT_AUTO_ASSIGN_AREA,
    DEFAULT_POLL_MAX_INTERVAL,
    DEFAULT_YCBT_MONITOR_INTERVAL,
    FAMILY_YCBT,
    LOGGER,
    PROXIMITY_CHALLENGE_MAX_AGE_S,
    PROXIMITY_MAX_AGE_S,
    PROXIMITY_RSSI_CEIL_DB,
    PROXIMITY_RSSI_FLOOR_DB,
    clamp_proximity_min_rssi,
    clamp_proximity_samples_n,
    clamp_proximity_top_k,
    clamp_proximity_vote_margin,
    clamp_ycbt_monitor_interval,
)

# Runtime imports (not under TYPE_CHECKING): proximity/proximity_repairs only
# reference the coordinator under TYPE_CHECKING, so there is no real cycle.
from .proximity import async_assign_ring_area, resolve_proxy_area
from .proximity_repairs import async_check_proxies_without_area

if TYPE_CHECKING:
    from collections.abc import Callable

    from .backfill import BackfillManager
    from .data import ColmiRingConfigEntry
    from .motion_manager import MotionManager
    from .proximity import ProxyArea
    from .touch_manager import TouchManager

# Returned by _async_try_poll when the ring refused the poll because another
# session holds its single link. Distinct from None (every attempt failed):
# a busy refusal is not a connection fault and must not count towards the
# consecutive-failure budget.
_POLL_BUSY = object()


@dataclass(frozen=True, slots=True)
class _Sighting:
    """
    One advertisement of the ring, as heard by one proxy.

    ``signal`` is the hearing proxy's own RSSI measurement (dBm), or None
    when the sample carried no usable level; a level-less sighting still
    joins the pool and can still win the vote on count, it just never
    ranks among the strongest.
    """

    when: float  # monotonic seconds
    source: str  # MAC of the proxy that heard it
    signal: int | None


# https://developers.home-assistant.io/docs/integration_fetching_data#coordinated-single-api-poll-for-data-for-all-entities
class ColmiRingDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    config_entry: ColmiRingConfigEntry
    # Re-declared from HA's DataUpdateCoordinator (``timedelta | None``) so mypy
    # can resolve reads that precede the first assignment in this class.
    update_interval: timedelta | None

    # Communication failures inside one poll cycle: attempts and backoff.
    # The link is opened on demand for each poll (see SharedLink), so a
    # failure is usually transient: HA's scanner missed a few of the ring's
    # ~1 s advertisements, or one GATT connect hiccup. Each of those clears
    # within seconds, while the next scheduled poll is 5-30 minutes away -
    # so re-failing straight to UpdateFailed would strand the entities as
    # Unavailable for minutes over a glitch that lasts a second.
    _POLL_ATTEMPTS = 3
    _POLL_RETRY_BACKOFF_S = (2.0, 5.0)
    # Whole failed poll cycles tolerated, on top of the in-cycle retries,
    # before the entities are allowed to go Unavailable. This keeps a brief
    # walk out of range invisible while a genuinely gone ring still reports
    # as unavailable (rather than silently freezing) within a few intervals.
    _TOLERATED_FAILED_CYCLES = 2

    def __init__(
        self, *args: Any, backfill: BackfillManager | None = None, **kwargs: Any
    ) -> None:
        """Track the latest on-demand readings across normal polls."""
        super().__init__(*args, **kwargs)
        # Imports off-ring HR/activity samples into the recorder each poll.
        self.backfill = backfill
        # Set by async_setup_entry once the manager exists (it needs us to be
        # constructed first). While its ``holds_link`` is set we must not open
        # a connection of our own: the ring serves one central at a time, and
        # either of its two sessions (RAW stream, wave listener) owns that link.
        self.motion: MotionManager | None = None
        # Set by async_setup_entry on a ring with a touch surface (R08). Unlike
        # ``motion`` this never blocks a poll: the touch listener shares the
        # link. It lives here so each manager can cross-check the other through
        # the one object both already have, and so entities can reach it.
        self.touch: TouchManager | None = None
        # keys spo2 (int | None) and spo2_timestamp (datetime | None), or None
        self.spo2_reading: dict[str, Any] | None = None
        # keys heart_rate (int | None) and heart_rate_timestamp (datetime)
        # A live real-time reading, kept only while it is fresher than the
        # ring's logged HR sample (see _async_update_data precedence).
        self.hr_live: dict[str, Any] | None = None
        # {"hrv": int | None, "hrv_timestamp": datetime | None} or None.
        # The latest on-demand HRV reading from the Read HRV button; like
        # SpO2 it persists across polls (the Colmi poll data has no hrv key
        # of its own, so this overlay is the sensor's only Colmi source).
        self.hrv_reading: dict[str, Any] | None = None
        # Name of the on-demand measurement in progress ("heart rate", "SpO2",
        # ...), or None. The optical sensor takes one measurement at a time,
        # so the Read buttons and the Motion Stream switch grey out while this
        # is set (see ColmiRingEntity._watch_ring_busy).
        self.ring_busy: str | None = None
        self._busy_listeners: list[Callable[[str | None], None]] = []
        # True while the client is mid-transaction with the ring over BLE:
        # any command exchange in flight (including its wait for a reply or
        # echo) or any exclusive session (the RAW motion stream). Stamped
        # push-style by the clients' ``on_busy`` callbacks (see the
        # Busy binary sensor) rather than polled.
        self.link_busy = False
        self._link_busy_listeners: list[Callable[[bool], None]] = []
        # Consecutive poll cycles in which every attempt failed; see
        # _TOLERATED_FAILED_CYCLES.
        self._failed_cycles = 0
        # Wall-clock UTC time of the most recent sign of life from the ring:
        # an advertisement seen by HA's scanner, or any GATT notification we
        # received. Pushed (not polled): see async_note_ring_seen.
        self.last_seen: datetime | None = None
        # Source (adapter MAC) of the proxy credited with hearing the ring:
        # decided by the top-K proximity vote, not by which advertisement
        # arrived last (see _async_credit_proxy). GATT notifications carry no
        # source, so between polls the credit is simply retained.
        self.last_seen_source: str | None = None
        # RSSI (dBm) of the most recent advertisement the credited proxy
        # heard with a usable level - what the Signal Strength sensor
        # reports; None while no recent hearing by the winner carried one.
        self.last_seen_rssi: int | None = None
        # The Area (and floor) of the proxy currently credited, resolved from
        # the device/area registries when the credit is decided. Drives the
        # Area, Floor and device_tracker entities, and (via
        # _async_assign_ring_area) the ring's own device-registry area.
        # Re-resolved on every credit change and on a registry-change
        # listener (an area rename or a proxy being assigned a room takes
        # effect without waiting for the ring).
        self.last_seen_area: ProxyArea | None = None
        # Re-entrancy guard for _async_assign_ring_area: assigning the
        # ring's area fires EVENT_DEVICE_REGISTRY_UPDATED, whose listener
        # re-runs _async_resolve_area; the guard keeps that nested pass
        # from re-entering the write (the equality dedupe in
        # proximity.async_assign_ring_area is the backstop).
        self._ring_area_assigning = False
        # Last non-empty area name the ring was credited with, kept so the
        # Area Last Seen sensor survives a handover to an area-less proxy and
        # is restored from the recorder after a restart.
        self.area_last_seen: str | None = None
        # Every recent sighting of the ring (any proxy), oldest first, pruned
        # to the proximity pool on each advertisement (see _async_credit_proxy
        # for the age/size limits).
        self._sightings: deque[_Sighting] = deque()
        self._seen_listeners: list[Callable[[datetime], None]] = []
        # Monotonic time of the last doorbell-triggered poll request, so a
        # burst of new-data announcements causes at most one extra read (see
        # async_note_new_data).
        self._notice_poll_at: float | None = None
        # Set when a scheduled poll was skipped because the ring is absent
        # (link closed and no advertisement within PROXIMITY_MAX_AGE_S, see
        # _ring_absent). The next advertisement clears it and schedules the
        # catch-up refresh, so a ring that comes back reports within a
        # second instead of at the next scheduled poll.
        self._poll_skipped_absent = False

    # Throttle for the seen signal: the timestamp is floored to whole
    # seconds, so every advertisement/notification within the same second is
    # a no-op. The ring advertises about once per second and a live stream
    # notifies faster, so this bounds state writes (and thus recorder rows
    # for the entity) to roughly one per second without any timer.
    _SEEN_THROTTLE_S = 1.0

    @callback
    def async_note_ring_seen(
        self, source: str | None = None, rssi: int | None = None
    ) -> None:
        """
        Record that the ring was just heard from; push if the second moved.

        Called from HA's bluetooth advertisement callback (which passes the
        hearing scanner's source and that advertisement's RSSI) and from the
        GATT notification handlers of both protocol clients (no source: the
        ring was heard over an open link, not scanned). Advertisement
        sightings join the proximity pool and re-run the top-K vote; the
        push itself stays throttled to about once per second (the floored
        timestamp doubles as the throttle), except on a credit handover,
        which is worth reporting immediately.
        """
        mono = time.monotonic()
        credited_now = False
        if source:
            self._sightings.append(
                _Sighting(
                    when=mono,
                    source=source,
                    signal=rssi
                    if rssi is not None
                    and PROXIMITY_RSSI_FLOOR_DB < rssi <= PROXIMITY_RSSI_CEIL_DB
                    else None,
                ),
            )
            winner, score = self._async_credit_proxy(mono)
            credited_now = winner != self.last_seen_source
            self.last_seen_source = winner
            self.last_seen_rssi = score
            if credited_now or self.last_seen_area is None:
                self._async_resolve_area()
            if self._poll_skipped_absent:
                # The ring is back: wake the poll schedule now rather than
                # waiting out the current (possibly max-length) interval.
                self._poll_skipped_absent = False
                self.hass.async_create_task(
                    self.async_request_refresh(),
                    "colmi_ring_back_in_range_refresh",
                )
        seen = datetime.now(tz=UTC).replace(microsecond=0)
        if (
            not credited_now
            and self.last_seen is not None
            and seen - self.last_seen < timedelta(seconds=self._SEEN_THROTTLE_S)
        ):
            return
        self.last_seen = seen
        for listener in list(self._seen_listeners):
            try:
                listener(seen)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring seen-listener failed")

    @callback
    def _async_resolve_area(self) -> None:
        """
        Re-resolve the credited proxy's Area (and floor) from the registries.

        Called when the credit changes, on startup, and whenever the device or
        area registry changes (so renaming a room, or assigning a proxy to one,
        reaches the entities without waiting for the ring's next advertisement).
        Keeps ``area_last_seen`` sticky: an area name is only ever recorded, not
        cleared, so the Area Last Seen entity survives a handover to an
        area-less proxy.
        """
        source = self.last_seen_source
        area = resolve_proxy_area(self.hass, source) if source else None
        self.last_seen_area = area
        if area is not None and area.name:
            self.area_last_seen = area.name

        # Make the ring itself live where the credited proxy stands, not
        # just the Area sensor (when auto_assign_area is enabled). Runs
        # alongside every re-resolution (credit
        # change or registry edit), so assigning a proxy a room moves a
        # ring the proxy is already hearing, and a handover moves it to
        # the new room. A resolved area_id of None (no credit, unknown or
        # area-less proxy) leaves the device's current area untouched.
        self._async_assign_ring_area(area.area_id if area is not None else None)

        # Cheap, deduped, and only meaningful once we know the proxies, so it
        # runs alongside every area re-resolution (credit change or registry
        # edit) rather than on a timer.
        async_check_proxies_without_area(self.hass, self)

    @callback
    def _async_assign_ring_area(self, area_id: str | None) -> None:
        """
        Assign the ring's device entry to ``area_id`` (see proximity).

        Best-effort and never raises into the seen path: this runs from
        the advertisement callback, so a registry hiccup must not lose
        the sighting. The ``_ring_area_assigning`` guard stops the
        EVENT_DEVICE_REGISTRY_UPDATED fired by our own write from
        re-entering here via _async_on_registry_change.

        Suppressed entirely when the ``auto_assign_area`` option is off:
        the Area/Floor sensors keep reporting the credited proxy's room,
        but the device entry is left alone so a manual Area assignment
        on the device page is never overwritten. Read live on every
        re-resolution (like the proximity tunables), so toggling it in
        the options flow takes effect on the next sighting without
        waiting for a reload.
        """
        if not area_id or getattr(self, "_ring_area_assigning", False):
            return
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return
        options = getattr(entry, "options", None) or {}
        if not bool(options.get(CONF_AUTO_ASSIGN_AREA, DEFAULT_AUTO_ASSIGN_AREA)):
            return
        self._ring_area_assigning = True
        try:
            async_assign_ring_area(self.hass, entry.entry_id, area_id)
        except Exception:  # noqa: BLE001
            LOGGER.debug(
                "Colmi ring: assigning ring device to area %s failed",
                area_id,
                exc_info=True,
            )
        finally:
            self._ring_area_assigning = False

    @callback
    def async_start_area_tracking(self) -> None:
        """
        Resolve the area now and repaint on area/device registry changes.

        Called by async_setup_entry after the first advertisement callback is
        registered, so the Area/Floor/device_tracker entities are correct even
        if the ring happens to be silent at startup.
        """
        self._async_resolve_area()
        # Neither registry module exposes a module-level listen helper (both
        # hallucinated calls crashed every entry's setup with an AttributeError,
        # 2026-12). The supported contract is the bus events: they fire for every
        # area/device create, rename and delete, exactly what the listener needs.
        unsub_area = self.hass.bus.async_listen(
            area_registry_helper.EVENT_AREA_REGISTRY_UPDATED,
            self._async_on_registry_change,
        )
        unsub_dev = self.hass.bus.async_listen(
            device_registry_helper.EVENT_DEVICE_REGISTRY_UPDATED,
            self._async_on_registry_change,
        )
        self.config_entry.async_on_unload(unsub_area)
        self.config_entry.async_on_unload(unsub_dev)

    @callback
    def _async_on_registry_change(self, _event: object) -> None:
        """An area or device changed; re-resolve the credited proxy's area."""
        self._async_resolve_area()
        seen = self.last_seen or datetime.now(tz=UTC).replace(microsecond=0)
        for listener in list(self._seen_listeners):
            try:
                listener(seen)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring seen-listener failed")

    @callback
    def _async_credit_proxy(self, now: float) -> tuple[str | None, int | None]:
        """
        Which proxy to credit with the ring, and its smoothed signal level.

        The top-K vote over the sighting pool: keep the pool's K strongest
        samples (by the hearing proxy's own RSSI; level-less sightings rank
        below any measured one), and the source holding the most of those K
        slots is the winner. Deep fades sort themselves out of the top, and
        a proxy earns slots in proportion to how strongly - not merely how
        often - it hears the ring, so sparse but honest capture (WiFi-
        time-shared ESP32 proxies) is represented by its true share of the
        strong evidence. The incumbent keeps the credit unless a challenger
        beats its slot count by the configured vote margin, which is what
        makes a single lucky sample, or a window of ordinary multipath
        noise, unable to move the ring to another room. When the pool is
        empty (nothing heard within the age limit) the current credit is
        retained; presence is the Last Seen sensor's job, not this one's.
        Samples measured below the configured signal floor never join the
        vote, and a pool where nothing clears it yields no credit (None):
        the room is genuinely unknown, not whichever proxy least-badly heard
        a ring that is really at the neighbor's house.

        The reported level is simply the most recent usable RSSI the
        winner measured: the sensor answers "how strongly does *that
        proxy* hear the ring *right now*", and staleness is already
        covered by the Last Seen sensor.

        N, K and the margin are options, clamped on every read so a bad
        stored value (or a K larger than N) can never wedge the vote.
        """
        options = self.config_entry.options
        pool_size = clamp_proximity_samples_n(options.get(CONF_PROXIMITY_SAMPLES_N))
        top_k = clamp_proximity_top_k(options.get(CONF_PROXIMITY_TOP_K), pool_size)
        vote_margin = clamp_proximity_vote_margin(
            options.get(CONF_PROXIMITY_VOTE_MARGIN)
        )
        min_rssi = clamp_proximity_min_rssi(options.get(CONF_PROXIMITY_MIN_RSSI))

        # Prune from the left (chronological): expired samples first, then
        # over-capacity ones, so the pool is both bounded and fresh.
        pool = self._sightings
        while pool and (
            now - pool[0].when > PROXIMITY_MAX_AGE_S or len(pool) > pool_size
        ):
            pool.popleft()
        if not pool:
            return self.last_seen_source, self.last_seen_rssi

        # The signal floor: measured samples weaker than it cannot earn a
        # top-K slot, so a distant proxy (the neighbor's house) cannot win
        # the vote no matter how many of its own weak samples the pool holds.
        # When *nothing* clears it, report no credit at all - Area/tracker
        # go unknown rather than crowning the least-bad proxy. Unmeasured
        # sightings (None) stay eligible: they never outrank a measured one,
        # and dropping them would blind the vote where a proxy reports no RSSI.
        eligible = [s for s in pool if s.signal is None or s.signal >= min_rssi]
        if not eligible:
            return None, None

        top = sorted(
            eligible,
            key=lambda s: (
                s.signal is not None,
                s.signal if s.signal is not None else 0,
            ),
            reverse=True,
        )[:top_k]
        votes = Counter(sighting.source for sighting in top)

        # Strongest sample per source within the selection, for challenger
        # and tie-break comparisons only; the reported level is separate.
        best: dict[str, int] = {}
        for sighting in top:
            if sighting.signal is None:
                continue
            stored = best.get(sighting.source)
            if stored is None or sighting.signal > stored:
                best[sighting.source] = sighting.signal

        def fresh_signal_of(source: str) -> int | None:
            """Latest usable level the source measured, newest first."""
            for sighting in reversed(pool):
                if sighting.source == source and sighting.signal is not None:
                    return sighting.signal
            return None

        def newest_when_of(source: str) -> float:
            """Monotonic stamp of the source's newest sighting in the pool."""
            for sighting in reversed(pool):
                if sighting.source == source:
                    return sighting.when
            return 0.0

        current = self.last_seen_source
        if current is not None and current in votes:
            incumbent_votes = votes[current]
            # A challenger may only take the credit away (a handover) when its
            # own newest sighting is fresh: the same advertisement reaches two
            # proxies offset in time, so a lagging proxy must not win on a
            # stale copy merely because the incumbent's aged out first. The
            # incumbent is exempt - coasting on older evidence is allowed,
            # initiating a move is not.
            contenders = [
                (src, count)
                for src, count in votes.items()
                if src != current
                and count >= incumbent_votes + vote_margin
                and now - newest_when_of(src) <= PROXIMITY_CHALLENGE_MAX_AGE_S
            ]
            if not contenders:
                return current, fresh_signal_of(current)
            # Among eligible challengers, most slots wins; equal slots goes
            # to the one with the single strongest reading.
            winner, _ = max(
                contenders,
                key=lambda sc: (sc[1], best.get(sc[0], PROXIMITY_RSSI_FLOOR_DB)),
            )
        else:
            # No credit yet, or the holder heard nothing lately: plain
            # plurality, ties broken by the strongest single reading.
            winner = max(
                votes,
                key=lambda src: (votes[src], best.get(src, PROXIMITY_RSSI_FLOOR_DB)),
            )
        return winner, fresh_signal_of(winner)

    def add_seen_listener(
        self, listener: Callable[[datetime], None]
    ) -> Callable[[], None]:
        """Learn each (throttled) moment the ring is heard from; unsub returned."""
        self._seen_listeners.append(listener)
        return lambda: self._remove_seen_listener(listener)

    def _remove_seen_listener(self, listener: Callable[[datetime], None]) -> None:
        if listener in self._seen_listeners:
            self._seen_listeners.remove(listener)

    @callback
    def async_note_battery(self, info: battery.BatteryInfo) -> None:
        """
        Adopt an unsolicited battery report the ring pushed (0x73).

        Called synchronously from the client's notification callback when the
        ring announces its battery without being asked - typically charger on
        or off. The polled 0x03 read stays the primary source; this only
        overwrites the two battery keys in the last poll's data and repaints
        the existing Battery sensor and Charging binary sensor immediately,
        instead of letting them sit on a stale value for a whole poll
        interval. The next successful poll re-reads the battery anyway, so
        nothing here needs to be aged out.

        Silent by design, like a poll: a new value is visible on the entities
        themselves, and a ring that re-announces (or re-announces the same
        value) would otherwise write a log line every time it moves.
        """
        if self.data is None:
            # No poll yet: the first poll reads the battery anyway, so a push
            # that lands during setup has nothing to improve on.
            return
        if (
            self.data.get("battery_level") == info.battery_level
            and bool(self.data.get("battery_charging")) == info.charging
        ):
            return
        self.data["battery_level"] = info.battery_level
        self.data["battery_charging"] = info.charging
        self.async_update_listeners()

    @callback
    def async_note_activity(self, info: notifications.ActivityInfo) -> None:
        """
        Log a live activity report the ring pushed (0x73 sub 0x12).

        Deliberately NOT overlaid onto the entities. The three fields
        behave like day counters, but the one of them we can cross-check
        against the polled day log says otherwise: a real push carried
        5 998 082 raw calories against a polled 158 kcal for the same
        period - 5998 kcal under this integration's verified
        thousandths-of-kcal convention, 599 808 under the upstream
        tenth-kcal reading, and a plausible ~1434 only if the field were
        joules. The window is unsettled too: the ring's "day" appears to
        roll over around 8 PM local rather than midnight, so even the
        steps and distance (whose only guard was monotonicity, which a
        longer-window counter always passes) can be trusted only as
        evidence, not as values.

        Until both questions are pinned down, the polled day log stays
        the sole source for the activity entities, and each push is
        logged at debug with both sides and the frame verbatim: anyone
        running the integration with debug on accumulates the data
        needed to decode the channel instead of the integration guessing
        from it.
        """
        polled = self.data if self.data is not None else {}
        LOGGER.debug(
            "Colmi ring live-activity push: steps=%d distance=%dm"
            " calories_raw=%d (reads as %.3f kcal if thousandths,"
            " %.1f kcal if tenths, %.1f kcal if joules);"
            " last poll: steps=%s distance=%s calories=%s; frame %s",
            info.steps,
            info.distance_m,
            info.calories_raw,
            info.calories_raw / 1000,
            info.calories_raw / 10,
            info.calories_raw / 4184,
            polled.get("steps"),
            polled.get("distance"),
            polled.get("calories"),
            info.frame.hex(" "),
        )

    # Floor between doorbell-triggered reads: the ring announces a new
    # heart-rate and SpO2 sample back to back, and each announcement is
    # worth at most one read - the read fetches the metric's whole day log,
    # so it always catches up with whatever the ring has logged.
    _NOTICE_POLL_COOLDOWN_S = 60.0

    @callback
    def async_note_new_data(self, metric: str) -> None:
        """
        Targeted-read the metric a 0x73 doorbell announced (no coordinator poll).

        The 0x73 sub-commands for heart rate and SpO2 carry no values, only
        "I just logged something" (verified against the codec's observations),
        so the sample has to be fetched. But it is fetched narrowly: the
        client reads that metric's log alone, on one link transaction. This
        is opportunistic, not required: the regular schedule would fetch the
        same sample on its next tick; the doorbell just shortens the wait,
        without the scheduled poll's other groups and without disturbing the
        poll schedule (a requested targeted read never reschedules anything).

        Skipped while an on-demand measurement or the RAW motion stream owns
        the ring: the measurement's own result already updates the sensors,
        and a read would only bounce off the busy link. The cooldown coalesces
        the announce bursts the periodic monitoring produces.
        """
        if self.ring_busy is not None:
            return
        if self.motion is not None and self.motion.holds_link:
            return
        now = time.monotonic()
        if (
            self._notice_poll_at is not None
            and now - self._notice_poll_at < self._NOTICE_POLL_COOLDOWN_S
        ):
            return
        self._notice_poll_at = now
        # Called from bleak's notification callback, i.e. synchronously: hand
        # the read to the loop rather than merely creating the coroutine.
        self.hass.async_create_task(
            self._async_read_doorbell(metric),
            f"colmi_ring_{metric.replace(' ', '_')}_notice_read",
        )

    async def _async_read_doorbell(self, metric: str) -> None:
        """Run the targeted doorbell read and fold its patch into the data.

        The patch touches only the announced metric's keys; the cached data
        keeps everything else. Failures are debug-only: this read is an
        opportunist - the next scheduled poll re-reads the metric anyway.
        """
        client = self.config_entry.runtime_data.client
        try:
            # Both client families expose this; the Colmi one performs the
            # targeted single-metric read, the Yucheng one no-ops (nothing
            # wires it for that family anyway).
            patch = await client.async_read_doorbell_metric(metric)
        except ColmiRingApiClientBusyError:
            LOGGER.debug(
                "Colmi ring doorbell read of %s skipped: the link is busy",
                metric,
            )
            return
        except Exception:  # noqa: BLE001
            LOGGER.debug("Colmi ring doorbell read of %s failed", metric, exc_info=True)
            return
        if not patch or self.data is None:
            return
        data = {**self.data, **patch}
        if "heart_rate" in patch and self._heart_rate_is_stale(data):
            # Same off-finger gate the scheduled poll applies: a fresh-zero
            # day log means the ring is not on skin, so report unknown rather
            # than a sample from before it came off.
            data["heart_rate"] = None
            data["heart_rate_timestamp"] = None
            self.hr_live = None
        self._apply_spo2_reading(data)
        self._apply_live_heart_rate(data)
        self.async_set_updated_data(data)

    def add_busy_listener(
        self, listener: Callable[[str | None], None]
    ) -> Callable[[], None]:
        """Learn when a measurement starts or stops; returns an unsubscribe."""
        self._busy_listeners.append(listener)
        return lambda: self._remove_busy_listener(listener)

    def _remove_busy_listener(self, listener: Callable[[str | None], None]) -> None:
        if listener in self._busy_listeners:
            self._busy_listeners.remove(listener)

    @callback
    def async_set_ring_busy(self, running: str | None) -> None:
        """Announce a measurement starting (its name) or finishing (None)."""
        if self.ring_busy == running:
            return
        self.ring_busy = running
        for listener in list(self._busy_listeners):
            try:
                listener(running)
            except Exception:  # noqa: BLE001
                # One bad listener must not strand the rest.
                LOGGER.exception("Colmi ring busy-state listener failed")

    def add_link_busy_listener(
        self, listener: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Learn when a BLE transaction starts or stops; returns an unsubscribe."""
        self._link_busy_listeners.append(listener)
        return lambda: self._remove_link_busy_listener(listener)

    def _remove_link_busy_listener(self, listener: Callable[[bool], None]) -> None:
        if listener in self._link_busy_listeners:
            self._link_busy_listeners.remove(listener)

    @callback
    def async_set_link_busy(self, busy: bool) -> None:
        """
        Announce that a BLE transaction started (True) or ended (False).

        Wired as the clients' ``on_busy`` callback: the Colmi ``SharedLink``
        fires it around every transaction and exclusive lease, the Yucheng
        client around each session's claim of the ring's single link. Runs on
        the HA loop (both clients do all their I/O there), so listener
        exceptions are contained the same way as the measurement ones.
        """
        busy = bool(busy)
        if self.link_busy == busy:
            return
        self.link_busy = busy
        for listener in list(self._link_busy_listeners):
            try:
                listener(busy)
            except Exception:  # noqa: BLE001
                # One bad listener must not strand the rest.
                LOGGER.exception("Colmi ring link-busy listener failed")

    @callback
    def async_patch_preferences(self, **kwargs: Any) -> None:
        """
        Merge confirmed preference values into the cached poll data.

        Called by the monitoring switches after a settings write whose
        readback already confirmed the new state, so the switch entities
        update immediately without waiting for a full poll. Only the keys
        passed as arguments are overwritten; everything else in the cached
        data is preserved.
        """
        if self.data is None:
            return
        self.async_set_updated_data({**self.data, **kwargs})

    def _is_ycbt(self) -> bool:
        """True when this entry's ring speaks the Yucheng YCBT protocol."""
        return self.config_entry.data.get(CONF_DEVICE_FAMILY) == FAMILY_YCBT

    @property
    def _ycbt_monitor_interval(self) -> int:
        """
        The Yucheng sampling cadence this entry's options ask for.

        The family has no interval read opcode, so the option value is the
        source of truth: the number entity writes it, and the client's init
        burst re-applies it to the ring on every connect.
        """
        return clamp_ycbt_monitor_interval(
            self.config_entry.options.get(
                CONF_YCBT_MONITOR_INTERVAL, DEFAULT_YCBT_MONITOR_INTERVAL
            )
        )

    @staticmethod
    def _prefer_newer_hr(data: dict[str, Any], live: dict[str, Any]) -> bool:
        """True if the live reading is usable and at least as new as logged."""
        return ColmiRingDataUpdateCoordinator._prefer_newer(
            data, live, "heart_rate", "heart_rate_timestamp"
        )

    @staticmethod
    def _prefer_newer(
        data: dict[str, Any],
        live: dict[str, Any],
        value_key: str,
        ts_key: str,
    ) -> bool:
        """True if the on-demand reading is usable and at least as new as polled."""
        live_value = live.get(value_key)
        if live_value is None:
            return False
        live_ts = live.get(ts_key)
        logged_ts = data.get(ts_key)
        if live_ts is None:
            return logged_ts is None
        if logged_ts is None:
            return True
        return live_ts >= logged_ts

    async def _async_backfill_flags(self) -> tuple[bool, bool, bool, bool]:
        """
        (hr_enabled, steps_enabled, hrv_enabled, include_previous_day) per poll.

        A single option now drives every metric: when backfill is on, the
        ring's whole out-of-range backlog (heart rate, steps and HRV alike)
        is recovered; when off, nothing is imported.

        Ask the API client for yesterday's UTC-day ring log until the
        backfill manager records that day as fetched-and-imported: the ring
        keys its logs to UTC days, so e.g. a UTC-7 user's workday samples
        sit mostly in the previous UTC day's log - and those rows sort
        *below* the (today-based) watermark, so the watermark alone can
        never surface them.
        """
        enabled = bool(self.config_entry.options.get(CONF_BACKFILL_ON_RECONNECT, True))
        hr_enabled = steps_enabled = hrv_enabled = enabled
        include_previous_day = False
        if self.backfill is not None:
            prev_day = (
                (date_utils.start_of_day(date_utils.now()) - timedelta(days=1))
                .date()
                .isoformat()
            )
            include_previous_day = await self.backfill.async_needs_day(
                prev_day, hr_enabled=hr_enabled, steps_enabled=steps_enabled
            )
        return hr_enabled, steps_enabled, hrv_enabled, include_previous_day

    async def _async_try_poll(self, *, include_previous_day: bool) -> Any:
        """
        Poll once, retrying transient BLE failures inside this cycle.

        Returns the data dict on success, ``_POLL_BUSY`` if the ring's single
        link is held by another session, or ``None`` if every attempt failed
        with a communication error (the caller decides how many failed cycles
        to tolerate before reporting the device unavailable).

        The retry lives here rather than in the client because only the
        coordinator knows the cost of failing: the entities go Unavailable
        for a whole poll interval, so anything recoverable in a few seconds
        is worth retrying now instead of at the next scheduled refresh.
        """
        for attempt in range(self._POLL_ATTEMPTS):
            if attempt:
                await asyncio.sleep(
                    self._POLL_RETRY_BACKOFF_S[
                        min(attempt - 1, len(self._POLL_RETRY_BACKOFF_S) - 1)
                    ]
                )
            try:
                return await self.config_entry.runtime_data.client.async_get_data(
                    include_previous_day=include_previous_day,
                )
            except ColmiRingApiClientBusyError:
                return _POLL_BUSY
            except ColmiRingApiClientAuthenticationError as exception:
                raise ConfigEntryAuthFailed(exception) from exception
            except ColmiRingApiClientError as exception:
                # WARNING (diagnostic, R08): the user's HA log only shows
                # WARNING+, and "the R08 shows nothing" needs to distinguish
                # a failing poll from a poll that succeeds but finds an empty
                # ring log. Capped at the attempt count per cycle.
                LOGGER.warning(
                    "Colmi ring poll attempt %s/%s failed: %s",
                    attempt + 1,
                    self._POLL_ATTEMPTS,
                    exception,
                )
            except Exception as exception:
                # A bug, not radio noise: do not retry it, and keep the
                # traceback in the log for diagnosis.
                LOGGER.exception("Unexpected error updating Colmi ring")
                raise UpdateFailed(exception) from exception
        # Every attempt failed; the caller decides whether this cycle is the
        # one that finally reports the device unavailable.
        return None

    @property
    def ring_present(self) -> bool:
        """
        True when the ring is connected or heard advertising recently.

        Public presence signal for the device_tracker entity: the inverse of
        ``_ring_absent``, i.e. an open GATT link, or an advertisement within
        PROXIMITY_MAX_AGE_S. Before the first sighting resolves this is False
        (unknown reads as away), matching how the tracker should look on a
        cold start.
        """
        return not self._ring_absent()

    def recent_sources(self) -> list[str]:
        """
        Distinct proxy sources in the current sighting pool, in sighting order.

        Used by the area-less-proxy repair: any proxy that is actively hearing
        the ring is one the user should have assigned to a room, since it is a
        candidate to win the credit and thus name the ring's Area.
        """
        seen: dict[str, None] = {}
        for sighting in self._sightings:
            seen.setdefault(sighting.source, None)
        return list(seen)

    def _ring_absent(self) -> bool:
        """
        True when the link is closed and no advertisement was heard lately.

        A ring advertises about once per second while disconnected (it
        pauses primary advertising only while a central holds a GATT
        connection), so the advertisement pool - the sightings, pruned to
        PROXIMITY_MAX_AGE_S by the proximity vote - is an authoritative
        presence signal independent of polls: an off, charged, or
        walked-out-of-range ring falls silent within that window. The
        sightings deque holds advertisements only (GATT notifications carry
        no source), so a connected-then-dropped link cannot keep the pool
        artificially fresh. While a link is open the ring is by definition
        present, so the connected check runs first.
        """
        try:
            if self.config_entry.runtime_data.client.connected:
                return False
        except AttributeError:
            # No runtime_data yet (setup's very first refresh): do not skip.
            return False
        if not self._sightings:
            return True
        return time.monotonic() - self._sightings[-1].when > PROXIMITY_MAX_AGE_S

    async def _async_update_data(self) -> Any:
        """Update data via library (merging persisted on-demand readings)."""
        if self.motion is not None and self.motion.holds_link:
            # The RAW motion stream holds the ring's single GATT link
            # exclusively. Rather than fight it for the connection, keep the
            # last known values and resume on the next scheduled tick once it
            # closes. History backfill pauses too, which is harmless: it
            # is idempotent and picks the backlog up on the next real poll.
            # Wave detection is deliberately absent from this gate: it shares
            # the link, and its commands only queue briefly behind the link's
            # transaction lock.
            return self.data
        if self._ring_absent():
            # The ring is neither connected nor heard advertising: every
            # poll attempt would just burn the ~10 s resolve timeout (times
            # the retry backoff) for a device that is off, charging, or out
            # of range - measured overnight at hundreds of wasted attempts
            # for a pair of such rings. Keep the last known values quietly
            # (no failed-cycle counting: silence is absence, not a fault);
            # async_note_ring_seen schedules the catch-up refresh the
            # instant an advertisement returns.
            self._poll_skipped_absent = True
            silent_for = (
                time.monotonic() - self._sightings[-1].when
                if self._sightings
                else float("inf")
            )
            LOGGER.debug(
                "Colmi ring poll skipped: no link and no advertisement for"
                " %.0fs (> %.0fs); waiting for the ring to reappear",
                silent_for,
                PROXIMITY_MAX_AGE_S,
            )
            return self.data
        (
            hr_enabled,
            steps_enabled,
            hrv_enabled,
            include_previous_day,
        ) = await self._async_backfill_flags()
        data = await self._async_try_poll(include_previous_day=include_previous_day)
        if data is _POLL_BUSY:
            # The link was busy for longer than the poll's short wait: the
            # motion stream claimed it between the gate above and here
            # (toggling it on races a poll already in flight), or a wave
            # arm/disarm write is just finishing. That is not a fault to
            # report, so keep the last known values and let the next poll
            # proceed normally.
            LOGGER.debug(
                "Colmi ring poll skipped: the ring is busy with another session"
            )
            return self.data
        if data is None:
            # Every attempt in this cycle failed with a communication error.
            # Tolerate a few consecutive failed cycles (the ring briefly out
            # of range) before letting the entities go Unavailable, so a
            # second-or-two of BLE noise does not blank minutes of history.
            self._failed_cycles += 1
            # No successful poll yet (first refresh during setup): keep the
            # original behaviour of failing loudly so HA retries the config
            # entry instead of setting it up with no data.
            if self.data is None or self._failed_cycles > self._TOLERATED_FAILED_CYCLES:
                msg = (
                    "Colmi ring unreachable for"
                    f" {self._failed_cycles} consecutive poll cycles"
                )
                raise UpdateFailed(msg)
            LOGGER.debug(
                "Colmi ring poll cycle failed (%s/%s tolerated before"
                " reporting unavailable)",
                self._failed_cycles,
                self._TOLERATED_FAILED_CYCLES,
            )
            return self.data
        self._failed_cycles = 0
        # A partial poll - one that yielded to a waiting user transaction at
        # one of its group boundaries - skipped the history groups and
        # returned None for those keys. Carry the previous values forward so
        # the path does not blank the stress/temperature/sleep/hrv/spo2
        # sensors until the next complete poll.
        # The client's poll_partial flag is what distinguishes a skipped read
        # from a ring that genuinely has no value (e.g. its monitoring switch
        # is off): a complete poll's None is real and must not be carried.
        if data.get("poll_partial") and self.data is not None:
            for key in (
                "stress",
                "stress_timestamp",
                "hrv",
                "hrv_timestamp",
                "hrv_entries",
                "skin_temperature",
                "skin_temperature_timestamp",
                "sleep_stage",
                "sleep_stage_timestamp",
                "spo2",
                "spo2_timestamp",
                "sport_bins",
                "prev_day",
            ):
                # A skipped scalar read is None, a skipped list read is [] (the
                # partial shape's default); both are "not read yet", so carry
                # the previous value. A scalar 0 is a real reading and stays.
                fresh = data.get(key)
                missing = fresh is None or (isinstance(fresh, list) and not fresh)
                if missing and self.data.get(key) is not None:
                    data[key] = self.data[key]
        self._apply_spo2_reading(data)
        self._apply_live_heart_rate(data)
        self._apply_hrv_reading(data)
        if self._heart_rate_is_stale(data):
            # The newest sample is old enough that the ring is almost certainly
            # off the finger; report "unknown" instead of a stale value.
            if data.get("heart_rate") is not None:
                LOGGER.debug(
                    "Colmi ring heart-rate sample is stale; clearing heart rate"
                    " (hr_zero_reading=%s)",
                    data.get("hr_zero_reading"),
                )
            data["heart_rate"] = None
            data["heart_rate_timestamp"] = None
            self.hr_live = None
        # Independent of the live-state logic above: samples the ring recorded
        # while out of range belong in the history even when the live sensor is
        # currently stale/unknown. Backfill writes to the recorder (SQLite),
        # not the BLE link, so it runs as a background task instead of holding
        # up the coordinator's refresh completion: a slow recorder write must
        # not delay the entities' state update or the next scheduled poll.
        if self.backfill is not None:
            self.hass.async_create_task(
                self._async_backfill(data, hr_enabled, steps_enabled, hrv_enabled),
                "colmi_ring_backfill",
            )
        self._apply_poll_interval(data)
        return data

    async def _async_backfill(
        self,
        data: dict[str, Any],
        hr_enabled: bool,
        steps_enabled: bool,
        hrv_enabled: bool,
    ) -> None:
        """Run one history-backfill pass; errors are logged, never raised."""
        if self.backfill is None:
            return
        try:
            await self.backfill.async_sync(
                data,
                hr_enabled=hr_enabled,
                steps_enabled=steps_enabled,
                hrv_enabled=hrv_enabled,
                retry_day=data.get("prev_day"),
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("Colmi ring history backfill errored")

    def _apply_spo2_reading(self, data: dict[str, Any]) -> None:
        """
        Overlay the on-demand SpO2 reading while it is the fresher sample.

        Polls now carry history-derived spo2 keys from the Colmi 0x2A day log,
        so the Read-SpO2-button reading in ``spo2_reading`` wins only while it
        is at least as new as the polled sample - exactly like the HRV and live
        heart-rate overlays - and is dropped once the ring's history overtakes
        it. Rings without SpO2 history capability keep the button reading
        (their polled spo2 stays None, so _prefer_newer always accepts it).
        """
        if self.spo2_reading is not None:
            if self._prefer_newer(data, self.spo2_reading, "spo2", "spo2_timestamp"):
                data["spo2"] = self.spo2_reading.get("spo2")
                data["spo2_timestamp"] = self.spo2_reading.get("spo2_timestamp")
            else:
                self.spo2_reading = None
        data.setdefault("spo2", None)
        data.setdefault("spo2_timestamp", None)

    def _apply_live_heart_rate(self, data: dict[str, Any]) -> None:
        """
        Overlay the on-demand live heart rate while it is the fresher sample.

        Heart rate precedence: a live reading wins only while it is fresher
        than the ring's own logged sample, so the 5-min log poll naturally
        overtakes once the ring records a newer HR sample.
        """
        if self.hr_live is None:
            return
        if self._prefer_newer_hr(data, self.hr_live):
            data["heart_rate"] = self.hr_live.get("heart_rate")
            data["heart_rate_timestamp"] = self.hr_live.get("heart_rate_timestamp")
        else:
            self.hr_live = None

    def _apply_hrv_reading(self, data: dict[str, Any]) -> None:
        """
        Overlay the persisted on-demand HRV reading while it is the fresher one.

        Polls carry history-derived hrv keys on both families now (the Yucheng
        all-metrics stream, and the Colmi 0x39 HRV log). The Read-HRV-button
        reading in ``hrv_reading`` therefore wins only while it is at least as
        new as the polled sample, exactly like the live heart rate does
        against the ring's HR log; once history overtakes it, it is dropped.
        """
        if self.hrv_reading is not None:
            if self._prefer_newer(data, self.hrv_reading, "hrv", "hrv_timestamp"):
                data["hrv"] = self.hrv_reading.get("hrv")
                data["hrv_timestamp"] = self.hrv_reading.get("hrv_timestamp")
            else:
                self.hrv_reading = None
        data.setdefault("hrv", None)
        data.setdefault("hrv_timestamp", None)

    # Floor for the adaptive poll interval (Colmi family). The ring's HR log
    # is a 5-min slot grid, so polling faster than that can never reveal a
    # new sample. Yucheng records carry minute-granular timestamps and their
    # sampling rate is ours to choose, so that family may poll faster.
    _MIN_POLL_MINUTES = 5
    _YCBT_MIN_POLL_MINUTES = 1

    def _apply_poll_interval(self, data: dict[str, Any]) -> None:
        """
        Match the poll cadence to the ring's sampling interval, capped.

        The ring only records a new HR sample once per its configured
        sampling interval, so polling faster just re-reads an unchanged log
        and wastes battery. We therefore poll at ``min(ring interval,
        configured max)``, floored at the 5-minute log grid. When the ring
        did not answer the settings query (Yucheng rings never do; a Colmi
        ring that dropped the query keeps its current interval rather than
        snapping to a default). ``DataUpdateCoordinator`` reads
        ``update_interval`` when scheduling the next refresh, so assigning
        it here retunes subsequent polls.
        """
        settings = data.get("hr_settings")
        if self._is_ycbt():
            # Yucheng family: no settings reply; the option the integration
            # pushes to the ring is the sampling interval.
            sample_minutes = self._ycbt_monitor_interval
        elif not isinstance(settings, HeartRateLogSettings):
            return
        else:
            sample_minutes = settings.interval
        floor = (
            self._YCBT_MIN_POLL_MINUTES if self._is_ycbt() else self._MIN_POLL_MINUTES
        )
        try:
            max_minutes = int(
                self.config_entry.options.get(
                    CONF_POLL_MAX_INTERVAL, DEFAULT_POLL_MAX_INTERVAL
                )
            )
        except (TypeError, ValueError):
            max_minutes = DEFAULT_POLL_MAX_INTERVAL
        minutes = max(
            floor,
            min(sample_minutes, max_minutes),
        )
        new_interval = timedelta(minutes=minutes)
        if self.update_interval != new_interval:
            LOGGER.debug(
                "Colmi ring poll interval set to %s (sampling %s min, max %s min)",
                new_interval,
                sample_minutes,
                max_minutes,
            )
            self.update_interval = new_interval

    def _heart_rate_is_stale(self, data: dict[str, Any]) -> bool:
        """
        True if the newest HR sample is older than the staleness threshold.

        The threshold is ``stale_polls * poll_interval + ring sample interval +
        5 min slack`` so a *worn* ring (whose newest sample is naturally one
        logging interval old) is never falsely cleared: with the default of 0
        extra polls, the sensor still goes unknown within about one logging
        interval of the ring leaving the finger, instead of waiting until
        midnight like the ring's daily log would.
        """
        timestamp = data.get("heart_rate_timestamp")
        if data.get("heart_rate") is None or not isinstance(timestamp, datetime):
            return False
        try:
            stale_polls = int(self.config_entry.options.get(CONF_HR_STALE_POLLS, 3))
        except (TypeError, ValueError):
            stale_polls = 0
        poll_minutes = (
            self.update_interval.total_seconds() / 60
            if self.update_interval is not None
            else 5.0
        )
        settings = data.get("hr_settings")
        interval_minutes = (
            settings.interval
            if isinstance(settings, HeartRateLogSettings)
            # Yucheng rings have no settings reply; Colmi rings that failed the
            # settings query fall back to a conservative typical interval.
            else (self._ycbt_monitor_interval if self._is_ycbt() else 15)
        )
        threshold = timedelta(minutes=stale_polls * poll_minutes + interval_minutes + 5)
        return datetime.now(tz=UTC) - timestamp > threshold

    def apply_spo2(self, reading: dict[str, Any]) -> None:
        """Store a fresh SpO2 reading and push it to entities immediately."""
        self.spo2_reading = reading
        data = dict(self.data) if self.data else {}
        data["spo2"] = reading.get("spo2")
        data["spo2_timestamp"] = reading.get("spo2_timestamp")
        self.async_set_updated_data(data)

    def apply_skin_temperature(self, reading: dict[str, Any]) -> None:
        """
        Push a fresh skin-temperature reading to entities immediately.

        Unlike SpO2 the Yucheng client persists the reading itself (it is
        what every later poll re-publishes), so the coordinator only has
        to make this press land now instead of at the next poll.
        """
        data = dict(self.data) if self.data else {}
        data["skin_temperature"] = reading.get("skin_temperature")
        data["skin_temperature_timestamp"] = reading.get("skin_temperature_timestamp")
        self.async_set_updated_data(data)

    def apply_hrv(self, reading: dict[str, Any]) -> None:
        """Store a fresh HRV reading and push it to entities immediately."""
        self.hrv_reading = reading
        data = dict(self.data) if self.data else {}
        data["hrv"] = reading.get("hrv")
        data["hrv_timestamp"] = reading.get("hrv_timestamp")
        self.async_set_updated_data(data)

    def apply_heart_rate(self, reading: dict[str, Any]) -> None:
        """Store a fresh live HR reading and push it to entities immediately."""
        self.hr_live = reading
        data = dict(self.data) if self.data else {}
        data["heart_rate"] = reading.get("heart_rate")
        data["heart_rate_timestamp"] = reading.get("heart_rate_timestamp")
        self.async_set_updated_data(data)

    def async_clear_heart_rate(self) -> None:
        """
        Drop the published heart rate and push "unknown" to entities now.

        Called when the motion stream opens. Polling stops for the duration, so
        leaving the last value in place would present a frozen measurement as
        though it were live; the sensor recovers on the refresh that follows the
        stream closing.
        """
        if not self.data or self.data.get("heart_rate") is None:
            self.hr_live = None
            return
        self.hr_live = None
        data = dict(self.data)
        data["heart_rate"] = None
        data["heart_rate_timestamp"] = None
        self.async_set_updated_data(data)
