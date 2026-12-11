"""
Owns the ring's two long-lived sessions and publishes what they report.

The manager is the only place that knows a session is open, which matters
because the ring serves a single central: while the RAW motion stream holds the
link exclusively, the data coordinator performs no BLE I/O at all (see its
``_async_update_data`` gate), so this class is also what tells the coordinator
to pause and resume. Wave detection, by contrast, shares the link: its reports
arrive as notifications and its occasional arm/disarm writes queue behind the
link's transaction lock, so polling continues while it is on.

Lifecycle
---------
``async_start`` and :meth:`async_start_waves` flip :attr:`is_streaming` and
:attr:`is_listening` *before* the connection is opened; the stream also clears
the published heart rate, so nothing can race a poll onto the link and a frozen
heart rate can never be mistaken for a live one. ``async_stop`` and
:meth:`async_stop_waves` (or the matching auto-off timer) end the session; when
the task finally returns, the coordinator is refreshed so any frozen sensors are
replaced with real data.

Everything here runs on the Home Assistant event loop. Packets arrive from a
notify callback, so the packet path must stay callback-safe: no awaiting, and
listeners are plain callbacks.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from .colmi_codec.motion import (
    AccelSample,
    parse_accel_packet,
    parse_gesture_packet,
    parse_realtime_accel_packet,
)
from .const import (
    CONF_GESTURE_HOLD_CHOP_S,
    CONF_GESTURE_HOLD_FLIP_S,
    CONF_GESTURE_HOLD_RAISED_S,
    CONF_GESTURE_HOLD_STILL_S,
    CONF_MOTION_HOLE_AXIS,
    CONF_MOTION_LOG_SAMPLES,
    CONF_MOTION_SENSOR_UPDATE_S,
    CONF_MOTION_STREAM_TIMEOUT,
    CONF_VERTICAL_FLAT_DEG,
    CONF_VERTICAL_UPRIGHT_DEG,
    CONF_WAVE_TIMEOUT,
    DEFAULT_GESTURE_HOLD_CHOP_S,
    DEFAULT_GESTURE_HOLD_FLIP_S,
    DEFAULT_GESTURE_HOLD_RAISED_S,
    DEFAULT_GESTURE_HOLD_STILL_S,
    DEFAULT_MOTION_HOLE_AXIS,
    DEFAULT_MOTION_SENSOR_UPDATE_S,
    DEFAULT_MOTION_STREAM_TIMEOUT,
    DEFAULT_VERTICAL_FLAT_DEG,
    DEFAULT_VERTICAL_UPRIGHT_DEG,
    DEFAULT_WAVE_TIMEOUT,
    GESTURE_EVENT_TYPE,
    LOGGER,
    STREAM_BUSY_MESSAGE,
    TOUCH_BUSY_MESSAGE,
    WAVE_BUSY_MESSAGE,
    WAVE_REPORT_COOLDOWN_S,
    realtime_vertical_slot,
    resolve_hole_axis,
    resolve_vertical_anchors,
    supports_realtime_motion_stream,
)
from .gestures import (
    GESTURE_WAVE,
    SOURCE_RING,
    GestureEvent,
    StreamGestureDetector,
    VerticalAngleTracker,
)
from .ring_identity import ring_model_name

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

    from .api import ColmiRingApiClient, MotionSession, WaveSession
    from .coordinator import ColmiRingDataUpdateCoordinator
    from .data import ColmiRingConfigEntry

# How long to let samples accumulate before judging the stream rate.
_RATE_PROBE_S = 5.0

# How far the median at-rest magnitude may sit from 1 g before the decode is
# treated as suspect. Generous, because a hand is never perfectly still.
_REST_TRUST_G = 0.35

# Dead-stream (off-finger) detection for the R09-family timed stream (see
# _async_off_finger_probe). Taking the ring off its finger while the stream is
# live does not reliably drop the BLE link, so the disconnect-only realtime
# watchdog never fires and the session is left a zombie until the ring's own
# duration timer lapses - and putting the ring back on does not revive that
# session. The simple signal we trust for now: once a session has proven it was
# really streaming live data, a long gap with no packets at all means the ring
# has stopped serving it. (A packet-level signal is a known future refinement;
# for now silence-after-life is enough.)
_OFF_FINGER_SILENCE_S = 30.0

# How often the dead-stream probe wakes to re-check the gap. Detection lags the
# 30 s threshold by at most this much; the cost is one trivial callback every
# few seconds, versus rescheduling a timer on every one of the ~22 packets/s.
_OFF_FINGER_CHECK_S = 5.0

# A sample counts as a live reading if its magnitude clears this floor; below
# it a frame is the ring's occasional all-zero status ack, not motion.
_OFF_FINGER_NONZERO_G = 0.05

# How many live readings establish that the stream really started, before the
# silence probe is allowed to call it dead. "Multiple" means at least two.
_OFF_FINGER_MIN_LIVE = 2

# How many distinct kinds of undecodable frame to name per session. The question
# they answer is which command/subtype pair carries the accelerometer stream, so
# a handful is a diagnosis; a stream inventing more than that is a different
# problem, and naming them all would only bury the log.
_MAX_UNKNOWN_KINDS = 6

# Frame kinds the stream is known to send alongside the samples and that carry
# nothing we decode: measured over a 77 s session to arrive exactly once per
# second next to the 0xA1/3 sample, always near-identical in content. They are
# per-tick status echoes, not a codec problem, so they must not be warned about.
# 0xA1/5 is the R09's extra echo: an R09 field capture streamed four subtypes
# per tick (1, 2, 3, 5) where the R02 sent three. 0x69/6 is our own stop
# request for the timed stream (see motion.get_realtime_stream_stop_packet);
# if the ring echoes it while the session is still listening, that is our own
# frame coming back, not a decoder gap.
_BENIGN_STREAM_FRAMES = frozenset(
    {(0xA1, 0x01), (0xA1, 0x02), (0xA1, 0x05), (0x69, 0x06)}
)


class MotionManager:
    """Own the ring's RAW stream and its on-device wave listener."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ColmiRingConfigEntry,
        client: ColmiRingApiClient,
        coordinator: ColmiRingDataUpdateCoordinator,
    ) -> None:
        """Store what we need; nothing is connected or scheduled yet."""
        self._hass = hass
        self._entry = entry
        self._client = client
        self._coordinator = coordinator

        # The ring model drives two things: whether motion streams over the new
        # 0x69 protocol, and which byte of that stream carries the hole axis.
        # Computed once here like the anchors: an option change reloads the
        # entry and rebuilds us, so neither can switch mid-session. The model
        # name comes from ring_identity rather than the entry title alone, so a
        # ring renamed by its owner - or added by MAC, where the title never
        # carried a model - keeps its family.
        model_name = ring_model_name(self._hass, self._entry)
        self._realtime_stream = supports_realtime_motion_stream(model_name)
        self._vertical_slot = realtime_vertical_slot(model_name)
        # Which sensor axis the angle tracker and gestures read gravity from.
        # On the realtime path the decoder always relabels the model's vertical
        # slot onto z, so that is the axis by construction, and the model table
        # (which describes the legacy path) must not override it. On the legacy
        # 0xA1 path each firmware keeps its native mapping (Y on an R08), from
        # the model table or an explicit option override.
        if self._realtime_stream:
            self._hole_axis = "z"
        else:
            self._hole_axis = resolve_hole_axis(
                self._entry.options.get(
                    CONF_MOTION_HOLE_AXIS, DEFAULT_MOTION_HOLE_AXIS
                ),
                model_name,
            )
        (
            still_hold_s,
            flip_hold_s,
            raised_hold_s,
            chop_hold_s,
        ) = self._hold_seconds()
        self._detector = StreamGestureDetector(
            still_hold_s=still_hold_s,
            flip_hold_s=flip_hold_s,
            raised_hold_s=raised_hold_s,
            chop_hold_s=chop_hold_s,
            hole_axis=self._hole_axis,
        )
        flat_deg, vertical_deg = self._vertical_anchors()
        self._angle = VerticalAngleTracker(
            flat_deg=flat_deg, vertical_deg=vertical_deg, hole_axis=self._hole_axis
        )
        self._session: MotionSession | None = None
        self._task: asyncio.Task[None] | None = None
        self._stream_timer: Callable[[], None] | None = None
        self._rate_timer: Callable[[], None] | None = None
        self._want_stream = False
        self._log_samples = False
        self._logged_rate = False
        # Dead-stream (off-finger) bookkeeping, per session (see
        # _async_off_finger_probe). _last_packet_at is stamped by every
        # incoming packet; _live_seen flips once enough non-zero readings
        # arrive, and only then does a long silence mean "off the finger".
        self._live_seen = False
        self._nonzero_count = 0
        self._last_packet_at = 0.0
        self._off_finger_timer: Callable[[], None] | None = None
        # Seconds between accelerometer sensor updates; set per session.
        self._sensor_update_s = DEFAULT_MOTION_SENSOR_UPDATE_S
        # (command, subtype) -> first payload seen for that kind this session.
        self._unknown_kinds: dict[tuple[int, int], str] = {}

        # -- wave detection -------------------------------------------------
        self._wave_session: WaveSession | None = None
        self._wave_task: asyncio.Task[None] | None = None
        self._wave_timer: Callable[[], None] | None = None
        self._want_wave = False
        # When the last wave report was published, for the dedupe below.
        self._last_wave_at = 0.0
        # Wave reports this session that were published, for the closing line.
        self._wave_reports = 0

        self.is_streaming = False
        # True while the wave listener holds the link. Independent of
        # ``is_streaming``: the two are mutually exclusive, never both.
        self.is_listening = False
        # Newest decoded sample, for the accelerometer sensors. None whenever no
        # stream is running, so the sensors go unknown instead of freezing.
        self.last_sample: AccelSample | None = None
        # How far the ring's hole axis is tilted from horizontal, for the
        # vertical angle sensor. None until the stream has seen a first sample
        # whose magnitude was trustworthy enough to read gravity from.
        self.last_angle_deg: float | None = None
        self._last_sample_published = 0.0

        self._event_listeners: list[Callable[[GestureEvent], None]] = []
        self._sample_listeners: list[Callable[[], None]] = []
        self._state_listeners: list[Callable[[bool], None]] = []
        self._wave_state_listeners: list[Callable[[bool], None]] = []

    # -- configuration ------------------------------------------------------

    def _hold_seconds(self) -> tuple[float, float, float, float]:
        """Per-gesture hold thresholds, in seconds: ``(still, flip, raised, chop)``."""
        return (
            self._option_seconds(
                CONF_GESTURE_HOLD_STILL_S, DEFAULT_GESTURE_HOLD_STILL_S
            ),
            self._option_seconds(CONF_GESTURE_HOLD_FLIP_S, DEFAULT_GESTURE_HOLD_FLIP_S),
            self._option_seconds(
                CONF_GESTURE_HOLD_RAISED_S, DEFAULT_GESTURE_HOLD_RAISED_S
            ),
            self._option_seconds(CONF_GESTURE_HOLD_CHOP_S, DEFAULT_GESTURE_HOLD_CHOP_S),
        )

    def _option_seconds(self, key: str, fallback: float) -> float:
        """Read one seconds-valued option, falling back when unusable."""
        raw = self._entry.options.get(key, fallback)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = float(fallback)
        return value if value > 0 else float(fallback)

    def _sensor_update_interval(self) -> float:
        """
        Seconds between accelerometer sensor updates; 0 means every sample.

        The stream rate is a firmware property, so the useful throttle is too:
        stock firmware reports at 1 Hz and cannot be throttled below that, while
        a faster firmware needs a smaller value to be worth seeing.
        """
        raw = self._entry.options.get(
            CONF_MOTION_SENSOR_UPDATE_S, DEFAULT_MOTION_SENSOR_UPDATE_S
        )
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = float(DEFAULT_MOTION_SENSOR_UPDATE_S)
        # Zero (or nonsense below it) means "do not throttle at all".
        return value if value > 0 else 0.0

    def _stream_timeout_minutes(self) -> float:
        raw = self._entry.options.get(
            CONF_MOTION_STREAM_TIMEOUT, DEFAULT_MOTION_STREAM_TIMEOUT
        )
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = float(DEFAULT_MOTION_STREAM_TIMEOUT)
        # Non-positive means "stay on until I say otherwise".
        return value if value > 0 else 0.0

    def _wave_timeout_minutes(self) -> float:
        raw = self._entry.options.get(CONF_WAVE_TIMEOUT, DEFAULT_WAVE_TIMEOUT)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = float(DEFAULT_WAVE_TIMEOUT)
        return value if value > 0 else 0.0

    def _vertical_anchors(self) -> tuple[float, float]:
        """
        Raw elevations the angle sensor should treat as flat and vertical.

        Read once at construction: changing either option reloads the entry (see
        ``async_reload_entry``), which rebuilds the manager, so the tracker never
        has to be re-anchored mid-session.
        """
        return resolve_vertical_anchors(
            self._entry.options.get(CONF_VERTICAL_FLAT_DEG, DEFAULT_VERTICAL_FLAT_DEG),
            self._entry.options.get(
                CONF_VERTICAL_UPRIGHT_DEG, DEFAULT_VERTICAL_UPRIGHT_DEG
            ),
        )

    # -- listeners ----------------------------------------------------------

    def add_event_listener(
        self, listener: Callable[[GestureEvent], None]
    ) -> Callable[[], None]:
        """Receive every detected gesture; returns an unsubscribe callable."""
        self._event_listeners.append(listener)
        return lambda: self._remove_event_listener(listener)

    def _remove_event_listener(self, listener: Callable[[GestureEvent], None]) -> None:
        if listener in self._event_listeners:
            self._event_listeners.remove(listener)

    def add_sample_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """
        Learn that a new accelerometer sample is ready to be read.

        The listener takes no arguments and reads :attr:`last_sample` itself, so
        the same callback also works when the sample goes away with the stream.

        Deliberately throttled to the ``motion_sensor_update_s`` option rather
        than the stream rate: these listeners update sensors, and every sensor
        update is a recorder row. Set that option to 0 to be called for every
        sample; automations that need the full-rate signal should otherwise use
        the gesture events.
        """
        self._sample_listeners.append(listener)
        return lambda: self._remove_sample_listener(listener)

    def _remove_sample_listener(self, listener: Callable[[], None]) -> None:
        if listener in self._sample_listeners:
            self._sample_listeners.remove(listener)

    def add_state_listener(
        self, listener: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Learn when the stream actually turns on or off (for the switch)."""
        self._state_listeners.append(listener)
        return lambda: self._remove_state_listener(listener)

    def _remove_state_listener(self, listener: Callable[[bool], None]) -> None:
        if listener in self._state_listeners:
            self._state_listeners.remove(listener)

    def add_wave_state_listener(
        self, listener: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Learn when wave detection actually turns on or off (for the switch)."""
        self._wave_state_listeners.append(listener)
        return lambda: self._remove_wave_state_listener(listener)

    def _remove_wave_state_listener(self, listener: Callable[[bool], None]) -> None:
        if listener in self._wave_state_listeners:
            self._wave_state_listeners.remove(listener)

    # -- start / stop -------------------------------------------------------

    async def async_start(self) -> None:
        """
        Open the stream. Safe to call when it is already running.

        Raises :class:`HomeAssistantError` while wave detection is on. This is a
        firmware mode conflict, not a link conflict: RAW mode takes over the
        accelerometer, and the ring stops announcing camera gestures while it is
        on - so a stream layered onto a live wave listener would silently break
        the gestures the user enabled.

        Also refuses while touch control is on. That refusal is a link conflict
        with teeth: the stream holds the link exclusively, which would starve
        the touch listener's disarm write and leave the ring powering a
        capacitive surface we no longer have any way to switch off.
        """
        if self._want_stream:
            return
        if self._want_wave:
            raise HomeAssistantError(WAVE_BUSY_MESSAGE)
        touch = self._coordinator.touch
        if touch is not None and touch.is_listening:
            raise HomeAssistantError(TOUCH_BUSY_MESSAGE)

        self._want_stream = True
        self._log_samples = bool(
            self._entry.options.get(CONF_MOTION_LOG_SAMPLES, False)
        )
        # Read once per session like the other options: changing any option
        # reloads the entry, which rebuilds this manager anyway.
        self._sensor_update_s = self._sensor_update_interval()
        # Rebuilt per session: the gravity reference, the pose state and the
        # rate estimate all belong to one continuous connection, not to the
        # whole uptime.
        (
            still_hold_s,
            flip_hold_s,
            raised_hold_s,
            chop_hold_s,
        ) = self._hold_seconds()
        self._detector = StreamGestureDetector(
            still_hold_s=still_hold_s,
            flip_hold_s=flip_hold_s,
            raised_hold_s=raised_hold_s,
            chop_hold_s=chop_hold_s,
            hole_axis=self._hole_axis,
        )
        self._angle.reset()
        self.last_angle_deg = None
        self._logged_rate = False

        self._set_streaming(True)
        # Polling is now blocked, so the last known heart rate would otherwise
        # sit there looking fresh for as long as the stream stays open.
        self._coordinator.async_clear_heart_rate()

        self._task = self._hass.async_create_task(
            self._run(), "colmi_ring_motion_stream"
        )

    async def _run(self) -> None:
        """Run the stream until it ends, then restore normal operation."""
        aborted = False
        try:
            reason = await self._client.async_stream_motion(
                self._on_packet,
                lambda: self._want_stream,
                self._on_session,
            )
        except Exception:  # noqa: BLE001
            # Report a fault on *this* logger. Left alone, the traceback is written
            # by Home Assistant's task handler under a ``homeassistant.*`` logger,
            # so a log filtered to ``custom_components.colmi_ring`` shows the stream
            # closing cleanly with no reason and no explanation of why.
            LOGGER.exception("Colmi ring motion stream task failed")
            reason, aborted = None, True
        finally:
            self.async_notify_stream_finished()
        if aborted:
            # The traceback above is the explanation; do not also claim the stream
            # never opened, which describes the retry-budget case, not this one.
            return
        if reason is None:
            LOGGER.warning(
                "Colmi ring motion stream could not be opened; the switch has"
                " been turned off (see the log above for the reason)"
            )
        elif reason != "user":
            # Worth an INFO line: a session that ends by itself (link dropped,
            # stream went silent) is the case a user needs help with, and
            # without it the switch simply goes off with no explanation in the
            # default log level.
            LOGGER.info("Colmi ring motion stream ended (%s)", reason)
        else:
            LOGGER.debug("Colmi ring motion stream finished (%s)", reason)

    def async_stop(self, reason: str = "user") -> None:
        """Close the stream. Safe to call when it is not running."""
        if not self._want_stream:
            return
        self._want_stream = False
        self._cancel_stream_timers()
        session = self._session
        if session is None:
            # Nothing open yet (still connecting): finish now so the switch
            # reflects reality, and the pending session will close itself when
            # it opens (see _on_session).
            self._set_streaming(False)
            self._request_refresh()
            return
        session.request_stop(reason)

    # -- wave detection -----------------------------------------------------

    async def async_start_waves(self) -> None:
        """
        Hold a shared lease so the ring's own wave detector can reach us.

        Unlike the stream this coexists with polling and the ring's buttons:
        wave reports arrive as notifications, and the occasional command only
        needs the link's transaction lock for a moment.

        Safe to call when it is already listening. Raises
        :class:`HomeAssistantError` while the motion stream is running, for the
        same reasons :meth:`async_start` refuses the other way round.
        """
        if self._want_wave:
            return
        if self._want_stream:
            raise HomeAssistantError(STREAM_BUSY_MESSAGE)

        self._want_wave = True
        self._set_listening(True)
        self._last_wave_at = 0.0
        self._wave_reports = 0

        self._wave_task = self._hass.async_create_task(
            self._run_waves(), "colmi_ring_wave_detection"
        )

    async def _run_waves(self) -> None:
        """Listen for wave reports until the session ends or we end it."""
        aborted = False
        try:
            reason = await self._client.async_listen_waves(
                self._on_wave_packet,
                lambda: self._want_wave,
                self._on_wave_session,
            )
        except Exception:  # noqa: BLE001
            # Same reasoning as _run: the traceback belongs on *this* logger, or
            # a log filtered to custom_components.colmi_ring shows the listener
            # closing cleanly with no explanation of why.
            LOGGER.exception("Colmi ring wave detection task failed")
            reason, aborted = None, True
        finally:
            self.async_notify_wave_finished()
        if aborted:
            # The traceback above is the explanation; do not also claim the
            # listener never opened, which describes the retry-budget case.
            return
        if reason is None:
            LOGGER.warning(
                "Colmi ring wave detection could not be opened; the switch has"
                " been turned off (see the log above for the reason)"
            )
        elif reason == "unarmed":
            LOGGER.warning(
                "Colmi ring wave detection turned itself off: the ring never"
                " accepted the write that enables its wave detector (02 04), so"
                " this firmware probably has no on-device wave to report"
            )
        elif reason not in ("user", "timeout"):
            # Worth an INFO line: a session that ends by itself (link dropped) is
            # the case a user needs help with, and without it the switch just
            # goes off with nothing in the default log level.
            LOGGER.info("Colmi ring wave detection ended (%s)", reason)
        else:
            LOGGER.debug("Colmi ring wave detection finished (%s)", reason)

    def async_stop_waves(self, reason: str = "user") -> None:
        """Close the wave listener. Safe to call when it is not listening."""
        if not self._want_wave:
            return
        self._want_wave = False
        self._cancel_wave_auto_off()
        session = self._wave_session
        if session is None:
            # Still connecting: finish now so the switch reflects reality, and
            # _on_wave_session will close the session that opens afterwards.
            self._set_listening(False)
            self._request_refresh()
            return
        session.request_stop(reason)

    async def async_shutdown(self) -> None:
        """Stop both sessions on unload/reload and wait briefly for them."""
        self._want_stream = False
        self._want_wave = False
        self._cancel_stream_timers()
        self._cancel_wave_auto_off()
        if self._session is not None:
            self._session.request_stop("shutdown")
        if self._wave_session is not None:
            self._wave_session.request_stop("shutdown")
        tasks = {
            task
            for task in (self._task, self._wave_task)
            if task is not None and not task.done()
        }
        self._task = None
        self._wave_task = None
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=10.0)
        if pending:
            LOGGER.debug(
                "Colmi ring session(s) did not close in time; cancelling %d",
                len(pending),
            )
            for task in pending:
                task.cancel()

    # -- session callbacks --------------------------------------------------

    def _on_session(self, session: MotionSession) -> None:
        """A connection is open with the stream on: arm the session."""
        if not self._want_stream:
            # Turned off while we were connecting.
            session.request_stop("user")
            return
        self._session = session
        LOGGER.info("Colmi ring motion stream open; waiting for accelerometer data")
        self._detector.reset()
        self._angle.reset()
        self._unknown_kinds.clear()
        # Fresh session: the dead-stream probe starts disarmed and only trusts
        # silence once this connection has proven it is streaming (see
        # _async_off_finger_probe). _last_packet_at anchors to now so the probe
        # measures the gap from the first packet, not from epoch.
        self._live_seen = False
        self._nonzero_count = 0
        self._last_packet_at = time.monotonic()
        self._schedule_stream_auto_off()
        self._rate_timer = async_call_later(
            self._hass, _RATE_PROBE_S, self._async_check_rate
        )
        self._schedule_off_finger_probe()

    def _on_wave_session(self, session: WaveSession) -> None:
        """The link is held with the ring's wave detector armed: arm the session."""
        if not self._want_wave:
            # Turned off while we were connecting.
            session.request_stop("user")
            return
        self._wave_session = session
        LOGGER.info(
            "Colmi ring wave detection open; polling continues on the shared link"
        )
        self._schedule_wave_auto_off()

    @callback
    def _async_check_rate(self, _now: Any) -> None:
        """
        Report once per session what the stream actually looks like.

        The ``@callback`` marker is load-bearing, not decoration:
        ``async_call_later`` wraps the listener in a ``HassJob`` whose type is
        inferred from the ``_hass_callback`` attribute this decorator sets.
        Undecorated, Home Assistant infers an Executor job and runs the
        callback on a worker thread.

        This is the only place the measured sample rate reaches the log, and the
        natural place to sanity-check the decode: an accelerometer at rest reads
        about 1 g, so a median magnitude well off that means the packet decode is
        wrong rather than the gesture logic being badly tuned. Both figures are
        worth one INFO line per session, and the magnitude deserves a warning
        because a wrong scale silently disables every gesture.
        """
        self._rate_timer = None
        if self._logged_rate:
            return
        self._logged_rate = True

        rate = self._detector.sample_rate_hz
        rest = self._detector.rest_magnitude_g()
        magnitude = "" if rest is None else f", median magnitude {rest:.2f} g"
        if rate is None:
            LOGGER.info(
                "Colmi ring motion stream has reported no accelerometer sample"
                " in %d seconds%s%s",
                int(_RATE_PROBE_S),
                magnitude,
                self._unknown_summary(),
            )
        else:
            LOGGER.info(
                "Colmi ring motion stream: %.1f Hz over %d samples%s",
                rate,
                self._detector.samples_seen,
                magnitude,
            )
        if rest is not None and abs(rest - 1.0) > _REST_TRUST_G:
            LOGGER.warning(
                "Colmi ring accelerometer readings average %.2f g instead of the"
                " ~1 g expected of a ring at rest; the scale or bit-packing"
                " assumed in colmi_codec/motion.py is probably wrong, so the"
                " gesture thresholds will not behave as tuned",
                rest,
            )

    def _on_packet(self, packet: bytearray) -> None:
        """
        Feed one notification from the stream into the detector.

        A wave is not reported from here. Waves come from the ring's own
        detector, via the Wave Detection switch, which is a separate session
        because that mode does not coexist with RAW streaming. A gesture frame
        that does turn up mid-stream is still worth one DEBUG line, because how
        the two modes interact is exactly what a report here would tell us - but
        it is not published, so one wave cannot fire twice.
        """
        # Any notification is the ring still serving us, so stamp it before the
        # body can early-return on a gesture or undecodable frame: the
        # dead-stream probe must measure the real gap between packets (see
        # _async_off_finger_probe).
        self._last_packet_at = time.monotonic()
        if parse_gesture_packet(packet) is not None:
            LOGGER.debug(
                "Colmi ring reported an on-device gesture while the RAW stream"
                " was running; ignored: %s",
                packet.hex(),
            )
            return

        # Either stream shape may be feeding this callback: the timed
        # stream's packets carry the 0x69 command byte and the RAW ones the
        # position subtype, so the parsers are mutually exclusive and one
        # pass over both costs nothing.
        sample = parse_realtime_accel_packet(packet, vertical_slot=self._vertical_slot)
        if sample is None:
            sample = parse_accel_packet(packet)
        if sample is None:
            self._log_unknown_packet(packet)
            return
        if self._log_samples and LOGGER.isEnabledFor(logging.DEBUG):
            LOGGER.debug("colmi motion %.3f %.3f %.3f g", sample.x, sample.y, sample.z)
        # The vertical angle tracker sees every sample, like the detector: its
        # low-pass needs the uninterrupted stream, while the published angle is
        # rate-limited with the sample itself. The detector gets the current
        # angle too, so the raised-hand gesture fires on exactly what the
        # Vertical Angle sensor reports rather than on a second, private
        # estimate of the same quantity.
        self._angle.feed(sample)
        self.last_angle_deg = self._angle.angle_deg
        self._publish_sample(sample)
        for event in self._detector.feed(sample, angle_deg=self.last_angle_deg):
            self._publish(event)
        self._note_live(sample)

    def _note_live(self, sample: AccelSample) -> None:
        """
        Record that a real (non-zero) reading arrived from the stream.

        The dead-stream probe trusts silence only after a session has proven it
        was actually streaming, so this counts genuine readings (magnitude above
        ``_OFF_FINGER_NONZERO_G``) and flips ``_live_seen`` once enough have
        arrived. Cheap enough to run on every decoded sample, and a no-op once
        liveness is established.
        """
        if self._live_seen or sample.magnitude_g <= _OFF_FINGER_NONZERO_G:
            return
        self._nonzero_count += 1
        if self._nonzero_count >= _OFF_FINGER_MIN_LIVE:
            self._live_seen = True

    def _schedule_off_finger_probe(self) -> None:
        """(Re)arm the dead-stream silence probe for its next check."""
        self._cancel_off_finger_probe()
        self._off_finger_timer = async_call_later(
            self._hass, _OFF_FINGER_CHECK_S, self._async_off_finger_probe
        )

    @callback
    def _async_off_finger_probe(self, _now: Any) -> None:
        """
        End the stream if it went silent after having proved it was live.

        The rule, from observed firmware behavior, is two conditions together:
        the session once delivered several non-zero readings (so this is not a
        ring that never streamed at all, which the rate probe and API watchdog
        already cover), *and* no packet has arrived for ``_OFF_FINGER_SILENCE_S``.
        That gap is what taking the ring off the finger looks like when the
        firmware powers its sensor read down without dropping the link; the
        realtime watchdog cannot see it because the link is still up, so this
        manager-level probe closes the session (stop frame out, link released)
        and the toggle goes off, so a fresh session can start once the ring is
        back on the finger.

        The probe re-arms on every wake and ``_last_packet_at`` advances on
        every packet, so brief at-rest pauses (a still hand near-stops the
        stream, field log 2026-11-29) are absorbed. A pause longer than the
        threshold trips it, which is the accepted simplification until a
        smarter packet-level signal distinguishes rest from removal; the
        30 s window is generous against the pauses seen so far.

        Undecorated this would run as an Executor job and ``async_stop`` would
        fire a coordinator refresh off the event loop; the ``@callback`` marker
        keeps it on the loop like the rate probe.
        """
        self._off_finger_timer = None
        if not self._want_stream:
            return
        if self._live_seen and (
            time.monotonic() - self._last_packet_at > _OFF_FINGER_SILENCE_S
        ):
            LOGGER.warning(
                "Colmi ring motion stream turned off: no accelerometer packet"
                " for %d seconds after streaming, which is how this ring reads"
                " when it has come off the finger; put it back on and turn the"
                " stream on again to resume",
                int(_OFF_FINGER_SILENCE_S),
            )
            self.async_stop(reason="off-finger")
            return
        self._schedule_off_finger_probe()

    def _cancel_off_finger_probe(self) -> None:
        if self._off_finger_timer is not None:
            self._off_finger_timer()
            self._off_finger_timer = None

    def _log_unknown_packet(self, packet: bytearray) -> None:
        """
        Name each kind of genuinely surprising undecodable frame once.

        A ring that answers the RAW command but never yields a decodable sample
        is the failure that looks like a silent ring: the session stays open, the
        sensors stay ``unknown``, and no gesture ever fires. The deciding detail
        is the command/subtype pair, because that is what ``colmi_codec/motion.py``
        matches on, so each new pair earns one WARNING with its payload. Known
        benign per-tick frames are dropped silently, and repeats stay quiet, so a
        healthy session produces no log noise from this path at all.
        """
        kind = (packet[0], packet[1] if len(packet) > 1 else 0)
        if kind in _BENIGN_STREAM_FRAMES or kind in self._unknown_kinds:
            return
        if len(self._unknown_kinds) >= _MAX_UNKNOWN_KINDS:
            return
        payload = packet.hex()
        self._unknown_kinds[kind] = payload
        LOGGER.warning(
            "Colmi ring motion stream sent a frame we cannot decode: command"
            " 0x%02X, subtype 0x%02X (%s). If this is meant to be the"
            " accelerometer stream, the layout assumed in colmi_codec/motion.py"
            " is wrong and no gesture can ever be detected",
            kind[0],
            kind[1],
            payload,
        )

    def _unknown_summary(self) -> str:
        """The undecodable kinds seen this session, for the rate-check line."""
        if not self._unknown_kinds:
            return ""
        kinds = ", ".join(f"0x{cmd:02X}/{sub}" for cmd, sub in self._unknown_kinds)
        return f" (received {kinds} instead)"

    def _publish_sample(self, sample: AccelSample) -> None:
        """
        Hand the newest sample to the sensors, no faster than the option says.

        The detector still sees every sample; only the published state is
        rate-limited, because a state change per sample writes a recorder row per
        sample. The first sample of a session is always published, so the sensors
        leave ``unknown`` promptly instead of after a whole interval of stream.
        """
        self.last_sample = sample
        if not self._sample_listeners:
            return
        now = time.monotonic()
        if (
            self._last_sample_published
            and now - self._last_sample_published < self._sensor_update_s
        ):
            return
        self._last_sample_published = now
        self._notify_sample_listeners()

    def _notify_sample_listeners(self) -> None:
        """Tell the accelerometer sensors to re-read :attr:`last_sample`."""
        for listener in list(self._sample_listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring sample listener raised")

    def _on_wave_packet(self, packet: bytearray) -> None:
        """
        Publish one wave from the ring's own detector, deduplicated.

        Anything on the link that is not a gesture report is dropped silently:
        the session's own tally in ``api.py`` already counts and describes every
        notification when the session closes, which is a better record of what
        this firmware sends than a warning per frame here.
        """
        if parse_gesture_packet(packet) is None:
            return
        now = time.monotonic()
        if now - self._last_wave_at < WAVE_REPORT_COOLDOWN_S:
            LOGGER.debug(
                "Colmi ring reported a wave again within %.1f s; treating it as"
                " the same wave (%s)",
                WAVE_REPORT_COOLDOWN_S,
                packet.hex(),
            )
            return
        self._last_wave_at = now
        self._wave_reports += 1
        self._announce(
            GestureEvent(
                gesture=GESTURE_WAVE,
                source=SOURCE_RING,
                # The ring reports a gesture, not a measurement: there is no
                # hold duration or pose angle behind it to report.
            )
        )

    def _publish(self, event: GestureEvent) -> None:
        """
        Announce a stream gesture, and restart the stream's auto-off timer.

        The restart is what makes that option mean "turn off after N minutes of
        *no gestures*" rather than "N minutes of use". A wave deliberately does
        not come through here - see :meth:`_announce`.
        """
        self._announce(event)
        if self._want_stream:
            self._schedule_stream_auto_off()

    def _announce(self, event: GestureEvent) -> None:
        """Put one gesture on the bus and hand it to the event entities."""
        LOGGER.debug(
            "Colmi ring gesture: %s (%s, held %.1f s, angle %.0f deg)",
            event.gesture,
            event.source,
            event.hold_s,
            event.angle_deg,
        )
        # Fired here rather than from an entity so it works even if the event
        # entities are disabled, and so one automation trigger sees every gesture.
        self._hass.bus.async_fire(
            GESTURE_EVENT_TYPE,
            {**event.as_event_data(), "entry_id": self._entry.entry_id},
        )
        for listener in list(self._event_listeners):
            try:
                listener(event)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring gesture listener raised")

    # -- auto-off -----------------------------------------------------------

    def _schedule_stream_auto_off(self) -> None:
        """(Re)arm the stream's auto-off timer; restarted by every gesture."""
        self._cancel_stream_auto_off()
        minutes = self._stream_timeout_minutes()
        if minutes <= 0:
            return
        self._stream_timer = async_call_later(
            self._hass, minutes * 60.0, self._async_stream_auto_off
        )

    @callback
    def _async_stream_auto_off(self, _now: Any) -> None:
        # Undecorated this would be an Executor job like the rate probe above:
        # async_stop ends with a coordinator refresh on the event loop, and
        # firing one from a worker thread is a thread-safety violation.
        self._stream_timer = None
        if not self._want_stream:
            return
        LOGGER.info(
            "Colmi ring motion stream turned off after %s minutes of use",
            self._stream_timeout_minutes(),
        )
        self.async_stop(reason="timeout")

    def _cancel_stream_auto_off(self) -> None:
        if self._stream_timer is not None:
            self._stream_timer()
            self._stream_timer = None

    def _schedule_wave_auto_off(self) -> None:
        """
        Arm the wave listener's auto-off timer, once, when it opens.

        Never rearmed by a wave. That is the deliberate difference from the
        stream above: a listener restarted by every wave would let someone who
        waves every few minutes hold the ring's link indefinitely, and polling
        would never come back - which is the exact cost this switch warns about.
        """
        self._cancel_wave_auto_off()
        minutes = self._wave_timeout_minutes()
        if minutes <= 0:
            return
        self._wave_timer = async_call_later(
            self._hass, minutes * 60.0, self._async_wave_auto_off
        )

    @callback
    def _async_wave_auto_off(self, _now: Any) -> None:
        # Executor-job risk as in _async_stream_auto_off above.
        self._wave_timer = None
        if not self._want_wave:
            return
        LOGGER.info(
            "Colmi ring wave detection turned off after %s minutes; the ring's"
            " single link is free again for polling",
            self._wave_timeout_minutes(),
        )
        self.async_stop_waves(reason="timeout")

    def _cancel_wave_auto_off(self) -> None:
        if self._wave_timer is not None:
            self._wave_timer()
            self._wave_timer = None

    def _cancel_rate_probe(self) -> None:
        if self._rate_timer is not None:
            self._rate_timer()
            self._rate_timer = None

    def _cancel_stream_timers(self) -> None:
        self._cancel_stream_auto_off()
        self._cancel_rate_probe()
        self._cancel_off_finger_probe()

    # -- state --------------------------------------------------------------

    @property
    def holds_link(self) -> bool:
        """
        True while the RAW stream exclusively owns the ring's GATT link.

        This is what the coordinator and the ring's buttons are gated on. Wave
        detection no longer appears here: it shares the link, and its reports
        are notifications that never block a poll.
        """
        return self.is_streaming

    def _set_streaming(self, streaming: bool) -> None:
        if self.is_streaming == streaming:
            return
        self.is_streaming = streaming
        if streaming:
            # Publish the first sample of the session without waiting out the
            # throttle window.
            self._last_sample_published = 0.0
        else:
            # No stream, no data: the sensors go unknown rather than showing the
            # last reading of a session that has ended.
            self.last_sample = None
            self.last_angle_deg = None
            self._notify_sample_listeners()
        for listener in list(self._state_listeners):
            try:
                listener(streaming)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring stream state listener raised")

    def async_notify_stream_finished(self) -> None:
        """Called once the stream task has returned: restore normal behaviour."""
        self._session = None
        self._cancel_stream_timers()
        if self._want_stream:
            # The client gave up on its own (it could not open a stream at all).
            self._want_stream = False
        self._set_streaming(False)
        self._request_refresh()

    def async_notify_wave_finished(self) -> None:
        """Called once the wave task has returned: restore normal behaviour."""
        self._wave_session = None
        self._cancel_wave_auto_off()
        if self._want_wave:
            # The client gave up on its own, so the switch must not stay on.
            self._want_wave = False
        self._set_listening(False)
        self._request_refresh()

    def _set_listening(self, listening: bool) -> None:
        if self.is_listening == listening:
            return
        self.is_listening = listening
        for listener in list(self._wave_state_listeners):
            try:
                listener(listening)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring wave state listener raised")

    def _request_refresh(self) -> None:
        """
        Kick the coordinator now that the ring is free again — but only if a
        poll was actually blocked by the stream.

        A stream shorter than the poll interval never blocked a scheduled
        poll (the coordinator's ``holds_link`` gate never fired), so the
        frozen values are still fresh and a catch-up poll would be pure
        overhead. The coordinator sets ``_poll_blocked_by_stream`` when a
        refresh is skipped because the stream holds the link; this consumes
        that flag and refreshes only when it is set.

        Both call sites are synchronous, so the refresh coroutine has to be
        handed to the event loop instead of merely created (which would warn
        "coroutine ... was never awaited").
        """
        if not self._coordinator._poll_blocked_by_stream:
            LOGGER.debug(
                "Colmi ring stream ended without blocking a poll; "
                "skipping the post-stream catch-up refresh"
            )
            return
        self._coordinator._poll_blocked_by_stream = False
        self._hass.async_create_task(
            self._coordinator.async_request_refresh(),
            "colmi_ring_post_stream_refresh",
        )
