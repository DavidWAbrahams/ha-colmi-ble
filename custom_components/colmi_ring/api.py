"""
Colmi Ring API client.

This integration uses only the *pure* packet codecs (vendored into the local
``colmi_codec`` subpackage, originally from the ``colmi_r02_client`` project)
and owns its own Bluetooth transport. The transport is wired through Home
Assistant's Bluetooth stack (``homeassistant.components.bluetooth`` +
``bleak_retry_connector``) so
connections use the device HA actually discovered and are routed to whichever
adapter (local radio or ESPHome Bluetooth proxy) saw it, with retry handling.

Using HA's stack rather than the library's own ``Client`` (which hard-codes a
host-local ``bleak.BleakClient(address)``) is correct either way: on a host with
a local radio ``async_ble_device_from_address`` returns the locally-discovered
device and ``establish_connection`` performs the same host-local connect the
library does -- but it additionally works when the ring is reached via a proxy.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

from .colmi_codec import (
    battery,
    big_data,
    blink_twice,
    date_utils,
    hr,
    hr_settings,
    hrv_history,
    motion,
    notifications,
    packet,
    r08,
    real_time,
    reboot,
    sleep,
    spo2,
    steps,
    stress,
    temperature,
)
from .colmi_codec import (
    set_time as set_time_mod,
)
from .colmi_codec.big_data import BigDataReassembler
from .colmi_codec.hr import HeartRateLogParser
from .colmi_codec.hrv_history import HrvLogParser
from .colmi_codec.steps import SportDetailParser
from .colmi_codec.stress import StressLogParser
from .const import (
    LOGGER,
    MEASURE_HEART_RATE,
    MEASURE_HRV,
    MEASURE_SPO2,
    MOTION_STREAM_SILENCE_TIMEOUT_S,
    measurement_busy_message,
    needs_reboot_on_motion_stop,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence
    from contextlib import AbstractAsyncContextManager

    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.backends.descriptor import BleakGATTDescriptor
    from bleak.backends.device import BLEDevice
    from homeassistant.core import HomeAssistant


UART_SERVICE_UUID = "6E40FFF0-B5A3-F393-E0A9-E50E24DCCA9E"
UART_RX_CHAR_UUID = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
UART_TX_CHAR_UUID = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"

# Second vendor service family seen on newer Colmi firmware (R09 and some
# R08 builds). It carries the same 16-byte command protocol, but the write
# and notify characteristics live under their own service; some units publish
# *only* this service, others answer on its notify characteristic even while
# also publishing the UART service above, so both must be monitored.
VENDOR_SERVICE_V2_UUID = "DE5BF728-D711-4E47-AF26-65E3012A5DC7"
VENDOR_COMMAND_CHAR_V2_UUID = "DE5BF72A-D711-4E47-AF26-65E3012A5DC7"
VENDOR_NOTIFY_CHAR_V2_UUID = "DE5BF729-D711-4E47-AF26-65E3012A5DC7"

# Command byte for the host introduction: the firmware of rings that carry
# the second vendor service ignores every other command until the host has
# introduced itself with a version + short name greeting.
CMD_HOST_INTRO = 0x04

# Version this integration declares in that introduction frame, plus its own
# short host name in the name slot the frame reserves for it. The firmware
# only checks that an introduction arrived, so these identify us rather than
# claim any particular vendor app.
_HOST_INTRO_VERSION = (0x01, 0x00)
_HOST_INTRO_NAME = b"HA"

# How long to wait for the ring's host-introduction echo before assuming
# it is ready to accept commands. Rings that do not echo (older firmware,
# or the echo arrived during connect) proceed immediately on timeout.
INIT_SETTLE_S = 0.5

# How long the ring's own session timer is armed for on the R09-family timed
# raw stream (0x69 type 13). A failsafe, not the session's intended life: the
# integration always sends the stop frame first, and this only bounds how long
# the ring keeps streaming (LED on, battery draining) when that frame never
# reaches it - a lost stop used to latch until a physical reset. Long enough
# that ordinary stream sessions never hit the ring's self-stop; short enough
# that a missed stop is survivable.
_REALTIME_STREAM_DURATION_S = 3600

# The Bluetooth HID Service, SIG 16-bit UUIDs in the same 128-bit form bleak
# reports. The R08's touch input is a HID *Consumer Control* report, so reaching
# it means talking to the HID service as well as the Colmi UART service above.
#
# These are not decoration: ``2a4c`` (HID Control Point) and ``2a4e`` (Boot
# Protocol Report Reference) are what put the ring into Report protocol, and the
# ring refuses the touch report's CCCD write until that has happened.
HID_CONTROL_POINT_CHAR_UUID = "00002A4C-0000-1000-8000-00805F9B34FB"
HID_BOOT_PROTOCOL_CHAR_UUID = "00002A4E-0000-1000-8000-00805F9B34FB"
HID_REPORT_CHAR_UUID = "00002A4D-0000-1000-8000-00805F9B34FB"
# Report Reference descriptor: two bytes, ``<report ID> <report type>``. Four of
# this ring's characteristics share the ``2a4d`` UUID, so this descriptor - not
# the UUID - is what names the touch report.
HID_REPORT_REFERENCE_DESC_UUID = "00002908-0000-1000-8000-00805F9B34FB"


def _is_sig_uuid(uuid: str, short: str) -> bool:
    """
    True when ``uuid`` is the SIG 16-bit UUID ``short``, in any spelling.

    Stacks differ in whether they hand back ``2a4d`` or the expanded 128-bit
    form (and in case), so matching one literal string is how a characteristic
    silently stops being found.
    """
    value = uuid.upper().replace("-", "")
    if value == short.upper():
        return True
    return len(value) == 32 and value.startswith(f"0000{short.upper()}")


def _write_needs_response(char: BleakGATTCharacteristic) -> bool:
    """
    Whether a write to ``char`` must ask for an acknowledgement.

    Bleak does not reliably infer this for these characteristics, and guessing
    wrong fails the write outright: the ring's UART RX is write-without-response
    as is the HID Control Point, while the Boot Protocol Report Reference is
    read/write and insists on a response. So the answer comes from what the
    device advertises.
    """
    props = set(char.properties)
    if "write-without-response" in props:
        return False
    return "write" in props


# How long to wait for a (possibly multi-packet) reply to a single command.
# The upstream library uses a fixed 2s which is too tight over a Bluetooth
# proxy, so we raise it. Measured on the R08+ rings over ESPHome proxies:
# every poll command answers, but ~9-10s per command is common - right at the
# old 10s edge - so borderline replies were regularly discarded as "did not
# answer". 15s keeps a comfortably slow bound while ending the old near-
# deterministic timeout storm; the per-command DEBUG line below confirms the
# real reply latencies in the field.
REPLY_TIMEOUT = 15.0
# How long to wait for the FIRST big-data (``bc``) reply frame, then the brief
# extra window to drain the rest of a multi-frame burst. Big-data answers come
# back-to-back, so a short post-first drain is enough for a day's blocks, and
# a ring that answers nothing (unsupported metric, or monitoring off) is
# bounded by the first-frame timeout rather than the longer command timeout.
BIGDATA_FIRST_FRAME_S = 6.0
BIGDATA_DRAIN_S = 1.0

# How long a real-time measurement waits for its FIRST usable sample. Silence
# alone is bounded by REALTIME_EMPTY_WAITS_MAX timeouts, but a zero-valued
# reply (the ring's "not measured yet") resets that counter, and a firmware
# without the reading keeps answering zero forever - measured on an R02 asked
# for real-time HRV. Zeros are also normal for a few seconds when a supported
# measurement warms up, so the wait for the first sample is bounded by time
# rather than rounds; once samples flow, only the timeout cap remains. Without
# some bound the loop never reaches STOP and leaves the sensor light blinking
# and the shared link held indefinitely.
REALTIME_FIRST_SAMPLE_S = 60.0
# ...except HRV: measured on an R08 (and documented by R08-Access-Bridge for
# the same QRing firmware), HRV answers with zero progress frames for the
# whole measurement - the reference implementation lets it run 80 s - so the
# generic first-sample deadline cuts it off before the ring ever produces a
# value, in the stream or in the 0x6A stop reply that carries it.
REALTIME_FIRST_SAMPLE_S_BY_KIND: dict[real_time.RealTimeReading, float] = {
    real_time.RealTimeReading.HRV: 90.0,
}
# How many usable samples one measurement gathers before sending STOP. HRV
# is one: measured on an R08, the ring reports a single non-zero HRV frame
# (~60 s in) and then falls silent, and the vendor apps treat HRV as one
# reported value - waiting through five more reply timeouts for samples that
# can never arrive just added ~50 s to every HRV button press.
REALTIME_SAMPLES_NEEDED_DEFAULT = 6
REALTIME_SAMPLES_NEEDED_BY_KIND: dict[real_time.RealTimeReading, int] = {
    real_time.RealTimeReading.HRV: 1,
}
# How long to wait for the reply to the STOP frame. On the R08 this is not a
# mere acknowledgement: the final measurement arrives only inside it
# ([0x6A, kind, value, error]). Generous for proxy latency; reference
# implementations allow 3 s plus retries.
REALTIME_STOP_REPLY_TIMEOUT_S = 5.0
# When the stream already produced samples, the STOP reply is only awaited
# this briefly - long enough for the ring's ack to arrive and be consumed by
# this transaction, so it does not surface as an "unexpected packet" once the
# transaction has torn its handlers down.
REALTIME_STOP_ACK_DRAIN_S = 0.5
# Consecutive reply timeouts tolerated while streaming (upstream tolerates
# many; we cap them so a button press finishes in bounded time even when the
# ring never streams at all - per-sample timeout stays generous for proxy
# latency).
REALTIME_EMPTY_WAITS_MAX = 5
# The capability bitmap (the set-time reply) is a nicety: rings that answer
# command 1 do so at once, so a ring that does not answer is not worth
# delaying a poll for longer than this.
CAPABILITY_REPLY_TIMEOUT_S = 2.0
# How long a touch session waits for the ring to echo the ``3B 02`` enable frame
# it was just sent. That echo is the only acknowledgement the command offers:
# the reports it unlocks are notifications on a different characteristic and may
# not arrive for hours, so without the echo there is nothing to distinguish
# "this firmware accepted the enable and no gesture has been made" from "this
# firmware ignored the enable and nothing will ever arrive".
TOUCH_ECHO_TIMEOUT_S = 5.0
# How long the HID touch handshake waits after the boot-protocol write before
# reading the characteristic back, and how often it retries the write when the
# read says the ring is still in Boot protocol. All three handshake writes are
# write-without-response: a ring whose HID subsystem is not ready yet accepts
# them into the controller's buffer and drops them silently, leaving the CCCD
# write that follows to arm a declaration that never delivers reports. The
# read-back is the cheap proof that the mode actually landed.
HID_SETTLE_S = 0.3
HID_BOOT_RETRY_MAX = 2
# How long to let a freshly opened link settle before the touch ritual's
# first descriptor read. A link that has just been paged (or that the peer
# drops within its first second, as R08s have been observed doing) can drop
# between connect and the first HID read; the retry loop would catch it
# anyway, but a brief settle lets the ring finish coming up so the scan
# starts on a link that is more likely to survive it.
TOUCH_CONNECT_SETTLE_S = 0.5
# Command bytes whose inbound frames are explained traffic rather than an
# unknown protocol, so ``_handle_tx`` names them at debug level rather than
# WARNING. Two kinds qualify:
# - Echo-ACKs of a frame *we* sent, which can legally arrive with no one
#   waiting: the touch-off teardown write is deliberately not awaited (see
#   ``set_touch_control``), and a config echo can turn up after its
#   :data:`TOUCH_ECHO_TIMEOUT_S` wait lapsed on a slow ring. Verified in the
#   Phase 0 probe and upstream: QRing's R08 driver sends the same ``3B 02``
#   frames and treats the echo as the only ACK. Likewise the ring answers
#   the connect-time :data:`CMD_HOST_INTRO` greeting (which its firmware
#   demands before it honours any command) with the same opcode and a
#   zeroed payload.
# - The ring's own connect-handshake chatter: an unsolicited ``02 02 ...``
#   frame seen alongside the introduction reply on freshly opened links.
#   No known driver decodes it - the opcode is absent from the vendor
#   command table - and it carries no data anything consumes, so warning
#   once per link would only train everyone to ignore warnings.
# - The real-time ``0x69``/``0x6A`` stragglers of a finished on-demand
#   measurement. Both opcodes are installed in the handler table for the whole
#   life of every transaction (see :meth:`_RingConnection.begin_transaction`),
#   so a frame reaching the unexpected branch at all can only arrive *after*
#   :meth:`end_transaction` tore the table down - the ring dribbling out its
#   last progress/stop frames during the idle window before the link drops.
#   Nothing waits for them and nothing is lost; naming each once per link is
#   pure noise.
# - The ``0x10`` echo-ACK of our own blink command. The ring answers
#   :data:`blink_twice.CMD_BLINK_TWICE` with the same opcode and a zeroed
#   payload, but ``0x10`` is never in the handler table, so every blink would
#   otherwise log a fresh WARNING; the reply is the command's only ACK.
# NOTE: ``0xBA`` (``ba ee ...``, empty body) is deliberately *not* listed here
# yet. It is not a reply to any poll command (reproduced by replaying the whole
# ``async_get_data`` sequence on R08 firmware RT08_V3.1, 2026-11), which means
# it is unsolicited -- and an unsolicited empty-body frame is exactly what a
# "new data ready" doorbell looks like (cf. the ``0x73`` notification subs). We
# keep its WARNING (which logs the full payload) until we can correlate a
# natural sighting with a sensor change and decide whether to route it rather
# than silence it.
BENIGN_COMMANDS: frozenset[int] = frozenset(
    {
        r08.CMD_TOUCH_CONTROL,
        CMD_HOST_INTRO,
        0x02,
        blink_twice.CMD_BLINK_TWICE,
        real_time.CMD_START_REAL_TIME,
        real_time.CMD_STOP_REAL_TIME,
    }
)

# How long each kind of caller will wait for the ring's shared link.
#
# Under the shared link (see ``SharedLink``) a caller never waits behind a
# whole session, only behind a single command exchange - except against an
# exclusive lease (the RAW motion stream), which refuses transactions outright
# rather than making them queue for its lifetime. So a poll fails fast here and
# the coordinator keeps its last known data.
POLL_LOCK_WAIT_S = 5.0
# An exclusive lease must let the transaction already in flight finish before it
# can take the link to itself. Transactions finish in seconds (their commands
# have their own timeouts), so this generous budget is really for the case
# where the previous lease's teardown is still unwinding.
#
# The wave listener's ``wait_s`` means the same thing nominally, but a shared
# lease never waits for the transaction lock; it only names how long its
# arm/disarm writes (``SharedLink.gate``) will queue behind other traffic.
STREAM_LOCK_WAIT_S = 90.0
# Button presses and settings writes come from a person in the UI, so a poll
# already on the air is worth a short wait rather than an instant refusal.
USER_LOCK_WAIT_S = 15.0
# The shared link is opened on demand and closed after its last user leaves,
# with two tiers so a human's burst of actions stays fast. Lazy persistence:
# overlapping callers reuse one connection instead of racing to connect one
# each, while a ring nobody is talking to costs no more battery than under the
# old connect-per-session client.
#
# Automated traffic (polls) gets the short tier: it runs on a schedule, so a
# gap of this size between its command exchanges is normal and the link can
# rest. Human-initiated traffic (button presses, settings writes, on-demand
# readings) gets the long tier: a person toggling a few things in a row should
# not pay the ~10s reconnect between each, because the ring answers each
# command ~9-10s late regardless (see REPLY_TIMEOUT). The longer window keeps
# the link warm across a burst of human actions; it still expires, so an idle
# ring is not held connected indefinitely.
LINK_IDLE_DISCONNECT_S = 20.0
USER_LINK_IDLE_DISCONNECT_S = 60.0
# Purposes that count as human-initiated for the idle tier. Kept in sync with
# the is_user check in SharedLink.acquire().
USER_PURPOSES = frozenset(
    {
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
)
# How stale the cached monitoring preferences and HR-logging settings may get
# before a poll re-reads them from the ring (0x16/0x38/0x3A/0x2C). These only
# change when someone changes them - and every change goes through this client,
# which records the ring's echo - so a poll that re-reads all four pays ~10 s
# each for state that cannot have moved. One reconcile per this window keeps a
# third-party app (or a firmware default change) visible within a poll cycle
# or two while skipping the reads in between. Same window as the coordinator's
# advertisement pool (PROXIMITY_MAX_AGE_S), so both "how long may cached ring
# state stand" answers agree.
SETTINGS_RECONCILE_S = 300.0

# The ring records one stress score per 30-minute slot of its (UTC-synced)
# day, so the stress log only needs re-reading when that slot number changes.
STRESS_SLOT_S = 30 * 60
# The HRV history log (command 0x39) fills one 30-minute slot the same way,
# so its re-read cadence follows the same slot boundary.
HRV_SLOT_S = 30 * 60
# The skin-temperature history (big-data 0x25) is a 30-minute slot grid too,
# so it follows the same re-read cadence.
TEMPERATURE_SLOT_S = 30 * 60
# The SpO2 history (big-data 0x2A) fills one hourly min/max pair per hour, so
# its re-read cadence follows the hour boundary (the ring samples about once
# per hour, so re-reading within an hour cannot surface a new pair).
SPO2_SLOT_S = 60 * 60
# The sleep log (big-data 0x27) is recorded one stage at a time on the ring's
# own five-minute grid while a night is in progress, so it is re-read on a
# five-minute cadence: fresh enough that the reported stage tracks the sleeper
# through the night, gentle enough not to re-probe the bulk channel on every
# poll when the polling interval is shorter.
SLEEP_SLOT_S = 5 * 60
# For how long after a recorded sleep session ends we still call the sleeper
# "awake" rather than dropping straight to unknown. The ring stops logging a
# session at wake-up but (verified on a real night) never records an AWAKE
# stage, so the log simply ends on the last light/deep/rem block. A short grace
# window reports that wake transition as ``awake`` - covering a couple of the
# five-minute re-reads so the change is stable, not flappy - and then releases
# to unknown so the sensor never pins a night's final stage for hours.
SLEEP_AWAKE_GRACE = timedelta(minutes=30)
# How many consecutive failed poll cycles' worth of age makes a cached sleep
# stage stale enough to stop reporting (see ``sleep_stage_is_stale``). The
# sleep log only advances while the ring is reachable, so a stage that was
# current at the last good poll but has not been refreshed since is old radio
# news once the ring has been gone this long; reporting it as "now" is wrong.
SLEEP_STALE_POLL_CYCLES = 3
# The ring logs steps in 15-minute bins (``steps.SportDetail.time_index``), not
# five-minute periods, so an activity threshold is expressed per bin. While a
# person sleeps a bin records near zero; only genuine walking clears this bar,
# so a freshest recent bin above it means the wearer is up and moving and we
# call sleep "awake" regardless of what the (lagging) sleep log still shows --
# until the ring records a fresh sleep stage covering the current time.
SLEEP_AWAKE_STEPS_PER_BIN = 200
# A step bin is "the wearer is active right now" only while it is the current,
# still-in-progress bin: its start lies within one bin width of now. An older
# active bin (a walk from an hour ago) must not keep the sensor "awake".
SLEEP_ACTIVE_BIN_WINDOW = timedelta(minutes=15)


def _current_sleep_stage(
    sessions: list[sleep.SleepSession], now: datetime
) -> tuple[str | None, datetime | None, bool]:
    """
    Return the (label, end-time, covering) of the stage that matches ``now``.

    ``covering`` is True only when a recorded stage actually spans ``now``
    (a fresh reading from the ring), as opposed to the end-grace fallback.

    A stage covering ``now`` wins outright, so the value tracks the sleeper
    through light/deep/rem as the night progresses. Once ``now`` passes the
    recorded sessions there is no stage to report, so rather than pinning the
    last one (a ring ends a night on light and, verified on a real night, never
    records an awake stage) we report ``awake`` for a bounded grace window past
    the newest session's end - the wake transition - and then ``None`` so the
    sensor self-clears instead of holding a finished night's final stage for
    hours. The returned end-time is that newest session's end (its "wakeup"),
    or None when no session has begun yet; the caller does not key off it.

    Sessions that begin in the future (a ring clock slightly ahead) are ignored,
    so a not-yet-started night cannot cover ``now``. Stages with an unknown wire
    type still yield their (awake/None) label by window.
    """
    covering: sleep.SleepStage | None = None
    ended: datetime | None = None
    for session in sessions:
        # A session that starts after ``now`` has not begun; skip it so its
        # end-time cannot seed the grace window of a night still to come.
        if session.start_time > now:
            continue
        stage = session.stage_at(now)
        if stage is not None and (
            covering is None or stage.start_time >= covering.start_time
        ):
            covering = stage
        # The newest session that has begun sets the wake boundary.
        if ended is None or session.end_time > ended:
            ended = session.end_time
    if covering is not None:
        return covering.label, covering.end_time, True
    if ended is not None and now < ended + SLEEP_AWAKE_GRACE:
        return "awake", ended, False
    return None, ended, False


def sleep_stage_is_stale(
    updated: datetime | None,
    now: datetime,
    poll_interval: timedelta,
    cycles: int = SLEEP_STALE_POLL_CYCLES,
) -> bool:
    """
    True if a cached sleep stage is too old to still report as "now".

    The sleep log only advances while the ring is reachable: a stage that was
    current at the last good poll keeps being returned from the cache on every
    failed poll (the coordinator keeps the last data through its tolerance), so
    with the ring genuinely out of range the value would freeze indefinitely.
    Once the ring has been unreachable for ``cycles`` poll intervals the cached
    stage is old enough that reporting it as the sleeper's current stage is
    wrong, so the sensor drops to unknown instead. A missing timestamp is not
    treated as stale (nothing has been reported to clear).
    """
    if updated is None:
        return False
    return (now - updated).total_seconds() > cycles * poll_interval.total_seconds()


def _recent_steps_active(
    sport_bins: list[tuple[datetime, int, int, float]],
    now: datetime,
    threshold: int = SLEEP_AWAKE_STEPS_PER_BIN,
    window: timedelta = SLEEP_ACTIVE_BIN_WINDOW,
) -> bool:
    """
    True if the freshest recent step bin shows enough walking to mean "up".

    ``sport_bins`` are ``(timestamp, steps, meters, kcal)`` per 15-minute bin.
    The newest bin whose timestamp is within ``window`` of ``now`` is the one
    still being filled; when it already records more than ``threshold`` steps
    the wearer is demonstrably walking, so sleep cannot be in progress even if
    the lagging sleep log has not yet caught up. Bins older than the window are
    a past walk, not activity happening now.
    """
    fresh = [b for b in sport_bins if timedelta(0) <= now - b[0] <= window]
    if not fresh:
        return False
    newest = max(fresh, key=lambda b: b[0])
    return newest[1] > threshold


def _hr_log_fragment(
    log: hr.HeartRateLog, settings: hr_settings.HeartRateLogSettings | None
) -> tuple[int | None, datetime | None, list[tuple[datetime, int]], bool]:
    """
    Extract (heart_rate, timestamp, hr_entries, hr_zero_reading) from a log.

    Shared by the scheduled poll's group 2 and the doorbell's targeted read so
    both derive the live value from the ring's slot grid identically. Heart
    rate is logged on the ring's own slot grid (5-min slots on R02-class
    firmware; the sampling interval itself on the R08), so many slots are 0
    and must be filtered out before picking the latest.
    """
    all_slots = log.heart_rates_with_times()
    entries = [r for r in all_slots if r[0] > 0]
    # Whole-day (timestamp, bpm) series for the backfill manager.
    hr_entries = sorted(((ts, bpm) for bpm, ts in entries), key=lambda x: x[0])
    # Off-finger evidence only from a *new* zero-bpm sample; index
    # is clamped to now because the ring can transmit its whole day
    # of slots and the parser's is-today cleanup zeroes (but does
    # not shrink) the future ones.
    interval = settings.interval if settings else 15
    slot_range = log.range
    # Slots started so far today (slot k covers minutes
    # range*k..range*(k+1)-1). minutes_so_far() is "minutes + 1",
    # so subtract it back before dividing: otherwise the clamp can
    # admit a not-yet-started slot, inflating the zero-evidence
    # gap by a spurious slot.
    slots_now = date_utils.minutes_so_far(date_utils.now()) - 1
    filled = min(max(log.index, 0), len(all_slots), slots_now // slot_range + 1)
    hr_zero_reading = _latest_sample_is_zero(
        all_slots, entries, filled, interval, slot_range
    )
    heart_rate: int | None = None
    heart_rate_timestamp: datetime | None = None
    if entries:
        heart_rate, heart_rate_timestamp = max(entries, key=lambda x: x[1])
    return heart_rate, heart_rate_timestamp, hr_entries, hr_zero_reading


def _latest_sample_is_zero(
    all_slots: list[tuple[int, datetime]],
    entries: list[tuple[int, datetime]],
    filled: int,
    interval_minutes: int,
    range_minutes: int,
) -> bool:
    """
    True if the ring's newest *sample* read 0 bpm (off-finger evidence).

    ``range_minutes`` is the log's slot grid: R02-class firmware logs on a
    fixed 5-minute grid (samples sparser, zero slots between them), while
    the R08 grids the day by its sampling interval (one slot per sample,
    grid == interval). Slots between samples are also 0 ("no sample taken
    yet"), so a zero in the newest slot only counts when the newest filled
    slot is clearly newer than the newest non-zero sample. A *worn* ring can
    legitimately show a gap of one logging interval plus one slot: the
    ring's log index advances slot-by-slot while samples land only once per
    interval, so right after the index steps past a sample the newest filled
    slot sits exactly interval + range minutes ahead. Only a gap *beyond*
    that means the ring actually recorded a zero (and then kept advancing),
    i.e. it saw no pulse. Requiring ``> interval + range`` instead of
    ``>= interval`` fixes the intermittent false "Away" seen at interval
    boundaries.
    """
    if filled <= 0:
        return False
    if not entries:
        # The ring has slots but nothing but zeros: it is logging and sees no
        # pulse at all.
        return True
    newest_slot_ts = all_slots[filled - 1][1]
    latest_sample_ts = max(ts for _, ts in entries)
    return newest_slot_ts - latest_sample_ts > timedelta(
        minutes=interval_minutes + range_minutes
    )


class ColmiRingApiClientError(Exception):
    """Exception to indicate a general API error."""


class ColmiRingApiClientCommunicationError(ColmiRingApiClientError):
    """Exception to indicate a communication error."""


class ColmiRingApiClientAuthenticationError(ColmiRingApiClientError):
    """Exception to indicate an authentication error."""


class ColmiRingApiClientBusyError(ColmiRingApiClientCommunicationError):
    """
    Exception to indicate the ring's single link is owned by another session.

    Not a failure of the ring: it means we asked for a second simultaneous
    session (poll vs. motion stream), which its firmware cannot serve. Callers
    that have data already should keep it rather than report an error.
    """


class _RingConnection:
    """
    A single active GATT connection to the ring, managed by HA's BT stack.

    The ring serves exactly one central, so this integration keeps at most one
    connection open at a time and lets every caller share it; that sharing -
    refcounting, the transaction lock, exclusive leases and the idle disconnect
    - lives in :class:`SharedLink`. This class is pure transport: connect,
    dispatch, command. Command handlers are installed per *transaction* (see
    :meth:`begin_transaction`) so stateful multi-packet parsers never leak
    between the users of one long-lived link.
    """

    def __init__(  # noqa: PLR0913 - one bundle of per-connection callbacks
        self,
        hass: HomeAssistant,
        address: str,
        on_seen: Callable[[], None] | None = None,
        *,
        on_battery: Callable[[battery.BatteryInfo], None] | None = None,
        on_activity: Callable[[notifications.ActivityInfo], None] | None = None,
        on_new_data: Callable[[str], None] | None = None,
    ) -> None:
        """
        Store the resolved HA instance and the ring MAC address.

        ``on_seen`` (if given) is invoked on every inbound GATT notification,
        feeding the coordinator's last-seen tracker. Synchronous and cheap by
        contract: it runs inside bleak's notification callback.

        The 0x73 notification channel pushes several kinds of announcement;
        each gets its own callback (see :mod:`colmi_codec.notifications`):

        ``on_battery`` receives the unsolicited battery reports (sub 0x0C),
        for the coordinator to overlay onto the existing battery entities
        without waiting for a poll.

        ``on_activity`` receives the live activity reports (sub 0x12): the
        ring's step, raw-calorie and distance counters, which the
        coordinator currently only logs - the channel's units are not
        settled (see ``coordinator.async_note_activity``).

        ``on_new_data`` is called with a metric's display name ("heart
        rate", "SpO2") when the ring doorbells (subs 0x01/0x03) that it just
        logged a fresh sample. The doorbell frames carry no values, so the
        callback decides whether to poll for them.
        """
        self._hass = hass
        self._address = address
        self._on_seen = on_seen
        self._on_battery = on_battery
        self._on_activity = on_activity
        self._on_new_data = on_new_data
        # What the link is being used for right now, for log lines only; the
        # shared link restamps it as each user takes the transaction lock.
        self.purpose = "link"
        self._client: BleakClient | None = None
        self._rx_char: BleakGATTCharacteristic | None = None
        # Fresh, stateful parsers per *transaction* so multi-packet logs cannot
        # leak between users of the same link (see begin_transaction).
        self._handlers: dict[int, Callable[[bytearray], Any]] = {}
        self._queues: dict[int, asyncio.Queue] = {}
        # When each command byte's parsed result was enqueued by ``_handle_tx``
        # (monotonic). A waiter that finds its reply already queued cannot tell
        # from the collection time when the ring actually sent it; this stamp
        # is what lets ``pipeline_commands`` measure true per-command arrival
        # latencies and distinguish a ring that batches replies from one that
        # answers serially. For multi-packet logs the stamp is the completion
        # packet's arrival (the parser returns None until the log is whole).
        self._queue_arrived_at: dict[int, float] = {}
        # The big-data channel (de5bf72a/729) carries the per-day histories the
        # 16-byte command frame cannot fit (skin temperature, sleep, SpO2). Its
        # ``bc <type> ...`` frames arrive fragmented across notifications on the
        # same notify characteristic as command replies, so they are collected by
        # a dedicated reassembler that is fed only while a big-data read is in
        # progress (``_bigdata_active``): that keeps a concurrent RAW motion
        # stream, whose packets would confuse the buffer, from reaching it. The
        # write characteristic is the V2 command char, resolved in ``connect``.
        self._bd_rx_char: BleakGATTCharacteristic | None = None
        self._bigdata = BigDataReassembler()
        self._bigdata_active = False
        self._bigdata_frames: list[tuple[int, bytes]] = []
        self._bigdata_event = asyncio.Event()
        # Open-ended streams (the RAW accelerometer) need every packet for a
        # command byte, not one reply per command, so they register here.
        self._listeners: dict[int, list[Callable[[bytearray], None]]] = {}
        # The ring's notifications are announcements, not replies, so they
        # have no per-transaction handler; these listeners live for the whole
        # link. The 0x73 one dispatches the notification channel by
        # sub-command (see ``_on_notification_frame``); the 0x2F one swallows
        # the bulk-transfer size announcement (see
        # ``_on_packet_size_frame``). Registering each also marks its opcode
        # as expected traffic in ``_handle_tx``, so a push no longer surfaces
        # as an "Unexpected packet type ..." warning.
        self.add_listener(notifications.CMD_NOTIFICATION, self._on_notification_frame)
        self.add_listener(notifications.CMD_PACKET_SIZE, self._on_packet_size_frame)
        # Command bytes already reported as unexpected on this link. An
        # unfamiliar byte is a diagnosis the first time and a flood afterwards,
        # since a stream repeats its frames every second, so each one is named
        # at most once per connection.
        self._logged_unexpected: set[int] = set()
        # Bulk-transfer sizes already complained about on this link, same
        # once-per-connection rationale as above, keyed by size rather than
        # opcode because a ring may announce more than one.
        self._logged_packet_sizes: set[int] = set()
        # Monotonic time the link came up, so a disconnect can be reported with
        # how long it lasted: "the stream died 29 ms after opening" and "the
        # stream died after 20 minutes" are completely different bugs, and
        # without the age the log lines look identical.
        self.linked_at: float | None = None
        # True once *we* started closing the link, so the disconnect callback
        # can say who ended it rather than leaving that to guesswork.
        self.closing = False
        # Set when bleak reports the link dropped, so stream sessions can end
        # instead of waiting out their own timeout.
        self.dead = asyncio.Event()
        # Set when the ring echoes back our host-introduction frame (0x04),
        # confirming it is ready to accept commands.
        self._intro_echo = asyncio.Event()
        # Called with *every* notification on this link, whatever its command
        # byte. Used to account for what a stream session actually received, so
        # a stream on an unexpected command byte is not misread as silence.
        self.observer: Callable[[bytearray], None] | None = None
        # Second tap, fired *before* the 16-byte length filter, so the dev-only
        # debug probe (debug_probe.py) also sees frames the normal dispatch
        # drops. Deliberately separate from ``observer``: a stream session may
        # own that one while a probe captures alongside it.
        self.raw_observer: Callable[[bytearray], None] | None = None
        # Third tap, also above the length filter, but owned by a session rather
        # than the probe. The R08's touch reports are 3-byte HID reports, so the
        # 16-byte UART dispatch below cannot carry them: it would discard every
        # gesture as "a packet of unexpected length". Fired for notifications of
        # *any* length, because the ring has been observed multiplexing a 16-byte
        # UART echo onto the touch report characteristic too - an observer must
        # therefore check the length itself (see ``r08.TOUCH_REPORT_LEN``).
        self.touch_observer: Callable[[bytearray], None] | None = None
        # Monotonic timestamp of the most recent motion packet (see
        # ``add_motion_timestamp``); used by the stream watchdog.
        self.last_motion: float | None = None
        # Notification-activity tracking for timeout diagnostics: when a poll
        # command times out, these say whether the ring sent *anything* on the
        # link meanwhile (a live-but-unanswered ring vs a silent/dead one).
        # Counted in ``_handle_tx`` for every 16-byte frame, whatever its byte.
        self._rx_count = 0
        self._last_rx_at: float | None = None
        self._last_rx_hex = ""

    # Rings advertise roughly once per second, so HA's scanner normally
    # re-lists the device within a couple of poll attempts.
    _RESOLVE_TIMEOUT_S = 10.0
    _RESOLVE_POLL_S = 0.5

    async def _async_resolve_device(self) -> BLEDevice:
        """
        Resolve the ring to HA's BLEDevice, waiting briefly for a miss.

        ``establish_connection`` requires a real (HA) ``BLEDevice``: passing
        the raw MAC string crashes bleak_retry_connector on BlueZ
        (``'str' object has no attribute 'details'``). So when HA's scanner
        cache does not currently list the ring, wait up to a few seconds for
        one of its advertisements to arrive instead of falling back to the
        address string; if it never shows up, fail with a retryable error
        (UpdateFailed -> next scheduled poll) rather than an AttributeError.
        """
        from homeassistant.components.bluetooth import (  # noqa: PLC0415
            async_ble_device_from_address,
        )

        deadline = time.monotonic() + self._RESOLVE_TIMEOUT_S
        while True:
            device = async_ble_device_from_address(
                self._hass, self._address, connectable=True
            )
            if device is not None:
                return device
            if time.monotonic() >= deadline:
                msg = (
                    f"Colmi ring {self._address} was not seen by HA bluetooth "
                    f"within {self._RESOLVE_TIMEOUT_S:.0f}s (out of range or "
                    "advertising is off)"
                )
                raise ColmiRingApiClientCommunicationError(msg)
            await asyncio.sleep(self._RESOLVE_POLL_S)

    async def connect(self) -> _RingConnection:
        """Resolve + connect the device through HA's Bluetooth stack."""
        # Resolve to HA's BLEDevice so the connection is routed to the
        # adapter / ESPHome proxy that actually sees the ring.
        target: BLEDevice = await self._async_resolve_device()

        try:
            self._client = await establish_connection(
                BleakClient,
                target,
                name="Colmi Ring",
                disconnected_callback=self._on_disconnect,
            )

            # Newer Colmi firmware (R09 and some R08 builds) carries the
            # vendor channel on the second service family, and some units
            # publish *only* that one, so neither family alone may be
            # required: resolve both up front and accept either.
            service = self._client.services.get_service(UART_SERVICE_UUID)
            v2_service = self._client.services.get_service(VENDOR_SERVICE_V2_UUID)
            if service is None and v2_service is None:
                # Dump the GATT table the ring *does* expose: without this
                # line we cannot tell "wrong service family" from "ring
                # simply not talking" - both surface to the user as the
                # same "Unable to reach the ring" setup error. WARNING on
                # purpose: this is the only trace in a failing user's log.
                LOGGER.warning(
                    "Colmi ring %s GATT table (no vendor service): %s",
                    self._address,
                    " | ".join(self.debug_gatt_table()),
                )
                msg = f"Ring {self._address} does not expose the Colmi UART service"
                raise ColmiRingApiClientCommunicationError(msg)

            rx_char = service.get_characteristic(UART_RX_CHAR_UUID) if service else None
            if rx_char is None and v2_service is not None:
                # No UART RX (or no UART service at all): fall back to the
                # second service's command characteristic, which carries the
                # same 16-byte frames on these firmwares.
                rx_char = v2_service.get_characteristic(VENDOR_COMMAND_CHAR_V2_UUID)
                if rx_char is not None:
                    LOGGER.info(
                        "Colmi ring %s has no UART RX; using %s for commands",
                        self._address,
                        VENDOR_COMMAND_CHAR_V2_UUID,
                    )
            if rx_char is None:
                LOGGER.warning(
                    "Colmi ring %s GATT table (no writable command char): %s",
                    self._address,
                    " | ".join(self.debug_gatt_table()),
                )
                msg = f"Ring {self._address} is missing the UART RX characteristic"
                raise ColmiRingApiClientCommunicationError(msg)
            self._rx_char = rx_char

            # The big-data histories are written to the second service's command
            # characteristic (the same ``de5bf72a`` that doubles as the command
            # char on rings without a UART service). A ring exposing neither that
            # characteristic nor the UART service cannot answer a big-data read,
            # so leave the channel unset and let a read report it.
            if v2_service is not None:
                self._bd_rx_char = v2_service.get_characteristic(
                    VENDOR_COMMAND_CHAR_V2_UUID
                )

            # Subscribe *every* notify characteristic the ring offers: rings
            # that publish both services answer on either one, so missing a
            # subscription reads to the caller as a silent ring.
            subscribed: list[str] = []
            for uuid, owner in (
                (UART_TX_CHAR_UUID, service),
                (VENDOR_NOTIFY_CHAR_V2_UUID, v2_service),
            ):
                if owner is None or owner.get_characteristic(uuid) is None:
                    continue
                await self._client.start_notify(uuid, self._handle_tx)
                subscribed.append(uuid)
            if not subscribed:
                LOGGER.warning(
                    "Colmi ring %s GATT table (no notify char): %s",
                    self._address,
                    " | ".join(self.debug_gatt_table()),
                )
                msg = f"Ring {self._address} is missing the UART TX characteristic"
                raise ColmiRingApiClientCommunicationError(msg)

            # DEBUG table for every successful link: proves which vendor
            # services a ring exposes, and lists the command char's write
            # properties (write vs write-without-response) that _send assumes.
            if LOGGER.isEnabledFor(logging.DEBUG):
                LOGGER.debug(
                    "Colmi ring %s GATT table: %s",
                    self._address,
                    " | ".join(self.debug_gatt_table()),
                )
            self.linked_at = time.monotonic()

            await self._host_introduction()
        except ColmiRingApiClientError:
            await self.close()
            raise
        except (TimeoutError, BleakError, OSError) as err:
            await self.close()
            raise ColmiRingApiClientCommunicationError(
                f"Could not connect to Colmi ring {self._address}: {err}"
            ) from err

        return self

    async def _host_introduction(self) -> None:
        """
        Greet the ring and wait for its echo as the readiness signal.

        Some firmware ignores every command until the host introduces itself.
        The ring acknowledges the greeting with a zeroed 0x04 frame. Instead
        of blindly sleeping, send the intro and wait up to INIT_SETTLE_S for
        that echo; rings that do not echo (older firmware, or already settled)
        proceed immediately on timeout.
        """
        intro = packet.make_packet(
            CMD_HOST_INTRO,
            bytearray([*_HOST_INTRO_VERSION, *_HOST_INTRO_NAME]),
        )
        try:
            await self._send(intro)
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not take the host-introduction write",
                self._address,
            )
            return
        # Bounded wait for the echo: assume readiness anyway on timeout.
        try:
            await asyncio.wait_for(self._intro_echo.wait(), timeout=INIT_SETTLE_S)
            LOGGER.debug("Colmi ring %s acknowledged host introduction", self._address)
        except TimeoutError:
            LOGGER.debug(
                "Colmi ring %s did not echo intro within %ss; proceeding",
                self._address,
                INIT_SETTLE_S,
            )

    def begin_transaction(self) -> None:
        """
        Install the command handlers for one transaction on this link.

        Built fresh each time because the log parsers are stateful across the
        multiple packets of one reply: a parser left over from an earlier user
        of the shared link could finish a *later* user's log mid-stream. The
        handlers live only for the transaction that owns the transaction lock,
        and :meth:`end_transaction` removes them, so a reply that arrives late
        (after its command already timed out) is just an unexpected packet
        rather than an answer handed to the wrong caller.
        """
        self._handlers = {
            battery.CMD_BATTERY: battery.parse_battery,
            hr.CMD_READ_HEART_RATE: HeartRateLogParser().parse,
            hr_settings.CMD_HEART_RATE_LOG_SETTINGS: (
                hr_settings.parse_heart_rate_log_settings
            ),
            hrv_history.CMD_AUTO_HRV_PREF: hrv_history.parse_hrv_pref_reply,
            temperature.CMD_AUTO_TEMP_PREF: temperature.parse_temp_pref_reply,
            spo2.CMD_AUTO_SPO2_PREF: spo2.parse_spo2_pref_reply,
            stress.CMD_AUTO_STRESS_PREF: stress.parse_stress_pref_reply,
            real_time.CMD_START_REAL_TIME: real_time.parse_real_time_reading,
            real_time.CMD_STOP_REAL_TIME: real_time.parse_stop_reading,
            set_time_mod.CMD_SET_TIME: set_time_mod.parse_set_time_packet,
            steps.CMD_GET_STEP_SOMEDAY: SportDetailParser().parse,
            stress.CMD_READ_STRESS: StressLogParser().parse,
            hrv_history.CMD_SYNC_HRV: HrvLogParser().parse,
        }
        self._queues = {cmd: asyncio.Queue() for cmd in self._handlers}

    def end_transaction(self) -> None:
        """Tear down the handlers installed by :meth:`begin_transaction`."""
        self._handlers = {}
        self._queues = {}

    def _on_disconnect(self, _client: BleakClient) -> None:
        """
        Best-effort: wake any waiting readers so they don't hang.

        The link *purpose*, who closed the link, and the link's age are in the
        message because a bare "disconnected" is useless when several kinds of
        caller share an address: the line that killed the motion stream and
        the line for an ordinary poll finishing look identical, and only the
        age distinguishes "dropped by something else 29 ms after opening" from
        "closed normally at the end of a session".
        """
        age = (
            "unknown age"
            if self.linked_at is None
            else f"after {time.monotonic() - self.linked_at:.3f}s"
        )
        who = "closed by us" if self.closing else "DROPPED BY PEER"
        LOGGER.debug(
            "Colmi ring %s link (%s) disconnected (%s, %s)",
            self._address,
            self.purpose,
            age,
            who,
        )
        self.dead.set()

    def add_listener(self, cmd: int, listener: Callable[[bytearray], None]) -> None:
        """Receive *every* notification whose command byte is ``cmd``."""
        self._listeners.setdefault(cmd, []).append(listener)

    def remove_listener(self, cmd: int, listener: Callable[[bytearray], None]) -> None:
        """Undo :meth:`add_listener`; unknown listeners are ignored."""
        listeners = self._listeners.get(cmd)
        if listeners and listener in listeners:
            listeners.remove(listener)

    def _on_notification_frame(self, packet: bytearray) -> None:
        """Route one 0x73 notification frame to whoever asked for its kind."""
        sub = notifications.notification_sub(packet)
        if sub == notifications.SUB_BATTERY:
            info = notifications.parse_battery_push(packet)
            if info is not None and self._on_battery is not None:
                self._on_battery(info)
                return
        elif sub == notifications.SUB_LIVE_ACTIVITY:
            activity = notifications.parse_live_activity(packet)
            if activity is not None and self._on_activity is not None:
                self._on_activity(activity)
                return
        elif sub in (notifications.SUB_NEW_HR, notifications.SUB_NEW_SPO2):
            # Doorbell: the frame carries no values, only "the ring has
            # logged a new sample of this metric"; the callback polls.
            if self._on_new_data is not None:
                self._on_new_data(
                    MEASURE_HEART_RATE
                    if sub == notifications.SUB_NEW_HR
                    else MEASURE_SPO2
                )
                return
        elif sub == notifications.SUB_NEW_STEPS:
            # Doorbell for a step log the ring just wrote; the same day
            # counters arrive inline on the live-activity sub anyway, so
            # a poll chasing this one would duplicate work for free.
            return
        # Anything else on this channel (including a known sub-command whose
        # payload was too short to decode) stays unacknowledged. At debug
        # because the ring may repeat it.
        LOGGER.debug(
            "Colmi ring %s sent a 0x%02X notification we do not interpret yet: %s",
            self._address,
            notifications.CMD_NOTIFICATION,
            packet.hex(" "),
        )

    def _on_packet_size_frame(self, packet: bytearray) -> None:
        """
        Swallow the ring's bulk-transfer size announcement (0x2F).

        The announced size describes how much the ring packs into one
        notification on the V2 big-data channel, which this transport
        subscribes to but never asks anything of - every history read we
        issue is answered in plain 16-byte frames. So an expected size is
        pure information and logs nothing. An unexpected size changes
        nothing we do either, but it says the ring sits on a link geometry
        we have not seen, which is worth naming once per size per link.
        """
        size = notifications.parse_packet_size(packet)
        if size is None or size in notifications.EXPECTED_PACKET_SIZES:
            return
        if size not in self._logged_packet_sizes:
            self._logged_packet_sizes.add(size)
            LOGGER.warning(
                "Colmi ring %s announced a bulk-transfer payload size of %d"
                " bytes, which no ring has announced before: %s",
                self._address,
                size,
                packet.hex(" "),
            )

    def touch_motion(self) -> None:
        """Record that motion data just arrived (feeds the stream watchdog)."""
        self.last_motion = time.monotonic()

    # ------------------------------------------------------------------
    # Dev-only debug probe helpers (see debug_probe.py). These deliberately
    # poke past the normal dispatch: the point of a probe is to see what the
    # ring actually sends, not only what this transport knows how to parse.
    # ------------------------------------------------------------------

    def debug_gatt_table(self) -> list[str]:
        """
        One line per service and characteristic, for the probe log.

        Handles are included because they, not UUIDs, identify a declaration:
        a Bluetooth HID device publishes several characteristics under one UUID
        (the R08 has four ``2a4d`` Reports), so a capture that names only UUIDs
        cannot say which of them anything happened on.
        """
        if self._client is None:
            return ["(no client)"]
        lines: list[str] = []
        for service in self._client.services:
            lines.append(f"service {service.uuid}")
            lines.extend(
                f"  char {char.uuid}#{char.handle} [{', '.join(char.properties)}]"
                for char in service.characteristics
            )
        return lines

    async def debug_subscribe_extras(
        self,
        on_notify: Callable[[BleakGATTCharacteristic, bytearray], None],
    ) -> tuple[list[BleakGATTCharacteristic], list[BleakGATTCharacteristic]]:
        """
        Subscribe to every other notify/indicate characteristic we can find.

        A probe hunting for an undocumented report (an R08 touch event, say)
        must not assume it arrives on the UART TX characteristic. Each
        characteristic is subscribed individually so one refusal (a firmware
        that errors on a CCCD write) does not lose the rest.

        Returns ``(subscribed, refused)`` *as characteristic objects* rather
        than UUIDs. Addressing by object is what distinguishes this ring's four
        Report declarations (``2a4d``, same UUID, different handles): addressed
        by UUID, both a subscription and its unsubscribe mean "whichever
        declaration the stack happens to find first", so the probe can end up
        listening on a report that is not the one carrying events. Refusals are
        returned rather than swallowed for the same reason - in a live capture
        exactly one of the two notify-capable ``2a4d`` declarations refused the
        CCCD write, and being able to retry that specific one (see
        :meth:`debug_subscribe_specific`) is what separates "this device is
        silent" from "the only report characteristic we could enable is silent".
        """
        assert self._client is not None
        candidates = [
            char
            for service in self._client.services
            for char in service.characteristics
            # The UART TX characteristic is already dispatched through
            # _handle_tx; anything else that can notify is fair game.
            if char.uuid.upper() != UART_TX_CHAR_UUID
            and {"notify", "indicate"} & set(char.properties)
        ]
        return await self.debug_subscribe_specific(candidates, on_notify)

    async def debug_subscribe_specific(
        self,
        chars: Sequence[BleakGATTCharacteristic],
        on_notify: Callable[[BleakGATTCharacteristic, bytearray], None],
    ) -> tuple[list[BleakGATTCharacteristic], list[BleakGATTCharacteristic]]:
        """
        Subscribe to the given characteristics, one at a time.

        Split out from :meth:`debug_subscribe_extras` so a probe can retry a
        known set after changing the device's state: a peripheral may reject a
        CCCD write while its input source is idle and accept the same write
        once configured, so an early refusal is not necessarily a final one.
        """
        assert self._client is not None
        subscribed: list[BleakGATTCharacteristic] = []
        refused: list[BleakGATTCharacteristic] = []
        for char in chars:
            try:
                await self._client.start_notify(char, on_notify)
            except (TimeoutError, BleakError, OSError):
                refused.append(char)
                continue
            subscribed.append(char)
        return subscribed, refused

    async def debug_unsubscribe_extras(
        self,
        chars: list[BleakGATTCharacteristic],
    ) -> None:
        """Best-effort undo of :meth:`debug_subscribe_extras`."""
        if self._client is None:
            return
        for char in chars:
            try:
                await self._client.stop_notify(char)
            except (TimeoutError, BleakError, OSError):
                LOGGER.debug(
                    "Probe could not unsubscribe %s (handle %d)",
                    char.uuid,
                    char.handle,
                )

    async def debug_send(self, frame: bytearray) -> None:
        """Send one raw caller-built frame (the probe supplies the checksum)."""
        await self._send(frame)

    async def debug_write(self, uuid: str, data: bytearray) -> int:
        """
        Write one arbitrary characteristic by UUID, for the dev probe.

        Two write styles exist in the wild and picking wrong is an instant
        failure: the ring's UART RX characteristic is write-without-response,
        while a Bluetooth HID Control Point (``2a4c``) is too, but other
        characteristics insist on a response. Bleak does not reliably infer it
        here, so the choice comes straight from the characteristic's own
        advertised properties.

        Returns the handle actually written, because a UUID can name more than
        one declaration - this ring publishes four Report characteristics
        (``2a4d``) - and then "which one did I just write" is the question the
        capture turns on.
        """
        if self._client is None:
            raise ColmiRingApiClientError("not connected")
        char = self._client.services.get_characteristic(uuid)
        if char is None:
            raise ColmiRingApiClientError(f"no characteristic {uuid}")
        props = set(char.properties)
        if "write-without-response" in props:
            response = False
        elif "write" in props:
            response = True
        else:
            raise ColmiRingApiClientError(f"{uuid} is not writable ({char.properties})")
        await self._client.write_gatt_char(char, data, response=response)
        return char.handle

    async def debug_read(self, specifier: BleakGATTCharacteristic | int | str) -> bytes:
        """
        Read one characteristic, for the dev probe.

        Some answers are descriptors of the protocol rather than traffic: the
        Bluetooth HID Report Map (``2a4b``) says exactly how this ring's input
        reports are laid out, which no amount of packet sniffing will tell you
        if the device stays quiet during the capture.

        Accepts a characteristic object or handle as well as a UUID, for the
        same reason the subscription helpers do: duplicated UUIDs make "read
        this by UUID" mean "read whichever declaration the stack found first".
        """
        assert self._client is not None
        return bytes(await self._client.read_gatt_char(specifier))

    def debug_readable_chars(self) -> list[BleakGATTCharacteristic]:
        """
        Every characteristic with a readable value, for the probe's dump.

        Characteristics, not UUIDs: addressing by object is what distinguishes
        the ring's four ``2a4d`` Report declarations from one another.
        """
        if self._client is None:
            return []
        return [
            char
            for service in self._client.services
            for char in service.characteristics
            if "read" in char.properties
        ]

    def debug_gatt_chars(self) -> list[BleakGATTCharacteristic]:
        """Every characteristic on the link, for the dev probe's inspection."""
        if self._client is None:
            return []
        return [
            char
            for service in self._client.services
            for char in service.characteristics
        ]

    def debug_char_descriptors(
        self,
        char: BleakGATTCharacteristic,
    ) -> list[BleakGATTDescriptor]:
        """
        A characteristic's descriptors, for the dev probe to name and read.

        Descriptors are where a duplicated UUID stops being ambiguous: a
        Bluetooth HID Report characteristic carries a Report Reference
        (``2908``) holding its report ID and type (1 Input / 2 Output /
        3 Feature), which is what says which of four ``2a4d`` declarations is
        the input report, and therefore which one to listen to.
        """
        return list(char.descriptors)

    async def debug_read_descriptor(self, descriptor: BleakGATTDescriptor) -> bytes:
        """Read one descriptor, for the dev probe."""
        assert self._client is not None
        return bytes(await self._client.read_gatt_descriptor(descriptor.handle))

    async def close(self) -> None:
        """Disconnect the GATT link; safe to call twice or on a dead link."""
        if self._client is None:
            return
        # Set before disconnecting so the callback can tell our own teardown
        # apart from the peer dropping us, which is the distinction that says
        # whether a short-lived stream was closed by us or by the ring.
        self.closing = True
        try:
            await self._client.disconnect()
        except (TimeoutError, BleakError, OSError):
            LOGGER.debug("Ignoring disconnect error for %s", self._address)

    def _notify_observers(self, packet: bytearray) -> None:
        """
        Run the whole-packet taps, before any filtering of this packet.

        Three of them, each fenced: a callback raising here would otherwise
        propagate out of the bleak notification callback and stop notifications
        for the whole link, so no tap may be allowed to kill the others.

        - ``raw_observer`` is the debug probe's tap: it sees *every*
          notification, including lengths this transport discards.
        - ``touch_observer`` is a session's tap, placed above the length gate
          because a 3-byte HID touch report must not be discarded as "a packet
          of unexpected length" before the session that asked for it sees it.
        - ``_on_seen`` is not about the packet at all: any inbound notification
          is proof the ring is alive and in range, whether or not this packet is
          usable. The coordinator's throttle absorbs a stream's per-second
          flood.
        """
        if self.raw_observer is not None:
            try:
                self.raw_observer(packet)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring raw packet observer raised")
        if self.touch_observer is not None:
            try:
                self.touch_observer(packet)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring touch report observer raised")
        if self._on_seen is not None:
            try:
                self._on_seen()
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring on-seen callback raised")

    def _handle_tx(self, char: BleakGATTCharacteristic, packet: bytearray) -> None:
        """
        Bleak notification callback: dispatch a packet to whoever wants it.

        Registered on the UART TX characteristic *and* (for an armed touch
        session) on the HID report characteristic, so the length test below is
        what tells the two streams of traffic apart rather than the callback.
        """
        self._notify_observers(packet)
        # Big-data ``bc`` frames are neither 16 bytes nor command-keyed, so the
        # length/dispatch logic below would drop them as an unexpected length.
        # While a big-data read owns the channel, hand every notification to the
        # reassembler and consume it here, whether or not it is a complete frame.
        if self._bigdata_active:
            self._feed_bigdata(packet)
            return
        if len(packet) != 16:
            # HID touch reports are 3 bytes by design (the Consumer Control
            # report is 24 one-bit fields), so a session that is listening for
            # them owns short frames and the complaint would be pure noise at
            # gesture rate. Anything else of a surprising length is still named.
            if self.touch_observer is None or len(packet) != r08.TOUCH_REPORT_LEN:
                LOGGER.debug(
                    "Ignoring packet of unexpected length (%d bytes) from %s: %s",
                    len(packet),
                    getattr(char, "handle", "?"),
                    packet.hex(" "),
                )
            return
        cmd = packet[0]
        # The host-introduction echo confirms the ring is ready to accept
        # commands; wake the connect handshake gate. This runs before the
        # log-once branch below, so an intro echo that arrives while a
        # listener happens to be registered (or a second echo after the
        # first was logged) still satisfies the connect wait instead of
        # falling through to the "already logged" path.
        if cmd == CMD_HOST_INTRO:
            self._intro_echo.set()
        # Record the frame for timeout diagnostics: a poll command that times
        # out can then say whether the ring was silent or answering on other
        # command bytes meanwhile.
        self._rx_count += 1
        self._last_rx_at = time.monotonic()
        self._last_rx_hex = packet.hex(" ")
        if self.observer is not None:
            # Counted before dispatch so the tally covers bytes no listener on
            # this session was registered for.
            try:
                self.observer(packet)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring packet observer raised")
        # Streams are served first and unconditionally: a command byte may have
        # no one-shot queue at all (RAW motion never does). A listener raising
        # must not tear down the notification callback for everyone else, so
        # each call is fenced.
        listeners = self._listeners.get(cmd, ())
        for listener in list(listeners):
            try:
                listener(packet)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Colmi ring stream listener raised for cmd %s", cmd)
        handler = self._handlers.get(cmd)
        if handler is None:
            # A frame a stream listener consumed is exactly what that session
            # asked for, so it is not unexpected; anything else is named once
            # per link (see _log_unhandled_packet).
            if not listeners:
                self._log_unhandled_packet(cmd, packet)
            return
        result = handler(packet)
        if result is not None:
            # Stamp before enqueueing: a waiter may collect the result in the
            # same loop turn, and the stamp must still say when it arrived.
            self._queue_arrived_at[cmd] = time.monotonic()
            self._queues[cmd].put_nowait(result)

    def _log_unhandled_packet(self, cmd: int, packet: bytearray) -> None:
        """
        Name a 16-byte frame no handler claimed, once per command byte.

        Hex as well as decimal, plus the whole payload: the command bytes this
        integration knows are a small table, so an unfamiliar one is easier to
        recognise (and look up) as 0x5E than as 94, and the body is the only
        evidence available when the ring invents a notification type we have
        no parser for. The purpose says *what* the link was being used for
        when it arrived - the deciding detail when a stream and a poll overlap.
        """
        if cmd in self._logged_unexpected:
            return
        self._logged_unexpected.add(cmd)
        # WARNING on purpose: if the ring answers a query under a command byte
        # we do not parse, this is the only trace of it. Benign commands are
        # the exception: an echo-ACK of a frame *we* sent, or the ring's own
        # connect-handshake chatter (see BENIGN_COMMANDS), is explained
        # traffic, and naming it at WARNING just trains everyone to ignore
        # warnings - it is logged at debug instead.
        if cmd in BENIGN_COMMANDS:
            LOGGER.debug(
                "Ignoring benign packet type %s (0x%02X) from ring during %s: %s",
                cmd,
                cmd,
                self.purpose,
                packet.hex(" "),
            )
        else:
            LOGGER.warning(
                "Unexpected packet type %s (0x%02X) from ring during %s: %s",
                cmd,
                cmd,
                self.purpose,
                packet.hex(" "),
            )

    async def _send(self, packet: bytearray) -> None:
        assert self._client is not None and self._rx_char is not None
        # The ring can drop the GATT link mid-session (walking out of range);
        # bleak then raises BleakError from write_gatt_char. Map it to the
        # retryable client error so the coordinator reports a plain one-line
        # update failure instead of logging a raw traceback.
        try:
            await self._client.write_gatt_char(
                self._rx_char,
                packet,
                # Which command characteristic this link resolved to depends on
                # the firmware, so the write style follows the advertised
                # properties rather than a hardcoded assumption: the UART RX
                # is write-without-response, while a ring that only offers an
                # acknowledged write on its alternate channel would reject it.
                response=_write_needs_response(self._rx_char),
            )
        except (TimeoutError, BleakError, OSError) as err:
            raise ColmiRingApiClientCommunicationError(
                f"Lost connection to Colmi ring {self._address}"
                " (out of range or disconnected)"
            ) from err

    async def _command(self, packet: bytearray, cmd: int) -> Any:
        """
        Send a command and await its (final) parsed reply.

        The reply wait races the link's ``dead`` event rather than only the
        timeout: under the shared link the connection can drop *between*
        transactions (the peer ends it, or a lease tears it down), and a caller
        sitting out the full :data:`REPLY_TIMEOUT` for a ring that is already
        gone would make every retry slower than it needs to be.
        """
        # Snapshot the RX state before sending so a timeout can report what
        # (if anything) arrived during the wait: a ring that sent nothing is
        # silent/dead, one that sent other frames is answering but not this
        # command. The link age and dead flag round out the picture.
        rx_before = self._rx_count
        sent_at = time.monotonic()
        await self._send(packet)
        reply = asyncio.ensure_future(self._queues[cmd].get())
        dropped = asyncio.ensure_future(self.dead.wait())
        try:
            # FIRST_COMPLETED is essential: asyncio.wait defaults to
            # ALL_COMPLETED, and ``dropped`` (dead.wait()) never completes on a
            # live link, so without it every command burned the full
            # REPLY_TIMEOUT even when the reply arrived in <1s.
            done, _ = await asyncio.wait(
                {reply, dropped},
                timeout=REPLY_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if reply in done and not reply.cancelled():
                # Slow-reply diagnosis: the R08+ family answers every poll
                # command but sometimes ~9s per command, which the old 10s
                # budget treated as a timeout. Log the true latency so the
                # field data shows which commands are slow and by how much.
                elapsed = time.monotonic() - sent_at
                if elapsed > 2.0:
                    LOGGER.debug(
                        "Colmi ring %s command 0x%02X answered in %.2fs (purpose=%s)",
                        self._address,
                        cmd,
                        elapsed,
                        self.purpose,
                    )
            if not done:
                arrived = self._rx_count - rx_before
                age = (
                    "unknown"
                    if self.linked_at is None
                    else f"{time.monotonic() - self.linked_at:.1f}s"
                )
                last_rx = (
                    "none since link-up"
                    if self._last_rx_at is None
                    else f"{self._last_rx_hex} "
                    f"({time.monotonic() - self._last_rx_at:.1f}s ago)"
                )
                LOGGER.warning(
                    "Colmi ring %s did not answer command 0x%02X within"
                    " %.0fs (purpose=%s, link age=%s, dead=%s, frames"
                    " arrived during wait=%d, total frames=%d, last frame=%s)."
                    " A ring that answers nothing is usually asleep or has its"
                    " command channel stuck; one that answers other commands"
                    " but not this one points at a protocol mismatch.",
                    self._address,
                    cmd,
                    REPLY_TIMEOUT,
                    self.purpose,
                    age,
                    self.dead.is_set(),
                    arrived,
                    self._rx_count,
                    last_rx,
                )
                raise ColmiRingApiClientCommunicationError(
                    f"Timed out waiting for command {cmd} from ring {self._address}"
                )
            if dropped in done:
                raise ColmiRingApiClientCommunicationError(
                    f"Link to Colmi ring {self._address} dropped while waiting"
                    f" for command {cmd}"
                )
            return reply.result()
        finally:
            # ``asyncio.wait`` leaves the loser running; both waiters are
            # internal, so cancel whatever is still pending.
            for waiter in (reply, dropped):
                if not waiter.done():
                    waiter.cancel()

    async def pipeline_commands(
        self,
        requests: list[tuple[bytearray, int]],
        *,
        short_reply: dict[int, float] | None = None,
    ) -> dict[int, Any]:
        """
        Send several commands back-to-back, then await all replies together.

        Experiment for the R08+ rings: measured over ESPHome proxies, they
        answer each poll command ~9-10s after the request (see
        :data:`REPLY_TIMEOUT`), so the serial request/reply poll burns one
        timeout window per command. If the delay is instead a slow internal
        tick that paces replies regardless of request spacing, a burst of N
        commands collects all N answers inside a single window and the poll
        groups shrink from N x 10s to ~10-15s. Returns parsed results keyed
        by command byte; a command that did not answer before the shared
        deadline is simply absent, which callers treat like a
        :class:`ColmiRingApiClientError` on the serial path. ``short_reply``
        gives selected commands (the capability bitmap, which some firmware
        never answers) a tighter budget so they cannot eat the batch.
        """
        # Per-command send stamps: the burst is supposed to be (near-)instant,
        # so the latencies below are measured from each command's own send,
        # not just from the first one, to catch a ring that paces accepts.
        burst_start = time.monotonic()
        sent_at: dict[int, float] = {}
        for req_packet, cmd in requests:
            sent_at[cmd] = time.monotonic()
            await self._send(req_packet)
        burst_end = time.monotonic()
        deadline = burst_start + REPLY_TIMEOUT
        rx_before = self._rx_count
        LOGGER.debug(
            "Colmi ring %s pipeline burst (purpose=%s): sent %d command(s) "
            "%s in %.3fs; collecting against one shared %.0fs deadline",
            self._address,
            self.purpose,
            len(requests),
            ", ".join(f"0x{cmd:02X}" for _packet, cmd in requests),
            burst_end - burst_start,
            REPLY_TIMEOUT,
        )
        results: dict[int, Any] = {}
        arrivals: dict[int, float] = {}
        dropped = asyncio.ensure_future(self.dead.wait())
        try:
            for _packet, cmd in requests:
                if dropped.done():
                    LOGGER.debug(
                        "Colmi ring %s pipeline aborted: link dropped before "
                        "collecting 0x%02X (purpose=%s)",
                        self._address,
                        cmd,
                        self.purpose,
                    )
                    break
                collect_start = time.monotonic()
                cap = deadline
                short = short_reply.get(cmd) if short_reply else None
                if short is not None:
                    cap = min(cap, collect_start + short)
                remaining = max(cap - collect_start, 0.05)
                waiter = asyncio.ensure_future(self._queues[cmd].get())
                # FIRST_COMPLETED: ``dropped`` never completes on a live
                # link, so the ALL_COMPLETED default burned the whole
                # shared deadline on the first command of every burst.
                done, _ = await asyncio.wait(
                    {waiter, dropped},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if waiter in done and not waiter.cancelled():
                    # True arrival, not collection time: the reply may have
                    # landed while we were still waiting on an earlier command.
                    arrived_at = self._queue_arrived_at.get(cmd, time.monotonic())
                    arrivals[cmd] = arrived_at
                    results[cmd] = waiter.result()
                    LOGGER.debug(
                        "Colmi ring %s pipeline 0x%02X answered: %.2fs after "
                        "its send, %.2fs after burst start%s (purpose=%s)",
                        self._address,
                        cmd,
                        arrived_at - sent_at[cmd],
                        arrived_at - burst_start,
                        " (already queued on collection)"
                        if arrived_at < collect_start
                        else "",
                        self.purpose,
                    )
                else:
                    LOGGER.debug(
                        "Colmi ring %s pipeline 0x%02X no reply: waited %.2fs, "
                        "%.2fs since its send%s; %d frame(s) arrived during "
                        "the burst window (purpose=%s)",
                        self._address,
                        cmd,
                        remaining,
                        time.monotonic() - sent_at[cmd],
                        f" (short_reply cap {short:.1f}s)" if short is not None else "",
                        self._rx_count - rx_before,
                        self.purpose,
                    )
                if not waiter.done():
                    waiter.cancel()
        finally:
            if not dropped.done():
                dropped.cancel()
        total = time.monotonic() - burst_start
        if arrivals:
            first_cmd = min(arrivals, key=lambda c: arrivals[c])
            last_cmd = max(arrivals, key=lambda c: arrivals[c])
            spread = arrivals[last_cmd] - arrivals[first_cmd]
            LOGGER.debug(
                "Colmi ring %s pipeline summary (purpose=%s): %d/%d answered "
                "in %.2fs total; arrivals 0x%s..0x%s spread %.2fs "
                "(latencies since own send: %s). Arrivals clustered into a "
                "spread well under REPLY_TIMEOUT mean the ring batches "
                "replies to a burst; a spread comparable to one reply "
                "latency per command means it answers serially.",
                self._address,
                self.purpose,
                len(results),
                len(requests),
                total,
                f"{first_cmd:02X}",
                f"{last_cmd:02X}",
                spread,
                ", ".join(
                    f"0x{cmd:02X}={arrivals[cmd] - sent_at[cmd]:.2f}s"
                    for cmd in arrivals
                ),
            )
        else:
            LOGGER.debug(
                "Colmi ring %s pipeline summary (purpose=%s): 0/%d answered "
                "in %.2fs total",
                self._address,
                self.purpose,
                len(requests),
                total,
            )
        return results

    async def get_battery(self) -> battery.BatteryInfo:
        """Read the battery level + charging state."""
        return await self._command(battery.BATTERY_PACKET, battery.CMD_BATTERY)

    async def get_heart_rate_log(
        self, target: datetime | None = None
    ) -> hr.HeartRateLog | hr.NoData:
        """Read the heart-rate log for one day (defaults to today)."""
        if target is None:
            target = date_utils.start_of_day(date_utils.now())
        return await self._command(
            hr.read_heart_rate_packet(target), hr.CMD_READ_HEART_RATE
        )

    async def get_stress_log(self) -> stress.StressLog | stress.NoData:
        """Read today's stress log (one value per 30-minute slot)."""
        return await self._command(stress.read_stress_packet(), stress.CMD_READ_STRESS)

    async def get_hrv_log(
        self, days_ago: int = 0
    ) -> hrv_history.HrvLog | hrv_history.NoData:
        """Read one day's HRV history (``days_ago`` days before today)."""
        return await self._command(
            hrv_history.read_hrv_packet(days_ago), hrv_history.CMD_SYNC_HRV
        )

    async def get_hrv_pref(self) -> bool:
        """Read whether the ring's all-day HRV monitoring is enabled."""
        return await self._command(
            hrv_history.read_hrv_pref_packet(), hrv_history.CMD_AUTO_HRV_PREF
        )

    async def set_hrv_pref(self, enabled: bool) -> bool:
        """
        Write the all-day HRV monitoring flag; returns the ring's echo.

        The ring answers the write with the same 0x38 frame as a read, so the
        return value is the ring's own confirmation of the new state.
        """
        return await self._command(
            hrv_history.write_hrv_pref_packet(enabled), hrv_history.CMD_AUTO_HRV_PREF
        )

    async def get_stress_pref(self) -> bool:
        """Read whether the ring's all-day stress monitoring is enabled."""
        return await self._command(
            stress.read_stress_pref_packet(), stress.CMD_AUTO_STRESS_PREF
        )

    async def set_stress_pref(self, enabled: bool) -> bool:
        """
        Write the all-day stress monitoring flag; returns the ring's echo.

        The ring answers the write with the same 0x36 frame as a read, so the
        return value is the ring's own confirmation of the new state.
        """
        return await self._command(
            stress.write_stress_pref_packet(enabled), stress.CMD_AUTO_STRESS_PREF
        )

    async def get_temp_pref(self) -> bool:
        """Read whether the ring's all-day temperature monitoring is enabled."""
        return await self._command(
            temperature.read_temp_pref_packet(), temperature.CMD_AUTO_TEMP_PREF
        )

    async def set_temp_pref(self, enabled: bool) -> bool:
        """
        Write the all-day temperature monitoring flag; returns the ring's echo.

        The ring answers the ``3a 03 02`` write with the same frame as a read,
        so the return value is the ring's own confirmation of the new state.
        """
        return await self._command(
            temperature.write_temp_pref_packet(enabled),
            temperature.CMD_AUTO_TEMP_PREF,
        )

    async def get_spo2_pref(self) -> bool:
        """Read whether the ring's all-day blood-oxygen monitoring is enabled."""
        return await self._command(
            spo2.read_spo2_pref_packet(), spo2.CMD_AUTO_SPO2_PREF
        )

    async def set_spo2_pref(self, enabled: bool) -> bool:
        """
        Write the all-day blood-oxygen monitoring flag; returns the ring's echo.

        The ring answers the write with the same 0x2C frame as a read, so the
        return value is the ring's own confirmation of the new state.
        """
        return await self._command(
            spo2.write_spo2_pref_packet(enabled), spo2.CMD_AUTO_SPO2_PREF
        )

    def _feed_bigdata(self, packet: bytearray) -> None:
        """Push one notification into the big-data reassembler; flag frames."""
        frames = self._bigdata.feed(packet)
        if frames:
            self._bigdata_frames.extend(frames)
            self._bigdata_event.set()

    async def _bigdata_request(
        self, frame: bytearray, want_type: int
    ) -> list[tuple[int, bytes]]:
        """
        Send one big-data request and collect every well-formed reply frame.

        Big-data replies arrive fragmented across notifications, so unlike the
        16-byte ``_command`` path this races a completion event the dispatch
        sets whenever the reassembler produces a CRC-valid frame. A reply burst
        is one back-to-back run of frames, so once the first frame lands we keep
        waiting only briefly for stragglers, then take what we have; a ring that
        answers nothing is bounded by the first-frame timeout. The caller
        filters the returned frames by ``want_type`` (the channel multiplexes
        temperature/sleep/SpO2).
        """
        if self._bd_rx_char is None:
            raise ColmiRingApiClientCommunicationError(
                f"Ring {self._address} exposes no big-data command characteristic"
            )
        self._bigdata.reset()
        self._bigdata_frames = []
        self._bigdata_event.clear()
        self._bigdata_active = True
        try:
            assert self._client is not None
            # Same disconnect mapping as _send: the link can drop between
            # transactions, and a raw BleakError from this write would bypass
            # the coordinator's communication-error branch (a one-line WARNING
            # + retry) and surface as an unexpected ERROR with a traceback.
            try:
                await self._client.write_gatt_char(
                    self._bd_rx_char,
                    frame,
                    response=_write_needs_response(self._bd_rx_char),
                )
            except (TimeoutError, BleakError, OSError) as err:
                raise ColmiRingApiClientCommunicationError(
                    f"Lost connection to Colmi ring {self._address}"
                    " (out of range or disconnected)"
                ) from err
            frames = await self._collect_bigdata(want_type)
        finally:
            self._bigdata_active = False
            self._bigdata.reset()
        return frames

    async def _collect_bigdata(self, want_type: int) -> list[tuple[int, bytes]]:
        """Wait for the first reply frame *of the requested type*, then drain.

        ``_bigdata_event`` fires on any CRC-valid frame, including one for a
        different metric, so the wait re-checks ``_bigdata_frames`` after each
        wake and keeps waiting (within the same first-frame budget) when the
        frame that arrived was not the one requested. Ending the wait on a
        wrong-type frame would discard the real reply still in flight.
        """
        rx_before = self._rx_count
        got_first = False
        deadline = time.monotonic() + BIGDATA_FIRST_FRAME_S
        while not got_first:
            if any(frame_type == want_type for frame_type, _ in self._bigdata_frames):
                got_first = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Clear before waiting: a frame arriving between the check
            # above and this clear is already in ``_bigdata_frames``,
            # so the next loop iteration sees it without the event.
            self._bigdata_event.clear()
            first = asyncio.ensure_future(self._bigdata_event.wait())
            dropped = asyncio.ensure_future(self.dead.wait())
            try:
                # FIRST_COMPLETED: ``dropped`` never completes on a live
                # link, so the ALL_COMPLETED default burned the whole
                # first-frame budget even when the first frame landed
                # in <1s.
                done, _ = await asyncio.wait(
                    {first, dropped},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for waiter in (first, dropped):
                    if not waiter.done():
                        waiter.cancel()
            if dropped in done:
                raise ColmiRingApiClientCommunicationError(
                    f"Link to Colmi ring {self._address} dropped during"
                    f" big-data read 0x{want_type:02X}"
                )
            if not any(
                frame_type == want_type for frame_type, _ in self._bigdata_frames
            ):
                seen_types = sorted(
                    {f"{frame_type:02X}" for frame_type, _ in self._bigdata_frames}
                )
                LOGGER.debug(
                    "Colmi ring %s big-data read 0x%02X: frame(s) of "
                    "type(s) %s arrived first; still waiting for 0x%02X",
                    self._address,
                    want_type,
                    seen_types,
                    want_type,
                )
        if not got_first:
            # Same diagnostic treatment as the _command timeout: a silent
            # first frame waits are how the temperature/sleep poll group
            # burns its whole 6+1s budget, so make it visible. An empty
            # answer here is legitimate (unsupported metric, monitoring
            # off), so this stays a warning-level hint, not an error.
            arrived = self._rx_count - rx_before
            last_rx = (
                "none since link-up"
                if self._last_rx_at is None
                else f"{self._last_rx_hex} "
                f"({time.monotonic() - self._last_rx_at:.1f}s ago)"
            )
            LOGGER.warning(
                "Colmi ring %s sent no big-data reply to request"
                " 0x%02X within %.0fs (frames arrived during wait=%d,"
                " total frames=%d, last frame=%s). Either the ring does"
                " not support this channel, the metric is disabled,"
                " or the ring is asleep.",
                self._address,
                want_type,
                BIGDATA_FIRST_FRAME_S,
                arrived,
                self._rx_count,
                last_rx,
            )
            # No frame at all: an unsupported metric, or monitoring off.
            return []
        # Let the tail of the burst arrive. Frames come back-to-back, so a
        # short post-first drain collects a multi-day reply without
        # stalling a single-frame one.
        await asyncio.sleep(BIGDATA_DRAIN_S)
        # Only frames of the requested type, in arrival order.
        return [f for f in self._bigdata_frames if f[0] == want_type]

    async def get_temperature_log(
        self, days_ago: int = 0
    ) -> list[temperature.TemperatureLog]:
        """Read a day's skin-temperature history (big-data 0x25)."""
        frame = temperature.read_temperature_packet(days_ago)
        frames = await self._bigdata_request(frame, big_data.TYPE_TEMPERATURE)
        logs: list[temperature.TemperatureLog] = []
        for _type, payload in frames:
            logs.extend(temperature.parse_temperature_blocks(payload))
        return logs

    async def get_sleep_log(self, days_ago: int = 0) -> list[sleep.SleepSession]:
        """Read the recorded sleep sessions (big-data 0x27)."""
        frame = sleep.read_sleep_packet(days_ago)
        frames = await self._bigdata_request(frame, big_data.TYPE_SLEEP)
        sessions: list[sleep.SleepSession] = []
        for _type, payload in frames:
            sessions.extend(sleep.parse_sleep_sessions(payload))
        return sessions

    async def get_spo2_log(self, days_ago: int = 0) -> list[spo2.Spo2Log]:
        """Read a day's blood-oxygen history (big-data 0x2A)."""
        frame = spo2.read_spo2_packet(days_ago)
        frames = await self._bigdata_request(frame, big_data.TYPE_SPO2)
        logs: list[spo2.Spo2Log] = []
        for _type, payload in frames:
            LOGGER.debug(
                "Colmi ring %s SpO2 big-data reply payload (%d bytes): %s",
                self._address,
                len(payload),
                payload.hex(),
            )
            logs.extend(spo2.parse_spo2_blocks(payload))
        return logs

    async def get_steps(
        self, target: datetime, today: datetime | None = None
    ) -> list[steps.SportDetail] | steps.NoData:
        """Read the step/sport log for ``target`` (day offset from ring clock)."""
        if today is None:
            today = datetime.now(tz=UTC)
        if target.tzinfo != UTC:
            target = target.astimezone(tz=UTC)
        days = (today.date() - target.date()).days
        return await self._command(
            steps.read_steps_packet(days), steps.CMD_GET_STEP_SOMEDAY
        )

    async def set_time(self, ts: datetime) -> dict[str, Any] | None:
        """
        Sync the ring's clock; return the capability reply, if it answers.

        The clock write itself is fire-and-forget, but the firmware answers
        command 1 with a capability bitmap (``parse_set_time_packet``), so we
        collect that reply here rather than leave it on the wire. A ring that
        never answers yields ``None`` after a short wait, which keeps the
        poll's timing for firmwares that stay silent.
        """
        await self._send(set_time_mod.set_time_packet(ts))
        try:
            return await asyncio.wait_for(
                self._queues[set_time_mod.CMD_SET_TIME].get(),
                timeout=CAPABILITY_REPLY_TIMEOUT_S,
            )
        except TimeoutError:
            return None

    async def blink_twice(self) -> None:
        """Trigger the ring's blink-twice locate action (no reply expected)."""
        await self._send(blink_twice.BLINK_TWICE_PACKET)

    async def reboot(self) -> None:
        """Reboot the ring (no reply expected)."""
        await self._send(reboot.REBOOT_PACKET)

    async def get_hr_log_settings(self) -> hr_settings.HeartRateLogSettings:
        """Read the ring's heart-rate logging settings (enabled + interval)."""
        return await self._command(
            hr_settings.READ_HEART_RATE_LOG_SETTINGS_PACKET,
            hr_settings.CMD_HEART_RATE_LOG_SETTINGS,
        )

    async def set_hr_log_settings(
        self, settings: hr_settings.HeartRateLogSettings
    ) -> None:
        """Write the ring's heart-rate logging settings (no reply expected)."""
        await self._send(hr_settings.hr_log_settings_packet(settings))

    async def start_motion_stream(self, *, realtime: bool = False) -> None:
        """
        Ask the ring to start streaming accelerometer data.

        Two generations of firmware answer this. ``realtime=False`` (the
        default) enables the classic RAW mode on ``0xA1``; ``realtime=True``
        starts the timed raw stream on ``0x69`` instead, for the firmware
        that honours its stop there but latches on the RAW stop (see
        :mod:`colmi_codec.motion` for both layouts).
        """
        self.touch_motion()
        if realtime:
            start = motion.get_realtime_stream_start_packet(_REALTIME_STREAM_DURATION_S)
        else:
            start = motion.get_raw_start_packet()
        LOGGER.debug(
            "Colmi ring %s %s-stream start packet: %s",
            self._address,
            "timed-raw" if realtime else "RAW",
            start.hex(),
        )
        await self._send(start)

    async def stop_motion_stream(self, *, realtime: bool = False) -> None:
        """
        Ask the ring to stop streaming; errors are best-effort ignored.

        Called while tearing a session down, including after the link has
        already dropped, where the write would raise. ``realtime`` must
        match what :meth:`start_motion_stream` started: the two generations
        answer different stop frames, and neither reacts to the other's.

        On the RAW path (``realtime=False``) the stop frame alone is not
        enough on newer firmware (R10/R11/R12): the ``A1 02`` request is
        ignored and the sensor session - and its LEDs - latch on. The
        ``69 06 04`` frame (type 6, action stop) is the session-kill that
        the official app's teardown uses for the timed raw stream (verified
        on an R09, ring0 protocol research 2026-11-11), so it is sent after
        the RAW stop as well: a ring that honours either frame stops, and
        a ring that honours neither is no worse off than before.
        """
        stop = (
            motion.get_realtime_stream_stop_packet()
            if realtime
            else motion.get_raw_stop_packet()
        )
        try:
            await self._send(stop)
            if not realtime:
                # Belt-and-braces: the RAW stop alone latches on firmware
                # that ignores it; the type-6 session-kill shuts whatever
                # sensor session the RAW start opened, if it shares the
                # real-time session state machine.
                await self._send(motion.get_realtime_stream_stop_packet())
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Could not tell ring %s to stop streaming (already gone?)",
                self._address,
            )

    async def set_camera_gesture(self, enabled: bool) -> bool:
        """
        Toggle the ring's on-device camera-button (wave) detection.

        Best-effort: this is a write without response and the detection reports
        are notifications rather than a reply, so there is nothing to await
        beyond the write. Returns whether the write reached the ring.

        Only the Wave Detection session uses this. Camera mode does not coexist
        with RAW streaming, so it is deliberately not part of a motion session.
        """
        packet = (
            motion.get_camera_gesture_on_packet()
            if enabled
            else motion.get_camera_gesture_off_packet()
        )
        LOGGER.debug(
            "Colmi ring %s camera-gesture packet (%s): %s",
            self._address,
            "on" if enabled else "off",
            packet.hex(),
        )
        try:
            await self._send(packet)
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Could not set camera gesture %s on ring %s",
                "on" if enabled else "off",
                self._address,
            )
            return False
        return True

    # ------------------------------------------------------------------
    # R08 touch control (codec in colmi_codec/r08.py). Enabling it is an
    # ordinary Colmi UART command, but the reports it unlocks are Bluetooth HID
    # notifications on a characteristic that is *not* the UART TX one, so the
    # path needs three things the rest of this transport has never needed:
    # naming one of four same-UUID Report declarations, the HID handshake that
    # makes the ring accept a CCCD write at all, and a tap on the notification
    # callback above the 16-byte length filter (see ``touch_observer``).
    # ------------------------------------------------------------------

    async def _read_report_reference(
        self, char: BleakGATTCharacteristic
    ) -> bytes | None:
        """
        This Report characteristic's ``2908`` value, or None if it refused it.

        Refused is a real answer here and not a bug: on a measured R08 three of
        the four ``2a4d`` declarations answered the descriptor read and the one
        carrying touch answered *error 5, Insufficient authentication* - the
        same failure that makes a plain read of that characteristic fail, while
        notifications on it work perfectly well unencrypted.
        """
        assert self._client is not None
        descriptor = next(
            (desc for desc in char.descriptors if _is_sig_uuid(desc.uuid, "2908")),
            None,
        )
        if descriptor is None:
            return None
        try:
            return bytes(await self._client.read_gatt_descriptor(descriptor.handle))
        except (TimeoutError, BleakError, OSError):
            return None

    async def resolve_touch_report_char(self) -> BleakGATTCharacteristic:
        """
        Find the HID Report characteristic carrying touch, or raise.

        This ring publishes four characteristics under the ``2a4d`` Report UUID,
        and bleak's ``get_characteristic`` answers with whichever the stack
        enumerated first - so a listener addressed by UUID can subscribe to the
        (silent) Mouse Input declaration and conclude the ring reports nothing.
        The Report Reference descriptor is what names a declaration, holding
        ``<report ID> <report type>``; measured on an R08, touch is ID 4 type 1
        (Input) on handle 68.

        Because that read is auth-gated on the one declaration we want, an
        unreadable descriptor on a notify-capable ``2a4d`` keeps the candidate
        as a fallback rather than discarding it. Every candidate is logged with
        its descriptor outcome: this is the most fragile step in the feature, so
        a firmware revision that reorders handles has to be diagnosable from the
        log rather than inferred from silence.
        """
        if self._client is None:
            raise ColmiRingApiClientError("not connected")
        if self.dead.is_set():
            # A dead link reads every descriptor as refused, which below
            # would be reported as "refused on N declarations" instead of
            # the link problem it is.
            raise ColmiRingApiClientCommunicationError(
                f"Link to Colmi ring {self._address} is gone before the"
                " touch-report descriptor scan"
            )
        candidates = [
            char
            for service in self._client.services
            for char in service.characteristics
            if _is_sig_uuid(char.uuid, "2A4D") and "notify" in set(char.properties)
        ]
        # Descriptor-bearing declarations first: the touch declaration is
        # auth-gated and its 2908 read is the one that is expected to fail,
        # and putting it last lets the answerable declarations (including
        # the 04 01 touch declaration when the read succeeds) short-circuit
        # before it. A declaration with no descriptors cannot be the touch
        # one at all, so it is not worth a round-trip.
        candidates.sort(key=lambda char: not char.descriptors)
        refused: list[BleakGATTCharacteristic] = []
        for char in candidates:
            if self.dead.is_set():
                raise ColmiRingApiClientCommunicationError(
                    f"Link to Colmi ring {self._address} is gone during the"
                    " touch-report descriptor scan"
                )
            reference = await self._read_report_reference(char)
            LOGGER.debug(
                "Colmi ring %s touch-report candidate handle %d (%s): 2908=%s",
                self._address,
                char.handle,
                ", ".join(char.properties),
                reference.hex(" ") if reference else "(unreadable)",
            )
            if reference is None:
                # No descriptor at all and a refused read look the same from
                # here; only a declaration that has descriptors can be the
                # auth-gated touch one, so only those are kept as candidates.
                if char.descriptors:
                    refused.append(char)
                continue
            if (
                len(reference) >= 2
                and reference[0] == r08.TOUCH_REPORT_ID
                and reference[1] == r08.HID_REPORT_TYPE_INPUT
            ):
                return char
        # No declaration read as touch, so the auth-gated one refused today.
        # Exactly one refusal is the measured R08 signature (three declarations
        # answer, the touch one answers error 5); more than one means a second
        # declaration's read failed too, and *which* of them is touch becomes a
        # coin flip -- the first is just as likely the silent Mouse declaration,
        # which arms the CCCD on a report that never arrives. Only the
        # unambiguous case subscribes; the rest fails loudly.
        if len(refused) == 1:
            fallback = refused[0]
            LOGGER.info(
                "Colmi ring %s touch report chosen by fallback: handle %d"
                " (Report Reference unreadable, no declaration read %02X %02X)",
                self._address,
                fallback.handle,
                r08.TOUCH_REPORT_ID,
                r08.HID_REPORT_TYPE_INPUT,
            )
            return fallback
        if len(refused) > 1:
            msg = (
                f"Ring {self._address} refused the Report Reference read on"
                f" {len(refused)} notify-capable {HID_REPORT_CHAR_UUID}"
                " declarations, so the touch one cannot be identified without"
                " guessing at a silent report characteristic"
            )
            raise ColmiRingApiClientCommunicationError(msg)
        msg = (
            f"Ring {self._address} exposes no notify-capable"
            f" {HID_REPORT_CHAR_UUID} Report characteristic"
        )
        raise ColmiRingApiClientCommunicationError(msg)

    async def hid_touch_handshake(self) -> None:
        """
        Put the ring into Report protocol, so it will accept a CCCD write.

        Measured on an R08 as the sequence that starts touch reporting:
        ``2a4c = 01`` (Suspend) then ``2a4c = 00`` (Resume) to bounce the HID
        Control Point, then ``2a4e = 01`` to move the Boot Protocol Report
        Reference off Boot (its cold state) and onto Report protocol, which is
        what a HOGP host uses.

        It has to be redone on *every* connection, not just the first: the ring
        boots back to ``00``, and a reconnect that skips this is silent in a way
        that reads as "the feature is broken" instead of "the handshake was
        skipped". These writes go to HID characteristics by object, never to the
        UART ``_rx_char``, and the write style comes from the advertised
        properties because the two differ (``2a4c`` is write-without-response,
        ``2a4e`` is read/write).
        """
        if self._client is None:
            raise ColmiRingApiClientError("not connected")
        if self.dead.is_set():
            raise ColmiRingApiClientCommunicationError(
                f"Link to Colmi ring {self._address} is gone before the"
                " HID touch handshake"
            )
        control_point = self._client.services.get_characteristic(
            HID_CONTROL_POINT_CHAR_UUID
        )
        boot_protocol = self._client.services.get_characteristic(
            HID_BOOT_PROTOCOL_CHAR_UUID
        )
        if control_point is None or boot_protocol is None:
            msg = (
                f"Ring {self._address} does not expose the Bluetooth HID control"
                " characteristics that touch reporting needs"
            )
            raise ColmiRingApiClientCommunicationError(msg)
        sequence = (
            (control_point, bytearray([0x01])),  # Suspend
            (control_point, bytearray([0x00])),  # Resume / normal mode
        )
        for char, payload in sequence:
            props = set(char.properties)
            if "write" not in props and "write-without-response" not in props:
                msg = (
                    f"Ring {self._address} HID characteristic {char.uuid}"
                    f"#{char.handle} is not writable ({char.properties})"
                )
                raise ColmiRingApiClientCommunicationError(msg)
            await self._hid_write(control_point, payload)
            # Let the ring process one control-point write before the next:
            # back-to-back write-without-response frames can coalesce in
            # the controller buffer and drop the second one silently.
            await asyncio.sleep(HID_SETTLE_S)
        # The boot-protocol write is write-without-response, and a ring whose
        # HID subsystem has not finished coming up accepts it into the
        # controller's buffer and drops it silently - the CCCD write that
        # follows then arms a declaration that never delivers reports, and the
        # session runs armed-but-silent with the switch happily on. Read the
        # characteristic back (unlike the touch report's 2908, this read is
        # unauthenticated on a measured R08) and retry the write while it
        # still says Boot.
        await self._hid_write(boot_protocol, bytearray([0x01]))
        for attempt in range(HID_BOOT_RETRY_MAX + 1):
            await asyncio.sleep(HID_SETTLE_S)
            try:
                value = await self._client.read_gatt_char(boot_protocol)
            except (TimeoutError, BleakError, OSError) as err:
                # Cannot verify on this ring/firmware; keep the old behaviour
                # rather than failing a handshake that may well have landed.
                LOGGER.debug(
                    "Colmi ring %s boot-protocol read-back failed (%s);"
                    " trusting the write",
                    self._address,
                    err,
                )
                return
            if value and value[0] == 0x01:
                return
            if attempt >= HID_BOOT_RETRY_MAX:
                break
            LOGGER.info(
                "Colmi ring %s boot protocol still %s after handshake write;"
                " retrying (%d/%d)",
                self._address,
                value.hex(" ") if value else "(empty)",
                attempt + 1,
                HID_BOOT_RETRY_MAX,
            )
            await self._hid_write(boot_protocol, bytearray([0x01]))
        # The retries exhausted and the ring insists on Boot protocol. This
        # is exactly the armed-but-silent case the read-back exists to catch,
        # so fail the session open (a retryable communication error) instead
        # of subscribing to reports that cannot arrive.
        msg = (
            f"Ring {self._address} stayed in Boot protocol after"
            f" {HID_BOOT_RETRY_MAX + 1} boot-mode write(s); touch reports"
            " would be silently dropped"
        )
        raise ColmiRingApiClientCommunicationError(msg)

    async def _hid_write(
        self, char: BleakGATTCharacteristic, payload: bytearray
    ) -> None:
        """One write to an HID characteristic, mapped to the client error."""
        if self.dead.is_set():
            raise ColmiRingApiClientCommunicationError(
                f"Link to Colmi ring {self._address} is gone before the"
                f" HID write to {char.uuid}#{char.handle}"
            )
        assert self._client is not None
        props = set(char.properties)
        if "write" not in props and "write-without-response" not in props:
            msg = (
                f"Ring {self._address} HID characteristic {char.uuid}"
                f"#{char.handle} is not writable ({char.properties})"
            )
            raise ColmiRingApiClientCommunicationError(msg)
        try:
            await self._client.write_gatt_char(
                char, payload, response=_write_needs_response(char)
            )
        except (TimeoutError, BleakError, OSError) as err:
            raise ColmiRingApiClientCommunicationError(
                f"Ring {self._address} refused the HID touch handshake"
                f" ({char.uuid}#{char.handle} <- {payload.hex(' ')}): {err}"
            ) from err

    async def start_touch_notify(self, char: BleakGATTCharacteristic) -> None:
        """
        Subscribe to the touch report characteristic, reusing ``_handle_tx``.

        One notification callback for the whole link is deliberate. The ring has
        been observed multiplexing a 16-byte UART echo onto the report
        characteristic, so a callback that reasoned "this arrived on the HID
        characteristic, so it must be a report" would hand the session UART
        frames. A single dispatch point that re-tests the length is the only
        honest place for that check.

        Must run *after* :meth:`hid_touch_handshake`: measured on an R08 the ring
        rejects this CCCD write before the handshake and accepts it after, so a
        session that subscribes first hears nothing in exactly the way a session
        on firmware without touch does.

        Checks ``dead`` first so a link dropped between the handshake and this
        subscribe reports as a link-gone communication error (which the retry
        loop treats as a link problem) rather than as a bleak "refused ...
        Not connected" subscription failure.
        """
        if self.dead.is_set() or self._client is None:
            raise ColmiRingApiClientCommunicationError(
                f"Link to Colmi ring {self._address} is gone before the"
                " touch report subscription"
            )
        assert self._client is not None
        try:
            await self._client.start_notify(char, self._handle_tx)
        except (TimeoutError, BleakError, OSError) as err:
            raise ColmiRingApiClientCommunicationError(
                f"Ring {self._address} refused the touch report subscription"
                f" ({char.uuid}#{char.handle}): {err}"
            ) from err

    async def stop_touch_notify(self, char: BleakGATTCharacteristic) -> None:
        """Undo :meth:`start_touch_notify`; best-effort on a link already dying."""
        if self._client is None:
            return
        try:
            await self._client.stop_notify(char)
        except (TimeoutError, BleakError, OSError):
            LOGGER.debug(
                "Could not unsubscribe touch reports on ring %s (handle %d)",
                self._address,
                char.handle,
            )

    async def set_touch_control(
        self,
        enabled: bool,
        *,
        app_type: int = r08.TOUCH_APP_TYPE_MEDIA,
        sleep_minutes: int = r08.DEFAULT_TOUCH_SLEEP_MINUTES,
    ) -> str:
        """
        Turn the ring's touch input on or off, and say how that went.

        Returns ``"armed"``, ``"unwritten"``, ``"no-echo"`` or ``"disarmed"``
        rather than a bool, because the two ways enabling fails deserve to be
        told apart: ``"unwritten"`` means the frame never reached the ring, which
        is a link problem and worth another attempt, while ``"no-echo"`` means
        the ring took the frame and answered nothing, which is evidence that this
        firmware does not implement the command and will not be fixed by
        reconnecting.

        Enabling is confirmed by the ring echoing the frame it was sent - the
        only acknowledgement on offer, since the reports that follow are
        notifications on another characteristic and may not arrive for hours.
        The echo wait runs while the caller holds :meth:`SharedLink.gate`, which
        is what bounds its cost: on a ring that ignores the command, polls queue
        behind it for at most :data:`TOUCH_ECHO_TIMEOUT_S`.

        After the echo, a ``3B 02 02`` touchWake frame is sent too, mirroring
        R08-Access-Bridge's startup sequence. This is defensive only: touch
        demonstrably works on a measured R08 without it, and no evidence shows
        the wake frame changes anything. The suspicion behind it is that a
        ring already in touch mode but asleep (its surface idles off on its
        own schedule, independent of the sleep byte in the config frame)
        might stay asleep through a bare config re-send, so waking it
        explicitly on every arm can only help. The wake write is therefore
        best-effort: its failure is logged and never demotes an arm that
        already echoed.
        """
        packet = (
            r08.touch_config_packet(app_type, sleep_minutes)
            if enabled
            else r08.touch_off_packet()
        )
        LOGGER.debug(
            "Colmi ring %s touch-control packet (%s, appType %d, sleep %d min): %s",
            self._address,
            "on" if enabled else "off",
            app_type,
            sleep_minutes,
            packet.hex(" "),
        )
        if not enabled:
            # Teardown also runs after the link has dropped, where this write
            # would raise; a ring out of range has nothing to acknowledge.
            try:
                await self._send(packet)
            except ColmiRingApiClientError:
                LOGGER.debug(
                    "Could not tell ring %s to turn touch control off (already gone?)",
                    self._address,
                )
                return "unwritten"
            return "disarmed"

        echo = asyncio.Event()

        def on_reply(reply: bytearray) -> None:
            # Match the echo's payload, not just its command bytes: a late
            # echo of the previous disable/wake on this connection would
            # otherwise be read as "armed" for an enable never taken.
            if r08.touch_enable_echo_matches(reply, app_type, sleep_minutes):
                echo.set()

        self.add_listener(r08.CMD_TOUCH_CONTROL, on_reply)
        try:
            await self._send(packet)
            try:
                await asyncio.wait_for(echo.wait(), TOUCH_ECHO_TIMEOUT_S)
            except TimeoutError:
                return "no-echo"
            # Defensive wake (see the docstring): the config echo proves the
            # ring took the enable, not that its surface is awake. Never let
            # this demote the arm that just confirmed.
            await self._wake_touch_surface(app_type)
        except ColmiRingApiClientError:
            return "unwritten"
        finally:
            self.remove_listener(r08.CMD_TOUCH_CONTROL, on_reply)
        return "armed"

    async def _wake_touch_surface(self, app_type: int) -> None:
        """Send ``3B 02 02 <appType> 01``; best-effort, never raises."""
        wake = r08.touch_wake_packet(app_type)
        LOGGER.debug(
            "Colmi ring %s touch-wake packet (appType %d): %s",
            self._address,
            app_type,
            wake.hex(" "),
        )
        try:
            await self._send(wake)
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Could not wake touch surface on ring %s after arming"
                " (touch still works without it)",
                self._address,
            )

    async def poll_real_time_reading(
        self, reading_type: real_time.RealTimeReading
    ) -> list[int]:
        """
        Start an on-demand real-time measurement, collect samples, stop it.

        The ring streams repeated readings (e.g. SPO2 %) after a START packet;
        we gather a handful of non-zero samples then send STOP. Returns the
        collected samples (possibly empty if none were valid). Mirrors the
        upstream driver's poll loop, except that the wait for samples is
        bounded by time as well as by timeouts, so the STOP below is always
        reached and the loop can never hang on a ring that streams only zeros.
        """
        queue = self._queues[real_time.CMD_START_REAL_TIME]
        # Drop any stale samples from a previous measurement.
        while not queue.empty():
            queue.get_nowait()

        start_packet = real_time.get_start_packet(reading_type)
        await self._send(start_packet)

        valid: list[int] = []
        empty_waits = 0
        # Wall-clock start so the ending summary can say how long the ring
        # really took; Access Bridge lets HRV run ~80 s, past our first-sample
        # stall deadline.
        started_at = time.monotonic()
        # A zero reply means "measuring, no value yet": the ring is alive, so
        # zeros do not count toward the timeout cap - but they must not keep
        # the loop alive forever either. Upstream reset its timeout counter on
        # any packet, which let a firmware that answers a real-time HRV
        # request with permanent zeros (measured on an R02, whose firmware
        # lacks HRV) spin this loop forever: no STOP sent, the sensor light
        # blinking on the finger, the shared link held, and the button's
        # finally block never clearing the ring's busy flag. The stall
        # deadline re-arms on every usable sample, so a supported reading may
        # take its time warming up (or pause mid-stream) without being cut
        # off, while a perpetual-zero firmware gives up in ~a minute - except
        # for HRV, which gets the longer per-kind deadline above because the
        # R08's QRing firmware streams zeros for the whole ~80 s measurement
        # and reports the value only in the 0x6A stop reply.
        first_sample_s = REALTIME_FIRST_SAMPLE_S_BY_KIND.get(
            reading_type, REALTIME_FIRST_SAMPLE_S
        )
        needed = REALTIME_SAMPLES_NEEDED_BY_KIND.get(
            reading_type, REALTIME_SAMPLES_NEEDED_DEFAULT
        )
        stalled_deadline = time.monotonic() + first_sample_s
        while len(valid) < needed and empty_waits < REALTIME_EMPTY_WAITS_MAX:
            remaining = stalled_deadline - time.monotonic()
            if remaining <= 0:
                break
            # On a shared link the connection can drop mid-measurement; noticing
            # it here beats timing out a few more times on a queue nothing will
            # ever feed again.
            if self.dead.is_set():
                raise ColmiRingApiClientCommunicationError(
                    f"Link to Colmi ring {self._address} dropped during"
                    f" real-time {reading_type.name} measurement"
                )
            try:
                data: (
                    real_time.Reading | real_time.ReadingError
                ) = await asyncio.wait_for(
                    queue.get(), timeout=min(REPLY_TIMEOUT, remaining)
                )
            except TimeoutError:
                empty_waits += 1
                continue
            if isinstance(data, real_time.ReadingError):
                await self._send(real_time.get_stop_packet(reading_type))
                raise ColmiRingApiClientError(
                    f"Ring returned error code {data.code} for real-time "
                    f"reading {reading_type.name}"
                )
            # A progress frame's kind should match what we asked for; a mismatch
            # means a stale frame from some other exchange - ignore it rather
            # than mixing it into this measurement's samples.
            if data.kind != reading_type:
                continue
            if data.value == 0:
                # Alive but not yet measured: clears the timeout streak (the
                # ring answered) without extending the stall deadline.
                empty_waits = 0
                continue
            valid.append(data.value)
            empty_waits = 0
            stalled_deadline = time.monotonic() + first_sample_s

        reason = (
            "collected"
            if len(valid) >= needed
            else "reply-timeout cap"
            if empty_waits >= REALTIME_EMPTY_WAITS_MAX
            else "first-sample stall deadline"
        )

        # Send STOP, and when the stream produced nothing, read its reply too:
        # on most rings the STOP reply is a bare acknowledgement, but
        # R08-Access-Bridge field-tested that the R08's QRing firmware
        # returns the *final* measurement only there - the sole place its HRV
        # value ever appears (confirmed on the user's ring: 120 zero progress
        # frames, then a `6a 0a ...` reply discarded as an unexpected packet).
        stop_value = await self._send_stop_and_read_final_value(
            reading_type, listen=not valid
        )
        if stop_value is not None:
            valid.append(stop_value)

        # One line per measurement at DEBUG: how long it ran, why the stream
        # ended, and what the 0x6A stop reply carried. A measurement that ends
        # with nothing usable already raises its own WARNING at the button.
        LOGGER.debug(
            "Colmi ring %s real-time %s measurement ending after %.1fs"
            " (%s): %d stream samples, %d empty waits, stop reply value %s",
            self._address,
            reading_type.name,
            time.monotonic() - started_at,
            reason,
            len(valid) - (1 if stop_value is not None else 0),
            empty_waits,
            stop_value,
        )
        return valid

    async def _send_stop_and_read_final_value(
        self, reading_type: real_time.RealTimeReading, *, listen: bool
    ) -> int | None:
        """
        End a real-time measurement; return the value its STOP reply carries.

        Sends the STOP frame and awaits its reply on the 0x6A queue - fully
        when ``listen`` (the stream produced nothing and the reply is the
        last place a value can come from: R08-Access-Bridge field-tested
        that the R08's QRing firmware reports the *final* measurement only
        here, as ``[0x6A, kind, value, error]``, see
        ``real_time.parse_stop_reading``), and only briefly otherwise, to
        consume the bare ack rather than let it surface as an "unexpected
        packet" once this transaction's handlers are gone. A missing, zero,
        or unknown-kind reply means "no value": ``None``.
        """
        stop_queue = self._queues[real_time.CMD_STOP_REAL_TIME]
        # Drain before sending so what we (might) read is this STOP's reply.
        while not stop_queue.empty():
            stop_queue.get_nowait()
        await self._send(real_time.get_stop_packet(reading_type))
        try:
            data: (
                real_time.Reading | real_time.ReadingError | None
            ) = await asyncio.wait_for(
                stop_queue.get(),
                timeout=(
                    REALTIME_STOP_REPLY_TIMEOUT_S
                    if listen
                    else REALTIME_STOP_ACK_DRAIN_S
                ),
            )
        except TimeoutError:
            return None
        if isinstance(data, real_time.ReadingError):
            if listen:
                raise ColmiRingApiClientError(
                    f"Ring returned error code {data.code} when stopping"
                    f" real-time reading {reading_type.name}"
                )
            # Samples are already in hand: an ack-level error code must not
            # throw a finished measurement away.
            return None
        if not listen:
            return None
        if isinstance(data, real_time.Reading) and data.value != 0:
            return data.value
        return None


class SharedLink:
    """
    The one GATT link to a ring, shared by every caller in this client.

    The firmware serves a single central, but that is a constraint on the
    *connection*, not on the callers: command replies correlate by command
    byte only, so what actually has to be serialised is one command exchange
    at a time. This class owns that:

    - **Lazy persistence** - the connection is opened on demand by the first
      user and closed after the last one leaves (:data:`LINK_IDLE_DISCONNECT_S`
      for automated traffic, :data:`USER_LINK_IDLE_DISCONNECT_S` while a
      human-initiated transaction is still within its warm window), so
      overlapping callers reuse one link while an idle ring costs
      no battery.
    - **Transactions** (:meth:`acquire`) - take the transaction lock, install
      fresh command handlers on the connection, run one logical exchange (a
      poll, a button measurement, a settings write). Callers wait only behind
      another *exchange*, never a whole session.
    - **Exclusive leases** (:meth:`hold` with ``exclusive=True``) - the RAW
      motion stream owns the accelerometer and the ring's attention outright;
      it parks the transaction lock for its life so transactions refuse fast
      instead of queueing behind an open-ended session.
    - **Shared leases** (:meth:`hold` with ``exclusive=False``) - the wave
      listener just needs the connection to stay up so notifications reach
      us; transactions keep interleaving around it, and the lease's own
      arm/disarm writes go through :meth:`gate` so they too are single
      exchanges rather than an unruly send.

    Reconnect supervision deliberately lives *outside* this class (in the
    session retry loop): a link that dies is simply discarded by the next
    :meth:`_ensure_connected`, and whoever was using it fails with a plain
    communication error.
    """

    # Same rationale as the old single-link lock: poll ``locked()`` instead of
    # cancelling a queued acquire, because cancelling an acquire can leave the
    # lock held forever.
    _LOCK_POLL_S = 0.25

    def __init__(  # noqa: PLR0913 - one bundle of per-connection callbacks
        self,
        hass: HomeAssistant,
        address: str,
        on_seen: Callable[[], None] | None = None,
        *,
        on_battery: Callable[[battery.BatteryInfo], None] | None = None,
        on_activity: Callable[[notifications.ActivityInfo], None] | None = None,
        on_new_data: Callable[[str], None] | None = None,
        on_busy: Callable[[bool], None] | None = None,
    ) -> None:
        self._hass = hass
        self._address = address
        # Forwarded to every connection this link opens, so each inbound
        # notification can feed the coordinator's last-seen tracker.
        self._on_seen = on_seen
        # Likewise forwarded: the ring pushes its notifications (battery,
        # live activity, new-data doorbells) on its own, so the callbacks
        # must outlive any one transaction.
        self._on_battery = on_battery
        self._on_activity = on_activity
        self._on_new_data = on_new_data
        self._conn: _RingConnection | None = None
        # Guards connect/disconnect/idle-disconnect so two callers never open
        # two links to a one-central ring.
        self._connect_lock = asyncio.Lock()
        # One command exchange at a time (held for a whole lease when that
        # lease is exclusive).
        self._tx_lock = asyncio.Lock()
        # Purpose of whoever currently holds _tx_lock, for busy-error messages.
        # conn.purpose gets overwritten by each new caller; this records the
        # *lock holder* so "busy with X" names the actual blocker.
        self._tx_holder: str = ""
        # Number of exchanges (acquire/gate) currently in flight, counting
        # their lock-wait: >0 means the integration is mid-transaction with
        # the ring, including the time spent waiting for a reply or echo.
        # Together with the exclusive flag this drives the ``busy`` property
        # behind the "Busy" binary sensor; ``on_busy`` announces each flip.
        self._tx_active = 0
        self._on_busy = on_busy
        # Set when a user-priority transaction (button press, settings write)
        # is waiting for the lock. The poll checks this between groups and
        # yields (skips remaining groups) so the user transaction lands fast.
        self._user_waiting = False
        self._users = 0
        self._exclusive = False
        self._idle_handle: asyncio.TimerHandle | None = None
        # Timestamp of the most recent human-initiated transaction (see
        # USER_PURPOSES), monotonic. _maybe_idle() arms the long idle window
        # while that is recent, so a burst of human actions keeps the link
        # warm; it decays on its own, so an unattended ring falls back to the
        # short window without needing an explicit reset.
        self._last_user_at: float = 0.0
        # Cumulative seconds spent waiting for the tx lock inside acquire()
        # across this link's life. The poll's per-group timings include this
        # wait, so without it a group showing "20s" cannot be told apart
        # from "commands timing out" vs "waiting for a doorbell poll or
        # button transaction to finish".
        self._lock_wait_total_s = 0.0
        self._lock_waits = 0
        self._lock_wait_max_s = 0.0

    @property
    def exclusive(self) -> bool:
        """True while an exclusive lease (the RAW stream) owns the link."""
        return self._exclusive

    @property
    def busy(self) -> bool:
        """
        True while the integration is transacting with the ring.

        Covers every exchange in flight (its lock wait *and* its reply wait),
        plus exclusive leases, which keep the ring's attention outright for
        their whole life. Merely having the link open is not busy: an idle
        warm connection reads False.
        """
        return self._exclusive or self._tx_active > 0

    def _note_tx(self, delta: int) -> None:
        """Track an exchange starting (+1) or finishing (-1); announce flips."""
        before = self._tx_active
        self._tx_active = max(0, self._tx_active + delta)
        if (before > 0) != (self._tx_active > 0):
            self._notify_busy()

    def _set_exclusive(self, value: bool) -> None:
        """Claim/release the exclusive lease; announce the busy flip."""
        if self._exclusive == value:
            return
        self._exclusive = value
        self._notify_busy()

    def _notify_busy(self) -> None:
        if self._on_busy is not None:
            self._on_busy(self.busy)

    @property
    def connected(self) -> bool:
        """True while a live GATT link to the ring is open."""
        conn = self._conn
        return conn is not None and not conn.dead.is_set()

    @property
    def user_waiting(self) -> bool:
        """
        True while a human-initiated transaction is queued for the tx lock.

        The poll reads this at its group boundaries (see async_get_data) and
        skips the remaining slow history groups when set, so a button press or
        settings write lands after at most the group already in flight instead
        of competing with a poll that keeps running. Set by acquire()/gate()
        when a USER_PURPOSES transaction starts, cleared when it finishes.
        """
        return self._user_waiting

    def lock_wait_stats(self) -> tuple[int, float, float]:
        """(count, total, longest) seconds spent waiting for the tx lock."""
        return self._lock_waits, self._lock_wait_total_s, self._lock_wait_max_s

    async def _ensure_connected(self, purpose: str) -> _RingConnection:
        """Return a live connection, opening one if needed; never two at once."""
        async with self._connect_lock:
            conn = self._conn
            if conn is not None and conn.dead.is_set():
                # A lease that is still unwinding keeps its own dead object;
                # everyone else gets a fresh link from here on.
                self._conn = None
                await conn.close()
                conn = None
            if conn is None:
                conn = _RingConnection(
                    self._hass,
                    self._address,
                    self._on_seen,
                    on_battery=self._on_battery,
                    on_activity=self._on_activity,
                    on_new_data=self._on_new_data,
                )
                await conn.connect()
                self._conn = conn
            conn.purpose = purpose
            return conn

    def _busy(self, purpose: str, holder: str) -> ColmiRingApiClientBusyError:
        # Name the actual lock holder when we know it, so the error tells the
        # user what blocked them (e.g. "blink transaction was blocked by a
        # pending poll transaction") instead of the vague "another transaction".
        if self._tx_holder and holder == "another transaction":
            return ColmiRingApiClientBusyError(
                f"Ring {self._address} {purpose} transaction was blocked by a"
                f" pending {self._tx_holder} transaction"
            )
        return ColmiRingApiClientBusyError(
            f"Ring {self._address} {purpose} transaction was blocked by {holder}"
        )

    @asynccontextmanager
    async def acquire(
        self, purpose: str, wait_s: float
    ) -> AsyncIterator[_RingConnection]:
        """
        One serialised command exchange on the shared link.

        The connection is (re)opened outside the wait budget, mirroring the
        old lock-then-connect ordering: connect time is the caller's own cost,
        not contention with another caller.
        """
        self._cancel_idle()
        try:
            conn = await self._ensure_connected(purpose)
            # Counted as a user the moment the link is in hand - with no await
            # between - so an idle disconnect that was already scheduled can
            # never close the connection out from under a caller who just
            # resolved it (the disconnect double-checks the count under the
            # connect lock).
            self._users += 1
        except BaseException:
            self._maybe_idle()
            raise
        # Counted from before the lock wait: "in transaction" includes the
        # time queued behind another exchange (see the busy binary sensor).
        self._note_tx(1)
        have_tx = False
        # User-priority transactions (button presses, settings writes) set
        # this flag so the poll yields between groups instead of running all
        # five back-to-back and making the user wait 10-20s.
        is_user = purpose in USER_PURPOSES
        if is_user:
            self._user_waiting = True
        _wait_start = time.monotonic()
        try:
            self._note_lock_wait(time.monotonic() - _wait_start)
            conn = await self._async_claim_tx(purpose, conn, wait_s)
            have_tx = True
            conn.purpose = purpose
            conn.begin_transaction()
            yield conn
        finally:
            # Count only the lock-acquisition part (not the yielded body):
            # re-snapshot, zero out, and let the finally below record it, so
            # a slow transaction body is never charged as lock wait.
            _held = time.monotonic()
            self._note_lock_wait(_held - _wait_start)
            if is_user:
                self._user_waiting = False
                # Stamp on completion, not start: the warm window is meant to
                # run USER_LINK_IDLE_DISCONNECT_S from when the human's action
                # is *done*, so a slow ~10s command does not eat into its own
                # 60s of post-action warmth. _maybe_idle() below reads this.
                self._last_user_at = _held
            self._users -= 1
            if have_tx:
                conn.end_transaction()
                self._tx_holder = ""
                self._tx_lock.release()
            self._note_tx(-1)
            self._maybe_idle()

    def _note_lock_wait(self, waited: float) -> None:
        """Record a lock-wait sample, ignoring sub-50ms zero-contention waits."""
        if waited > 0.05:
            self._lock_wait_total_s += waited
            self._lock_waits += 1
            self._lock_wait_max_s = max(self._lock_wait_max_s, waited)

    async def _async_claim_tx(
        self, purpose: str, conn: _RingConnection, wait_s: float
    ) -> _RingConnection:
        """
        Take the transaction lock for one exchange, within a wait budget.

        Returns the (possibly refreshed) connection with the lock held. Raises
        a busy error against the current holder when the budget runs out, or
        when an exclusive lease claimed the link between the loop check and
        the acquire (it only waits on the tx lock, not on this check).
        """
        deadline = time.monotonic() + wait_s
        while True:
            if conn.dead.is_set():
                # The link died (or an idle disconnect raced us) between the
                # connect in acquire() and this iteration: get a fresh one,
                # still within the same wait budget.
                conn = await self._ensure_connected(purpose)
            if not self._exclusive and not self._tx_lock.locked():
                await self._tx_lock.acquire()
                self._tx_holder = purpose
                if self._exclusive:
                    self._tx_holder = ""
                    self._tx_lock.release()
                    raise self._busy(purpose, "an exclusive session")
                if conn.dead.is_set():
                    # The link died while the lock was being claimed; the
                    # fresh connection is taken on the next loop iteration,
                    # still within the same wait budget.
                    self._tx_holder = ""
                    self._tx_lock.release()
                    continue
                return conn
            if time.monotonic() >= deadline:
                holder = (
                    "an exclusive session" if self._exclusive else "another transaction"
                )
                raise self._busy(purpose, holder)
            await asyncio.sleep(self._LOCK_POLL_S)

    @asynccontextmanager
    async def hold(
        self, purpose: str, *, exclusive: bool, wait_s: float
    ) -> AsyncIterator[_RingConnection]:
        """
        Hold the shared link open for a long-lived session.

        An exclusive lease sets the refusal flag *before* claiming the
        transaction lock, so no new transaction can start behind it while it
        waits for the one exchange already in flight to finish (bounded by the
        command timeouts, comfortably inside :data:`STREAM_LOCK_WAIT_S`).

        A shared lease never touches the transaction lock at all: the wave
        listener coexists with polling, and its own writes go through
        :meth:`gate`. ``wait_s`` is then nominally unused, but it names the
        same promise as the exclusive case: this session does not fail just
        because a poll was mid-exchange when the switch flipped.
        """
        self._cancel_idle()
        try:
            conn = await self._ensure_connected(purpose)
        except BaseException:
            self._maybe_idle()
            raise
        if exclusive:
            self._set_exclusive(True)
            timed_out = False
            try:
                deadline = time.monotonic() + wait_s
                while self._tx_lock.locked():
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    await asyncio.sleep(self._LOCK_POLL_S)
                if not timed_out:
                    await self._tx_lock.acquire()
                    self._tx_holder = purpose
            except BaseException:
                self._set_exclusive(False)
                self._maybe_idle()
                raise
            if timed_out:
                # Same unwind as the BaseException arm above: the original
                # raise sat inside the try, so release the claim before
                # failing the caller.
                self._set_exclusive(False)
                self._maybe_idle()
                raise self._busy(purpose, "another transaction")
        self._users += 1
        conn.purpose = purpose
        try:
            yield conn
        finally:
            self._users -= 1
            if exclusive:
                self._tx_holder = ""
                self._tx_lock.release()
                self._set_exclusive(False)
            self._maybe_idle()

    @asynccontextmanager
    async def gate(
        self, purpose: str = "session io", wait_s: float = 30.0
    ) -> AsyncIterator[_RingConnection]:
        """
        One locked write from inside a shared lease (wave arm/disarm).

        A lease cannot simply ``_send`` whenever it likes: that write would
        interleave with a transaction's packets mid-exchange, and the ring
        correlates replies by command byte alone. Taking the transaction lock
        makes the lease's own traffic just another well-behaved exchange, and
        the modest budget keeps a stuck transaction visible rather than
        silently blocking the session's teardown.
        """
        # A gate write is a user-triggered action (wave/touch arm/disarm):
        # flag it as waiting so an in-flight poll yields at its next group
        # boundary instead of running all five back-to-back. Stamp the warm
        # window on completion (like acquire()) so the burst of arm/disarm
        # writes reuses one link instead of falling to the short idle tier.
        self._note_tx(1)
        self._user_waiting = True
        try:
            deadline = time.monotonic() + wait_s
            while True:
                conn = self._conn
                if conn is None or conn.dead.is_set():
                    raise ColmiRingApiClientCommunicationError(
                        f"Link to Colmi ring {self._address} is gone"
                        f" (this one is a {purpose})"
                    )
                if not self._exclusive and not self._tx_lock.locked():
                    await self._tx_lock.acquire()
                    self._tx_holder = purpose
                    break
                if time.monotonic() >= deadline:
                    holder = (
                        "an exclusive session"
                        if self._exclusive
                        else "another transaction"
                    )
                    raise self._busy(purpose, holder)
                await asyncio.sleep(self._LOCK_POLL_S)
            # The check at the top of the loop was made before waiting for
            # the lock; a peer drop in between would hand the gate a
            # connection that is already dead.
            if conn.dead.is_set():
                self._tx_holder = ""
                self._tx_lock.release()
                raise ColmiRingApiClientCommunicationError(
                    f"Link to Colmi ring {self._address} is gone"
                    f" (this one is a {purpose})"
                )
            if self._exclusive:
                self._tx_holder = ""
                self._tx_lock.release()
                raise self._busy(purpose, "an exclusive session")
            conn.purpose = purpose
            try:
                yield conn
            finally:
                self._tx_holder = ""
                self._tx_lock.release()
        finally:
            self._note_tx(-1)
            self._user_waiting = False
            # Stamp on completion, like acquire(): the warm idle window runs
            # USER_LINK_IDLE_DISCONNECT_S from when the arm/disarm write is
            # done, so a burst of them reuses one link (see _maybe_idle).
            self._last_user_at = time.monotonic()

    def _cancel_idle(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _maybe_idle(self) -> None:
        """
        Arm the idle disconnect if this was the last user of the link.

        Two tiers, each measured from the *completion* of the last message of
        that kind: a human-initiated transaction (button press, settings
        write, on-demand reading) keeps the link open USER_LINK_IDLE_DISCONNECT_S
        from when it finished, so a burst of them reuses one connection instead
        of paying the ~10s reconnect each time; automated traffic (polls) gets
        the short LINK_IDLE_DISCONNECT_S, since scheduled traffic tolerates a
        gap and an unattended ring should not be held connected. The human
        window is stamped on completion (see acquire()), so a slow ~10s command
        does not eat into its own post-action warmth. The longer window wins
        only while it is the more recent activity, so a poll that follows a
        human action still rests the link on the short schedule once the
        human's window has elapsed.
        """
        if self._users or self._conn is None or self._idle_handle is not None:
            return
        now = time.monotonic()
        # A human action just completed: stay warm for the full
        # USER_LINK_IDLE_DISCONNECT_S from now. Once that has elapsed (or if
        # the last activity was a poll), fall back to the short automated tier.
        user_remaining = USER_LINK_IDLE_DISCONNECT_S - (now - self._last_user_at)
        delay = user_remaining if user_remaining > 0 else LINK_IDLE_DISCONNECT_S
        self._idle_handle = self._hass.loop.call_later(delay, self._async_idle_expired)

    def _async_idle_expired(self) -> None:
        self._idle_handle = None
        if self._users == 0:
            # call_later cannot await; the disconnect itself double-checks the
            # user count under the connect lock.
            self._hass.async_create_task(self._idle_disconnect())

    async def _idle_disconnect(self) -> None:
        async with self._connect_lock:
            if self._users or self._conn is None:
                return
            conn, self._conn = self._conn, None
            await conn.close()

    async def close(self) -> None:
        """Tear the link down now (entry unload/reload)."""
        self._cancel_idle()
        async with self._connect_lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            await conn.close()


class _StreamTally:
    """
    Counts notifications seen by one stream session, by command byte.

    Deliberately tiny and allocation-light: it runs inside the BLE
    notification callback, on every packet of a stream that may run at tens of
    Hz. Its whole purpose is one log line at session close, answering the only
    question that matters when no accelerometer sensor ever updates: did the
    ring send *nothing*, or did it send on a command byte we do not listen to?
    """

    def __init__(self) -> None:
        self.count = 0
        self._by_type: Counter[str] = Counter()

    def add(self, packet: bytearray) -> None:
        """Record one 16-byte notification."""
        self.count += 1
        self._by_type[f"0x{packet[0]:02X}/{packet[1] if len(packet) > 1 else 0}"] += 1

    def saw(self, cmd: int, sub: int) -> bool:
        """Whether a packet with this command byte and subtype arrived."""
        return f"0x{cmd:02X}/{sub}" in self._by_type

    def count_for(self, cmd: int) -> int:
        """How many notifications carried command byte ``cmd``."""
        prefix = f"0x{cmd:02X}/"
        return sum(
            num for name, num in self._by_type.items() if name.startswith(prefix)
        )

    def describe(self) -> str:
        """Human-readable summary, most frequent type first."""
        return (
            ", ".join(f"{name} x{num}" for name, num in self._by_type.most_common(5))
            or "none"
        )


class _TouchCounts:
    """
    What one touch session was told about, in terms a log line can use.

    :class:`_StreamTally` keys everything by UART command byte, which is the
    right question for a stream; for touch the questions are different - how
    many HID reports arrived, and how many were the *all-zero release* report
    that follows every press rather than a press itself. Runs inside the
    notification callback, so like the tally it only counts.
    """

    def __init__(self) -> None:
        self.reports = 0
        self.releases = 0
        self.events = 0
        self.gestures: Counter[str] = Counter()
        self.unknown_usages: Counter[int] = Counter()

    def add(self, packet: bytearray) -> None:
        """Record one notification of any length; report only what is a report."""
        report = r08.parse_touch_report(packet)
        if report is None:
            # Either not a report at all, or the release that follows every
            # press. Distinguishing the two needs the length, since a UART frame
            # is not a release, just something else arriving on the same link.
            if len(packet) == r08.TOUCH_REPORT_LEN:
                self.releases += 1
            return
        self.reports += 1
        self.events += 1
        for gesture in report.gestures:
            self.gestures[gesture] += 1
        # Bits the usage table does not name. The table covers 0.0..0.18, so a
        # set bit above that is a field the Report Map declares and we do not
        # model: the ring pressed something we cannot even name. Logged rather
        # than guessed at, because a misnamed gesture is worse than an unknown
        # one - and this counter is how that gap surfaces at all.
        unknown = report.raw >> len(r08.TOUCH_USAGE_BITS)
        bit = len(r08.TOUCH_USAGE_BITS)
        while unknown:
            if unknown & 1:
                self.unknown_usages[bit] += 1
            unknown >>= 1
            bit += 1

    def describe(self) -> str:
        """Human-readable summary of the gestures seen, most frequent first."""
        return (
            ", ".join(f"{name} x{num}" for name, num in self.gestures.most_common(5))
            or "none"
        )


class _LinkSession:
    """
    One open connection to the ring that its holder may end early.

    Handed out by the session loops in :class:`ColmiRingApiClient`. The holder
    ends it with :meth:`request_stop` (the auto-off timers do this); the
    transport ends it itself if the link drops, or - where that is meaningful -
    if the data stops arriving.
    """

    def __init__(self, conn: _RingConnection) -> None:
        self.conn = conn
        # When *this session* began, not when the link came up: the shared link
        # outlives individual sessions, and the retry loop's stability check is
        # about the session. Measuring it against the link's age would let a
        # lease onto an already-live link look trivially "stable" and reset the
        # retry budget forever on a fault that dies in milliseconds.
        self.started_at = time.monotonic()
        self._stopped = asyncio.Event()
        self.reason: str | None = None

    def request_stop(self, reason: str) -> None:
        """Ask the session to close; the first reason wins."""
        if self.reason is None:
            self.reason = reason
        self._stopped.set()

    async def wait_stopped(self) -> str | None:
        """Block until the session is over, returning the closing reason."""
        await self._stopped.wait()
        return self.reason


class MotionSession(_LinkSession):
    """
    A live RAW-motion session: one open connection with the stream on.

    Ends by itself if the stream goes silent, since a stream that reports
    nothing is not a working stream.
    """


class WaveSession(_LinkSession):
    """
    A live on-device wave session: one connection with camera mode armed.

    Silence is the normal state here - the ring reports one packet per wave and
    nothing in between - so this kind of session is never closed for lack of
    traffic, only for a dropped link.
    """


class TouchSession(_LinkSession):
    """
    A live touch session: one connection with the HID report subscribed.

    Silence is normal here too, and for longer: between gestures there is
    nothing, possibly for hours, so this kind of session is never closed for
    lack of traffic.

    It carries the report characteristic it subscribed to because that handle is
    resolved at session open (see
    :meth:`_RingConnection.resolve_touch_report_char`) and must be the same one
    unsubscribed on the way out: addressing by UUID would name whichever
    declaration the stack finds first, which is how a teardown leaves the wrong
    report live on the ring.
    """

    def __init__(
        self, conn: _RingConnection, report_char: BleakGATTCharacteristic
    ) -> None:
        super().__init__(conn)
        self.report_char = report_char


# Any kind of session, so the shared retry loop can be typed against all of them.
_SessionT = TypeVar("_SessionT", bound=_LinkSession)


@dataclass(frozen=True)
class _SessionKind[SessionT: _LinkSession]:
    """
    How one kind of long-lived session is opened, and when to reopen it.

    The motion stream, the wave listener and the touch listener hold the ring's
    link in the same way and want the same retry behaviour; what differs is the
    opening ritual and which closing reasons are worth a reconnect, so those
    three things travel together instead of as loose parameters.
    """

    #: What this kind of session is called in log lines.
    label: str
    #: Returns the context manager that holds the session open.
    opener: Callable[
        [Callable[[bytearray], None]],
        AbstractAsyncContextManager[SessionT],
    ]
    #: Closing reasons that mean "reconnect and try again"; anything else (a
    #: user turning the switch off, a ring that refuses the enable) ends the loop.
    retry_reasons: tuple[str, ...]


@dataclass(slots=True)
class _DaySeries:
    """
    The per-poll backfill time series, passed through the previous-day merge.

    Carried as one object so ``_async_extend_previous_day`` can extend all
    three metrics without tripping the argument-count lint: hr is
    (timestamp, bpm), sport_bins is (timestamp, steps, meters, kcal), hrv is
    (timestamp, ms).
    """

    hr: list[tuple[datetime, int]]
    sport_bins: list[tuple[datetime, int, int, float]]
    hrv: list[tuple[datetime, int]]


class ColmiRingApiClient:
    """High level client for a Colmi ring, using HA-managed BLE connections."""

    def __init__(  # noqa: PLR0913 - one bundle of per-connection callbacks
        self,
        hass: HomeAssistant,
        ring_address: str,
        model_name: str | None = None,
        on_seen: Callable[[], None] | None = None,
        *,
        on_battery: Callable[[battery.BatteryInfo], None] | None = None,
        on_activity: Callable[[notifications.ActivityInfo], None] | None = None,
        on_new_data: Callable[[str], None] | None = None,
        supports_realtime_motion: bool = False,
        pipeline_poll: bool = False,
        on_busy: Callable[[bool], None] | None = None,
    ) -> None:
        """
        Store the HA instance and ring address (no connection yet).

        ``on_seen`` reaches every inbound notification (see
        :class:`_RingConnection`); the setup passes the coordinator's
        throttled last-seen tracker. ``on_battery``, ``on_activity`` and
        ``on_new_data`` receive the three kinds of push on the ring's 0x73
        notification channel (see :mod:`colmi_codec.notifications`), so the
        coordinator can refresh the battery and activity entities between
        polls and poll once when a new-data doorbell announces fresh
        heart-rate or SpO2 samples. ``supports_realtime_motion`` says this
        ring's model streams motion through 0x69 rather than 0xA1 (see
        :func:`const.supports_realtime_motion_stream`); the caller decides
        it from the ring's model name, because the client never sees the
        config entry.
        """
        self._hass = hass
        self._ring_address = ring_address
        # Which of the two stream generations every motion session uses.
        # Fixed per client: the capability is a property of the model, so it
        # cannot change while the entry is set up.
        self._motion_stream_realtime = supports_realtime_motion
        # R10/R11/R12 wedge hack: these rings accept the A1 04 04 RAW start
        # and stream accelerometer data, but stopping the stream (via A1 02
        # or 69 06 04) bricks the ring. For these models, skip the stop
        # frames entirely and reboot immediately. See needs_reboot_on_motion_stop.
        self._needs_reboot_on_stop = needs_reboot_on_motion_stop(model_name)
        # Experiment (per-entry option): send each poll group's commands as a
        # burst and await the replies together, instead of one serial
        # request/reply per command. See _RingConnection.pipeline_commands.
        self._pipeline_poll = pipeline_poll
        # Every session to this ring goes through here. The firmware serves one
        # central, so this client keeps one shared connection and serialises
        # command exchanges on it (see :class:`SharedLink`); long-lived
        # sessions hold it as a lease instead of owning it outright.
        self._link = SharedLink(
            hass,
            ring_address,
            on_seen=on_seen,
            on_battery=on_battery,
            on_activity=on_activity,
            on_new_data=on_new_data,
            on_busy=on_busy,
        )
        # Name of the on-demand measurement in progress, or None. The
        # optical sensor lights different LEDs per reading type, so the ring
        # cannot take two at once; refuse the second press immediately rather
        # than queueing it for fifteen seconds behind the first.
        self._measuring: str | None = None
        # Newest stress sample from the day-history log, and the 30-min slot
        # it was read for. The log only gains a value on slot boundaries, so
        # a fetch is attempted at most once per slot and the cached reading
        # is reported on every poll in between.
        self._stress_reading: dict[str, Any] | None = None
        self._stress_slot: int | None = None
        # Today's HRV history log (command 0x39) and the 30-min slot it was
        # read for. When the ring's all-day HRV monitoring is on it fills one
        # slot per 30 minutes, so the log is re-read at most once per slot;
        # the cached day feeds both the HRV sensor and the history backfill
        # on every poll in between.
        self._hrv_log: hrv_history.HrvLog | None = None
        self._hrv_slot: int | None = None
        # Today's skin-temperature history log (big-data 0x25) and the 30-min
        # slot it was read for. Filled one slot per 30 minutes when the ring's
        # all-day temperature monitoring is on, so the log is re-read at most
        # once per slot and the cached day feeds the sensor in between.
        self._temp_log: temperature.TemperatureLog | None = None
        self._temp_slot: int | None = None
        # The ring's recorded sleep sessions (big-data 0x27) and the five-min
        # slot they were read for. The log grows one stage at a time while a
        # night is in progress, so it is re-read at most once per slot; the
        # cached sessions feed the sleep-stage sensor on every poll in between.
        self._sleep_log: list[sleep.SleepSession] | None = None
        self._sleep_slot: int | None = None
        # Today's blood-oxygen history log (big-data 0x2A) and the hour it was
        # read for. Filled one hourly min/max pair at a time when the ring's
        # all-day SpO2 monitoring is on, so the log is re-read at most once per
        # hour and the cached day feeds the sensor in between.
        self._spo2_log: spo2.Spo2Log | None = None
        self._spo2_slot: int | None = None
        # Cached ring configuration: the HR-logging settings (0x16) and the
        # three all-day monitoring preferences (HRV 0x38, temperature 0x3A,
        # SpO2 0x2C). None while never read (or never answered); a pref is
        # None when the ring lacks the feature or stayed quiet.
        self._settings_cache: hr_settings.HeartRateLogSettings | None = None
        self._hrv_pref_cache: bool | None = None
        self._temp_pref_cache: bool | None = None
        self._spo2_pref_cache: bool | None = None
        self._stress_pref_cache: bool | None = None
        # Monotonic time of the last poll that (re)read this configuration, or
        # None while never answered. A poll re-reads it only once it is older
        # than SETTINGS_RECONCILE_S: these values change only through a write
        # this client performs (which refreshes the caches above), so polling
        # them every cycle spends ~10 s each on state that cannot have moved.
        self._config_read_at: float | None = None
        # Cached capability bitmap from the set-time reply (0x01). The ring's
        # capabilities are a firmware property and never change, so we query
        # this once and cache it forever. None while never answered.
        self._capability_cache: dict[str, Any] | None = None
        # The ``3B 02`` enable the most recent touch session armed with, as
        # ``(app_type, sleep_minutes)``, or None if none ever went out. The
        # watchdog may need to re-send that same frame after the ring's own
        # touch sleep expires, and re-sending a *different* config than the one
        # the session armed with would quietly change the behaviour partway
        # through - so the session records what it wrote rather than each
        # caller re-deriving it from options.
        self._touch_config: tuple[int, int] | None = None

    @property
    def busy(self) -> bool:
        """
        True while a transaction or exclusive session owns the link.

        The answer behind the "Busy" binary sensor: every command exchange in
        flight (including the wait for a reply or echo) and every exclusive
        session (the RAW motion stream) counts; an idle open link does not.
        """
        return self._link.busy

    async def async_close(self) -> None:
        """
        Tear the shared link down now (entry unload/reload).

        Left alone, the link would drop a few seconds after its last user
        leaves via the idle timer; unloading should not leave a live GATT
        connection owned by nobody in the meantime.
        """
        await self._link.close()

    @property
    def debug_link(self) -> SharedLink:
        """The shared link, exposed for the dev-only debug probe service."""
        return self._link

    @property
    def connected(self) -> bool:
        """True while a live GATT link to the ring is open."""
        return self._link.connected

    def _claim_measurement(self, name: str) -> None:
        """
        Take the ring's one-at-a-time measurement slot or refuse loudly.

        The transaction lock would serialize two measurements anyway, but
        waiting on it means the second press hangs for the first one's whole
        (~30 s) duration and then reports a vague busy timeout. Claiming the
        slot up front fails it instantly with a message that says why.
        """
        if self._measuring is not None:
            raise ColmiRingApiClientBusyError(measurement_busy_message(self._measuring))
        self._measuring = name

    async def async_get_data(  # noqa: PLR0911, PLR0915, PLR0912, C901
        # one straight-line poll of every capability; the length, branch count
        # and complexity come from the per-query try/excepts and the
        # pipeline-poll experiment branch, each guarding one independent
        # feature. PLR0911 (return count) comes from the per-group yield points.
        self,
        include_previous_day: bool = False,
    ) -> dict[str, Any]:
        """
        Return the latest heart rate plus the ring's HR logging settings.

        ``heart_rate`` is ``None`` when the ring has no usable sample for
        today; ``hr_settings`` is ``None`` if the ring did not answer the
        settings query.

        ``include_previous_day`` extends only the backfill time series
        (``hr_entries``/``sport_bins``) with yesterday's UTC-day ring log;
        the live sensor values stay strictly today-based.

        The only caller is the coordinator's scheduled poll. A 0x73
        doorbell announcement no longer triggers a poll of any shape; it
        goes to :meth:`async_read_doorbell_metric`, which reads that one
        metric alone.
        """
        heart_rate: int | None = None
        heart_rate_timestamp: datetime | None = None
        settings: hr_settings.HeartRateLogSettings | None = None
        # Time series for the recorder backfill (see backfill.py):
        # hr_entries: (timestamp, bpm) for each non-zero slot of today's log;
        # sport_bins: (timestamp, steps, meters, kcal) per 15-min bin of today.
        hr_entries: list[tuple[datetime, int]] = []
        sport_bins: list[tuple[datetime, int, int, float]] = []
        # True when the ring's most recently filled HR log slot reads 0 bpm:
        # direct evidence the optical sensor is not on skin right now, even
        # if the newest *non-zero* sample is still within the staleness grace.
        hr_zero_reading = False
        # From the capability bitmap in the set-time reply: True/False once the
        # ring has answered command 1, None while unknown. None keeps the HRV
        # button available (no false negatives); a definite False disables it.
        supports_hrv: bool | None = None
        # The ring's all-day HRV monitoring preference (0x38): what decides
        # whether any 0x39 history exists at all. None = not asked (ring has no
        # HRV) or it did not answer; the Monitor HRV switch shows state only
        # when this is a definite bool.
        hrv_monitoring: bool | None = None
        # Capability + all-day preference for skin temperature, mirroring the
        # HRV pair above: supports_temperature gates whether the 0x25 history
        # and the 0x3A preference are probed at all, and temperature_monitoring
        # is the ring's answer that the Monitor Temperature switch shows.
        supports_temperature: bool | None = None
        temperature_monitoring: bool | None = None
        # Same pair for blood oxygen (0x2C): supports_blood_oxygen gates whether
        # the preference is probed at all, and spo2_monitoring is the ring's
        # answer that the Monitor SpO2 switch shows.
        supports_blood_oxygen: bool | None = None
        spo2_monitoring: bool | None = None
        # Capability gate for stress (the 0x37 history) from mSupportPressure:
        # True/False once the ring answers command 1, None while unknown. A
        # definite False skips the 0x37 read so the Stress sensor hides instead
        # of probing a feature the firmware lacks.
        supports_stress: bool | None = None
        # Same pair for stress monitoring preference (0x36): stress_monitoring
        # is the ring's answer that the Monitor Stress switch shows.
        stress_monitoring: bool | None = None
        # Capability gate for sleep (the 0x27 history) from mNewSleepProtocol:
        # True/False once the ring answers command 1, None while unknown. Older
        # firmware that has no per-stage sleep log reports it off, so the Sleep
        # Stage sensor stays hidden rather than probing a channel it cannot
        # answer. Deduced from the reply, never from a model-name string.
        supports_sleep: bool | None = None
        # Variables set inside the poll groups below; initialized here so a
        # failed or skipped group leaves a sane default rather than a NameError.
        battery_level: int | None = None
        battery_charging: bool | None = None
        steps_total: int | None = None
        distance_total: int | None = None
        calories_total: int | None = None
        stress_value: int | None = None
        stress_timestamp: datetime | None = None
        hrv_value: int | None = None
        hrv_timestamp: datetime | None = None
        temperature_value: float | None = None
        temperature_timestamp: datetime | None = None
        sleep_stage: str | None = None
        sleep_stage_timestamp: datetime | None = None
        spo2_value: int | None = None
        spo2_timestamp: datetime | None = None
        prev_day: str | None = None
        # Per-group latency, logged at DEBUG when the poll finishes: one line
        # per group plus the total, so a slow poll is diagnosable from the log
        # alone (which group ate the time). Keyed by group name.
        timings: dict[str, float] = {}
        _poll_start = time.monotonic()
        # Re-read the cached settings/prefs only when they are missing or
        # older than SETTINGS_RECONCILE_S (they change only through this
        # client, whose write paths refresh the caches).
        reconcile_config = (
            self._config_read_at is None
            or _poll_start - self._config_read_at >= SETTINGS_RECONCILE_S
        )

        # Build the poll's result dict from the variables populated so far.
        # Every group boundary - including the boundaries between the sub-groups
        # inside groups 3a and 3b - can yield to a waiting user transaction
        # (and a fast/doorbell poll stops after group 2), so this is called
        # from each exit point; the groups that have not run yet contribute
        # their None / empty initial values, which the coordinator merges into
        # last-known data. ``full`` selects whether the history keys carry the
        # values the groups produced (a complete poll) or None (a partial one).
        def _poll_result(*, full: bool) -> dict[str, Any]:
            return {
                "heart_rate": heart_rate,
                "heart_rate_timestamp": heart_rate_timestamp,
                "hr_zero_reading": hr_zero_reading,
                "hr_settings": settings,
                "supports_hrv": supports_hrv,
                "battery_level": battery_level,
                "battery_charging": battery_charging,
                "steps": steps_total,
                "distance": distance_total,
                "calories": calories_total,
                "stress": stress_value if full else None,
                "stress_timestamp": stress_timestamp if full else None,
                "hrv": hrv_value if full else None,
                "hrv_timestamp": hrv_timestamp if full else None,
                "hrv_monitoring": hrv_monitoring,
                "stress_monitoring": stress_monitoring,
                "supports_stress": supports_stress,
                "supports_temperature": supports_temperature,
                "skin_temperature": temperature_value if full else None,
                "skin_temperature_timestamp": temperature_timestamp if full else None,
                "temperature_monitoring": temperature_monitoring,
                "supports_blood_oxygen": supports_blood_oxygen,
                "spo2_monitoring": spo2_monitoring,
                "spo2": spo2_value if full else None,
                "spo2_timestamp": spo2_timestamp if full else None,
                "supports_sleep": supports_sleep,
                "sleep_stage": sleep_stage if full else None,
                "sleep_stage_timestamp": sleep_stage_timestamp if full else None,
                "hrv_entries": hrv_entries if full else [],
                "hr_entries": hr_entries,
                "sport_bins": sport_bins,
                "prev_day": prev_day if full else None,
                # Tells the coordinator this poll skipped groups, so its None
                # history keys are "not read yet" rather than "ring has none"
                # and the previous values should be carried forward. A partial
                # result comes from a poll that yielded to a waiting user
                # transaction.
                "poll_partial": not full,
            }

        # Yield to a human-initiated transaction waiting for the tx lock: the
        # poll stops at the first boundary where one is queued, so the user's
        # action lands after at most the group already in flight instead of
        # competing with a poll that keeps running. Checked before every group
        # (including group 1) and after group 2 for the fast/doorbell path.
        def _yield_to_user(reason: str) -> dict[str, Any]:
            LOGGER.debug(
                "Colmi ring %s poll complete (%s) in %.2fs (%s);"
                " skipping remaining groups",
                self._ring_address,
                reason,
                time.monotonic() - _poll_start,
                ", ".join(f"{name}={secs:.2f}s" for name, secs in timings.items()),
            )
            return _poll_result(full=False)

        # --- Group 1: quick queries + clock sync + capability bitmap ---------
        # Set-time must come before any log read (the ring indexes logs by its
        # own clock). The capability reply gates which subsequent groups run.
        if self._link.user_waiting:
            return _yield_to_user("user transaction waiting")
        _group_start = time.monotonic()
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            if self._pipeline_poll:
                # Experiment: burst every group-1 command, then collect the
                # replies against one shared deadline (see pipeline_commands).
                reqs: list[tuple[bytearray, int]] = [
                    (battery.BATTERY_PACKET, battery.CMD_BATTERY),
                    (steps.read_steps_packet(0), steps.CMD_GET_STEP_SOMEDAY),
                ]
                # Set-time doubles as the capability bitmap query. Only send
                # it when we don't have a cached capability dict yet; once we
                # do, the ring's capabilities are a firmware property that
                # never changes, so we skip the command on every subsequent
                # poll and reuse the cache.
                if self._capability_cache is None:
                    reqs.append(
                        (
                            set_time_mod.set_time_packet(date_utils.now()),
                            set_time_mod.CMD_SET_TIME,
                        )
                    )
                if reconcile_config:
                    reqs.insert(
                        0,
                        (
                            hr_settings.READ_HEART_RATE_LOG_SETTINGS_PACKET,
                            hr_settings.CMD_HEART_RATE_LOG_SETTINGS,
                        ),
                    )
                res = await conn.pipeline_commands(
                    reqs,
                    short_reply={set_time_mod.CMD_SET_TIME: CAPABILITY_REPLY_TIMEOUT_S},
                )
                if battery.CMD_BATTERY not in res:
                    LOGGER.debug(
                        "Colmi ring %s did not answer battery query",
                        self._ring_address,
                    )
                if steps.CMD_GET_STEP_SOMEDAY not in res:
                    LOGGER.debug(
                        "Colmi ring %s did not answer steps query",
                        self._ring_address,
                    )
                if reconcile_config:
                    if hr_settings.CMD_HEART_RATE_LOG_SETTINGS in res:
                        settings = self._settings_cache = res[
                            hr_settings.CMD_HEART_RATE_LOG_SETTINGS
                        ]
                    else:
                        LOGGER.debug(
                            "Colmi ring %s did not answer heart-rate settings query",
                            self._ring_address,
                        )
                else:
                    settings = self._settings_cache
                battery_info = res.get(battery.CMD_BATTERY)
                if battery_info is not None:
                    battery_level = battery_info.battery_level
                    battery_charging = battery_info.charging
                sport = res.get(steps.CMD_GET_STEP_SOMEDAY)
                # Use cached capability bitmap if available; otherwise take
                # the fresh reply and cache it for all subsequent polls.
                caps = self._capability_cache
                if caps is None:
                    caps = res.get(set_time_mod.CMD_SET_TIME)
                    if isinstance(caps, dict):
                        self._capability_cache = caps
                if isinstance(sport, list):
                    steps_total = sum(d.steps for d in sport)
                    distance_total = sum(d.distance for d in sport)
                    calories_total = round(sum(d.calories for d in sport) / 1000)
                    sport_bins = sorted(
                        (
                            (d.timestamp, d.steps, d.distance, d.calories / 1000)
                            for d in sport
                        ),
                        key=lambda row: row[0],
                    )
            else:
                if reconcile_config:
                    try:
                        settings = (
                            self._settings_cache
                        ) = await conn.get_hr_log_settings()
                    except ColmiRingApiClientError:
                        LOGGER.debug(
                            "Colmi ring %s did not answer heart-rate settings query",
                            self._ring_address,
                        )
                else:
                    settings = self._settings_cache

                try:
                    battery_info = await conn.get_battery()
                    battery_level = battery_info.battery_level
                    battery_charging = battery_info.charging
                except ColmiRingApiClientError:
                    LOGGER.debug(
                        "Colmi ring %s did not answer battery query",
                        self._ring_address,
                    )

                try:
                    # The ring logs sport detail in 15-min bins keyed to its own
                    # clock, which we just synced to UTC above, so ask for offset 0
                    # ("today"). Sum the bins for the day's total.
                    #
                    # The raw calorie field counts small calories (0.001 kcal).
                    # Verified empirically against the ring's accrual rate (the
                    # ring reports ACTIVE calories only, so sleep/sitting accrue
                    # almost nothing):
                    # - sleeping:      ~940 raw/hr  -> ~0.9 kcal/hr
                    # - sitting idle:  ~2,000 raw/hr -> ~2 kcal/hr
                    # - dressing + driving kids: ~81,000 raw/hr -> ~81 kcal/hr,
                    #   the rate that settles the divisor: /100 would claim an
                    #   impossible ~810 kcal/hr for that activity.
                    sport = await conn.get_steps(
                        date_utils.start_of_day(date_utils.now())
                    )
                    if isinstance(sport, list):
                        steps_total = sum(d.steps for d in sport)
                        distance_total = sum(d.distance for d in sport)
                        calories_total = round(sum(d.calories for d in sport) / 1000)
                        # Keep the raw bins too so the backfill manager can insert
                        # the per-bin history for time spent out of BLE range.
                        sport_bins = sorted(
                            (
                                (d.timestamp, d.steps, d.distance, d.calories / 1000)
                                for d in sport
                            ),
                            key=lambda row: row[0],
                        )
                except ColmiRingApiClientError:
                    LOGGER.debug(
                        "Colmi ring %s did not answer steps query",
                        self._ring_address,
                    )

                # The ring indexes its heart-rate log by its *own* clock,
                # and we request "today" in UTC. Sync first so the day we ask
                # for matches the day the ring logs to; the reply doubles as
                # the capability bitmap gating the history groups below.
                # Use cached capability bitmap if available; otherwise take
                # the fresh reply and cache it for all subsequent polls.
                if self._capability_cache is not None:
                    caps = self._capability_cache
                    # Still sync the clock, but ignore the capability reply.
                    await conn.set_time(date_utils.now())
                else:
                    caps = await conn.set_time(date_utils.now())
                    if isinstance(caps, dict):
                        self._capability_cache = caps
            if isinstance(caps, dict) and isinstance(caps.get("mSupportHrv"), bool):
                supports_hrv = caps["mSupportHrv"]
            if isinstance(caps, dict) and isinstance(
                caps.get("mSupportTemperature"), bool
            ):
                supports_temperature = caps["mSupportTemperature"]
            if isinstance(caps, dict) and isinstance(
                caps.get("mSupportBloodOxygen"), bool
            ):
                supports_blood_oxygen = caps["mSupportBloodOxygen"]
            if isinstance(caps, dict) and isinstance(
                caps.get("mSupportPressure"), bool
            ):
                supports_stress = caps["mSupportPressure"]
            if isinstance(caps, dict) and isinstance(
                caps.get("mNewSleepProtocol"), bool
            ):
                supports_sleep = caps["mNewSleepProtocol"]
        timings["group1_quick+clock"] = time.monotonic() - _group_start
        # Per-group timing: log as it completes, not only at poll end. If a
        # poll is interrupted mid-way (link drop, restart) the slow group is
        # still identifiable from the log.
        LOGGER.debug(
            "Colmi ring %s poll group1_quick+clock took %.2fs",
            self._ring_address,
            timings["group1_quick+clock"],
        )

        # --- Group 2: heart-rate log + monitoring preferences ----------------
        # Releases the lock after group 1 so a button press can interleave.
        # The sleep also gives the event loop a chance to run any waiting
        # user transaction's lock acquisition before we re-acquire.
        await asyncio.sleep(0.5)
        _group_start = time.monotonic()
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            # A ring that does not answer the HR log must not fail the whole
            # poll: every query above tolerates silence, and a firmware that
            # stays quiet on 0x15 only costs the heart-rate sensor until it
            # starts answering. The debug line below carries the evidence.
            log: Any = None
            if self._pipeline_poll:
                # Experiment: burst the HR log plus the monitoring-preference
                # reads (the same set group 2 serialises below) and collect
                # all answers in one window. The preference reads join only
                # on a reconcile poll; otherwise the caches below are
                # reported (see SETTINGS_RECONCILE_S).
                # (No annotation: the same name is annotated in the group-1
                # block above; a second annotation is a mypy no-redef error.)
                reqs = [
                    (
                        hr.read_heart_rate_packet(
                            date_utils.start_of_day(date_utils.now())
                        ),
                        hr.CMD_READ_HEART_RATE,
                    ),
                ]
                if reconcile_config:
                    if supports_hrv is not False:
                        reqs.append(
                            (
                                hrv_history.read_hrv_pref_packet(),
                                hrv_history.CMD_AUTO_HRV_PREF,
                            )
                        )
                    if supports_temperature is not False:
                        reqs.append(
                            (
                                temperature.read_temp_pref_packet(),
                                temperature.CMD_AUTO_TEMP_PREF,
                            )
                        )
                    if supports_blood_oxygen is not False:
                        reqs.append(
                            (spo2.read_spo2_pref_packet(), spo2.CMD_AUTO_SPO2_PREF)
                        )
                    if supports_stress is not False:
                        reqs.append(
                            (
                                stress.read_stress_pref_packet(),
                                stress.CMD_AUTO_STRESS_PREF,
                            )
                        )
                res = await conn.pipeline_commands(reqs)
                log = res.get(hr.CMD_READ_HEART_RATE)
                if hr.CMD_READ_HEART_RATE not in res:
                    LOGGER.debug(
                        "Colmi ring %s did not answer heart-rate log query",
                        self._ring_address,
                    )
                if reconcile_config:
                    if supports_hrv is not False:
                        if hrv_history.CMD_AUTO_HRV_PREF in res:
                            hrv_monitoring = self._hrv_pref_cache = res[
                                hrv_history.CMD_AUTO_HRV_PREF
                            ]
                        else:
                            LOGGER.debug(
                                "Colmi ring %s did not answer HRV preference query",
                                self._ring_address,
                            )
                    if supports_temperature is not False:
                        if temperature.CMD_AUTO_TEMP_PREF in res:
                            temperature_monitoring = self._temp_pref_cache = res[
                                temperature.CMD_AUTO_TEMP_PREF
                            ]
                        else:
                            LOGGER.debug(
                                "Colmi ring %s did not answer temperature preference"
                                " query",
                                self._ring_address,
                            )
                    if supports_blood_oxygen is not False:
                        if spo2.CMD_AUTO_SPO2_PREF in res:
                            spo2_monitoring = self._spo2_pref_cache = res[
                                spo2.CMD_AUTO_SPO2_PREF
                            ]
                        else:
                            LOGGER.debug(
                                "Colmi ring %s did not answer blood-oxygen preference"
                                " query",
                                self._ring_address,
                            )
                    if supports_stress is not False:
                        if stress.CMD_AUTO_STRESS_PREF in res:
                            stress_monitoring = self._stress_pref_cache = res[
                                stress.CMD_AUTO_STRESS_PREF
                            ]
                        else:
                            LOGGER.debug(
                                "Colmi ring %s did not answer stress preference query",
                                self._ring_address,
                            )
                else:
                    hrv_monitoring = self._hrv_pref_cache
                    temperature_monitoring = self._temp_pref_cache
                    spo2_monitoring = self._spo2_pref_cache
                    stress_monitoring = self._stress_pref_cache
            else:
                try:
                    log = await conn.get_heart_rate_log()
                except ColmiRingApiClientError:
                    LOGGER.debug(
                        "Colmi ring %s did not answer heart-rate log query",
                        self._ring_address,
                    )
            if isinstance(log, hr.HeartRateLog):
                (
                    heart_rate,
                    heart_rate_timestamp,
                    hr_entries,
                    hr_zero_reading,
                ) = _hr_log_fragment(log, settings)

            if not self._pipeline_poll:
                if reconcile_config:
                    # Ask the ring whether all-day HRV monitoring is on, so the
                    # HRV Monitoring switch shows the ring's real state and an
                    # empty 0x39 history is explainable from the device page.
                    # Rings whose capability bit rules out HRV are never asked
                    # (a 0x38 there would just sit out the reply timeout).
                    if supports_hrv is not False:
                        try:
                            hrv_monitoring = (
                                self._hrv_pref_cache
                            ) = await conn.get_hrv_pref()
                        except ColmiRingApiClientError:
                            LOGGER.debug(
                                "Colmi ring %s did not answer HRV preference query",
                                self._ring_address,
                            )

                    # And likewise for skin temperature (0x3A): its state drives
                    # the Monitor Temperature switch and explains an empty 0x25
                    # history. Rings whose capability bit rules out temperature
                    # are never asked.
                    if supports_temperature is not False:
                        try:
                            temperature_monitoring = (
                                self._temp_pref_cache
                            ) = await conn.get_temp_pref()
                        except ColmiRingApiClientError:
                            LOGGER.debug(
                                "Colmi ring %s did not answer temperature"
                                " preference query",
                                self._ring_address,
                            )

                    # And for blood oxygen (0x2C): its state drives the Monitor
                    # SpO2 switch and explains an empty SpO2 history. Rings whose
                    # capability bit rules out blood oxygen are never asked.
                    if supports_blood_oxygen is not False:
                        try:
                            spo2_monitoring = (
                                self._spo2_pref_cache
                            ) = await conn.get_spo2_pref()
                        except ColmiRingApiClientError:
                            LOGGER.debug(
                                "Colmi ring %s did not answer blood-oxygen"
                                " preference query",
                                self._ring_address,
                            )

                    # And for stress (0x36): its state drives the Monitor
                    # Stress switch and explains an empty 0x37 history; the
                    # poll also gates the stress read on it (group 3a). Rings
                    # whose capability bit rules out stress are never asked.
                    if supports_stress is not False:
                        try:
                            stress_monitoring = (
                                self._stress_pref_cache
                            ) = await conn.get_stress_pref()
                        except ColmiRingApiClientError:
                            LOGGER.debug(
                                "Colmi ring %s did not answer stress preference query",
                                self._ring_address,
                            )
                else:
                    hrv_monitoring = self._hrv_pref_cache
                    temperature_monitoring = self._temp_pref_cache
                    spo2_monitoring = self._spo2_pref_cache
                    stress_monitoring = self._stress_pref_cache

        # A reconcile whose config commands got any answer at all restarts the
        # SETTINGS_RECONCILE_S window; one where every config command stayed
        # silent leaves it untouched so the next poll retries immediately.
        if reconcile_config and any(
            value is not None
            for value in (
                settings,
                hrv_monitoring,
                temperature_monitoring,
                spo2_monitoring,
                stress_monitoring,
            )
        ):
            self._config_read_at = time.monotonic()

        timings["group2_hrlog+prefs"] = time.monotonic() - _group_start
        LOGGER.debug(
            "Colmi ring %s poll group2_hrlog+prefs took %.2fs",
            self._ring_address,
            timings["group2_hrlog+prefs"],
        )

        # A human-initiated transaction (button press, settings write,
        # on-demand reading) waiting for the transaction lock (_user_waiting)
        # stops the poll here. The slow history groups below are the bulk of
        # the poll and would otherwise keep the link busy while the user
        # waits; skipping them lets the user transaction land after at most
        # the group already in flight. This is the behaviour the _user_waiting
        # comment in SharedLink always promised but the poll never
        # implemented. The skipped groups refresh on the next scheduled poll -
        # they are 30-min-slot history reads, so one missed cycle costs no
        # meaningful freshness, and the coordinator merges partial results
        # into last-known data.
        if self._link.user_waiting:
            return _yield_to_user("user transaction waiting")

        # Yield to the event loop so a waiting user transaction can acquire
        # the lock before we re-acquire it for group 3a.
        await asyncio.sleep(0)

        # --- Group 3a: stress + HRV history (16-byte commands) ----------------
        # These are multi-packet but still on the fast 16-byte command channel.
        # Releasing the lock after them lets a button press land before the
        # slow big-data reads in group 3b. The two reads are independent, so
        # each gets its own acquire and a yield check between them: a user
        # transaction arriving mid-group waits out at most one read, not both.
        _group_start = time.monotonic()
        # Stress is logged one value per 30-min slot of the ring's day,
        # so the log is re-read only when that slot changes and the
        # cached newest sample is reported in between. This stays after
        # the clock sync above: the stress log carries no timestamps of
        # its own, so its slots are anchored to UTC midnight. Rings whose
        # capability bit rules out stress, or whose all-day stress
        # monitoring is off (0x36 answer False), are never probed.
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            stress_value, stress_timestamp = await self._async_stress_reading(
                conn,
                enabled=supports_stress is not False and stress_monitoring is not False,
            )
        # Yield to the event loop so a waiting user transaction can acquire
        # the lock before the HRV read re-acquires it.
        await asyncio.sleep(0)
        if self._link.user_waiting:
            return _yield_to_user("user transaction waiting")

        # The HRV history log rides the same 30-min slot grid, and when
        # the ring's all-day HRV monitoring is on its newest sample is
        # the freshest HRV the ring has - so it also feeds the HRV
        # sensor, with the Read HRV button reading kept only while it is
        # newer (see the coordinator's overlay precedence). Rings whose
        # capability bit says they have no HRV, or whose all-day HRV
        # monitoring is off (0x38 answer False), are never probed.
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            hrv_value, hrv_timestamp, hrv_entries = await self._async_hrv_reading(
                conn,
                enabled=supports_hrv is not False and hrv_monitoring is not False,
            )
        timings["group3a_stress+hrv"] = time.monotonic() - _group_start
        LOGGER.debug(
            "Colmi ring %s poll group3a_stress+hrv took %.2fs",
            self._ring_address,
            timings["group3a_stress+hrv"],
        )

        # Yield to the event loop so a waiting user transaction can acquire
        # the lock before we re-acquire it for the slow big-data reads.
        await asyncio.sleep(0)
        if self._link.user_waiting:
            return _yield_to_user("user transaction waiting")

        # --- Group 3b: temperature + sleep + SpO2 (big-data channel) ----------
        # These are the slowest commands in the poll: fragmented across BLE
        # notifications with CRC validation, up to 6s first-frame timeout each.
        # Splitting them from group 3a halves the worst-case lock hold. Each
        # read also gets its own acquire and a yield check between them, so a
        # user transaction arriving mid-group waits out at most one big-data
        # read instead of all three.
        _group_start = time.monotonic()
        # Skin temperature rides the big-data channel on the same 30-min
        # slot grid, so it is re-read at most once per slot; its newest
        # sample feeds the skin-temperature sensor. Rings whose capability
        # bit rules out temperature, or whose all-day temperature
        # monitoring is off (0x3A answer False), are never probed.
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            (
                temperature_value,
                temperature_timestamp,
            ) = await self._async_temperature_reading(
                conn,
                enabled=supports_temperature is not False
                and temperature_monitoring is not False,
            )
        # Yield to the event loop so a waiting user transaction can acquire
        # the lock before the sleep read re-acquires it.
        await asyncio.sleep(0)
        if self._link.user_waiting:
            return _yield_to_user("user transaction waiting")

        # The sleep log rides the big-data channel and grows one five-minute
        # stage at a time while a night is in progress, so it is re-read at
        # most once per slot and the newest recorded stage is reported in
        # between. Rings whose capability bit rules out per-stage sleep are
        # never probed. A ring off the finger or on the charger reports the
        # stage unknown: we cannot tell whether the wearer is asleep
        # elsewhere or simply away, so we do not guess from the cached log.
        # A fresh step bin over threshold also forces ``awake``: walking is
        # inconsistent with sleep even before the ring records the change.
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            sleep_stage, sleep_stage_timestamp = await self._async_sleep_reading(
                conn,
                enabled=supports_sleep is not False,
                off_wrist=bool(battery_charging) or bool(hr_zero_reading),
                sport_bins=sport_bins,
            )
        # Yield to the event loop so a waiting user transaction can acquire
        # the lock before the SpO2 read re-acquires it.
        await asyncio.sleep(0)
        if self._link.user_waiting:
            return _yield_to_user("user transaction waiting")

        # The SpO2 log rides the big-data channel as one hourly (min, max)
        # pair per hour, so it is re-read at most once per hour; the newest
        # sampled hour feeds the blood-oxygen sensor. Rings whose capability
        # bit rules out blood oxygen, or whose all-day SpO2 monitoring is
        # off (0x2C answer False), are never probed: a ring with the
        # Monitor SpO2 switch off records no 0x2A history to read.
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            spo2_value, spo2_timestamp = await self._async_spo2_reading(
                conn,
                enabled=supports_blood_oxygen is not False
                and spo2_monitoring is not False,
            )
        timings["group3b_temp+sleep+spo2"] = time.monotonic() - _group_start
        LOGGER.debug(
            "Colmi ring %s poll group3b_temp+sleep+spo2 took %.2fs",
            self._ring_address,
            timings["group3b_temp+sleep+spo2"],
        )

        # Yield to the event loop so a waiting user transaction can acquire
        # the lock before we re-acquire it for the backfill extension.
        await asyncio.sleep(0)
        if self._link.user_waiting:
            return _yield_to_user("user transaction waiting")

        # --- Group 4: previous-day backfill extension -------------------------
        # Yesterday's ring logs extend the backfill time series only;
        # every live sensor value above stays strictly today-based.
        # ``prev_day`` reports which earlier day was answered this poll so
        # the backfill manager can stop asking for it (see async_sync).
        _group_start = time.monotonic()
        async with self._link.acquire("poll", POLL_LOCK_WAIT_S) as conn:
            series, prev_day = await self._async_extend_previous_day(
                conn,
                include_previous_day,
                _DaySeries(hr=hr_entries, sport_bins=sport_bins, hrv=hrv_entries),
                hrv_enabled=supports_hrv is not False and hrv_monitoring is not False,
            )
            hr_entries, sport_bins, hrv_entries = (
                series.hr,
                series.sport_bins,
                series.hrv,
            )
        timings["group4_prevday"] = time.monotonic() - _group_start
        LOGGER.debug(
            "Colmi ring %s poll group4_prevday took %.2fs",
            self._ring_address,
            timings["group4_prevday"],
        )

        _waits_n, _waits_total, _waits_max = self._link.lock_wait_stats()
        LOGGER.debug(
            "Colmi ring %s full poll complete in %.2fs (%s; link lock waits:"
            " %d totaling %.2fs, longest %.2fs)",
            self._ring_address,
            time.monotonic() - _poll_start,
            ", ".join(f"{name}={secs:.2f}s" for name, secs in timings.items()),
            _waits_n,
            _waits_total,
            _waits_max,
        )

        return _poll_result(full=True)

    async def _async_stress_reading(
        self, conn: _RingConnection, *, enabled: bool = True
    ) -> tuple[int | None, datetime | None]:
        """
        Return the newest (stress, timestamp), refetching once per slot.

        The ring fills one stress slot per 30 minutes, so the log is only
        re-read when the current slot number differs from the last one
        attempted; between slots (and after a failed fetch) the cached
        reading is reported as-is. ``enabled`` is False on a ring whose
        capability bit rules out stress (mSupportPressure), in which case no
        0x37 request is made and ``(None, None)`` is returned.
        """
        if not enabled:
            self._stress_slot = None
            self._stress_reading = None
            return None, None
        slot = int(date_utils.now().timestamp()) // STRESS_SLOT_S
        if slot != self._stress_slot:
            self._stress_slot = slot
            self._stress_reading = await self._async_read_stress(conn)
        reading = self._stress_reading or {}
        value: int | None = reading.get("value")
        timestamp: datetime | None = reading.get("timestamp")
        return value, timestamp

    async def _async_read_stress(self, conn: _RingConnection) -> dict[str, Any] | None:
        """
        Read today's stress log and return its newest sample, or None.

        Rings without the 0x37 log just time out (or answer empty); that
        clears the cached reading, and the next attempt waits for the next
        30-minute slot rather than re-probing every poll.
        """
        try:
            log = await conn.get_stress_log()
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer stress query",
                self._ring_address,
            )
            return self._stress_reading  # a failed fetch keeps the last value
        if not isinstance(log, stress.StressLog):
            LOGGER.debug(
                "Colmi ring %s reported an empty stress history",
                self._ring_address,
            )
            return None
        now = date_utils.now()
        # The day's tail slots run past midnight and are zero, but a stale
        # ring clock could put non-zero slots in the "future"; ignore them.
        samples = [s for s in log.samples_with_times() if s[1] <= now]
        if not samples:
            return None
        value, ts = max(samples, key=lambda s: s[1])
        return {"value": value, "timestamp": ts}

    async def _async_hrv_reading(
        self, conn: _RingConnection, *, enabled: bool
    ) -> tuple[int | None, datetime | None, list[tuple[datetime, int]]]:
        """
        Return (newest HRV, timestamp, whole-day series), refetched per slot.

        The ring fills one HRV slot per 30 minutes (when its all-day HRV
        monitoring is on), so the log is re-read only when the current slot
        number changes; between slots the cached day feeds both the sensor
        and the backfill series. Rings whose capability bitmap rules out HRV
        are never probed at all.
        """
        if not enabled:
            return None, None, []
        slot = int(date_utils.now().timestamp()) // HRV_SLOT_S
        if slot != self._hrv_slot:
            self._hrv_slot = slot
            self._hrv_log = await self._async_read_hrv(conn)
        log = self._hrv_log
        if log is None:
            return None, None, []
        now = date_utils.now()
        # Same future-slot guard as stress: anchor the slots to the real UTC
        # day and drop anything the ring clock could place after now.
        entries = sorted(
            ((ts, value) for value, ts in log.samples_with_times() if ts <= now),
            key=lambda row: row[0],
        )
        if not entries:
            return None, None, []
        return entries[-1][1], entries[-1][0], entries

    async def _async_temperature_reading(
        self, conn: _RingConnection, *, enabled: bool
    ) -> tuple[float | None, datetime | None]:
        """
        Return (newest skin temperature degC, timestamp), refetched per slot.

        The ring fills one temperature slot per 30 minutes (when its all-day
        temperature monitoring is on), so the 0x25 history is re-read only when
        the slot number changes; between slots the cached day feeds the sensor.
        Rings whose capability bitmap rules out temperature are never probed.
        """
        if not enabled:
            return None, None
        slot = int(date_utils.now().timestamp()) // TEMPERATURE_SLOT_S
        if slot != self._temp_slot:
            self._temp_slot = slot
            self._temp_log = await self._async_read_temperature(conn)
        log = self._temp_log
        if log is None:
            return None, None
        now = date_utils.now()
        # Same future-slot guard as stress/HRV: anchor to the real UTC day and
        # drop anything the ring clock could place after now.
        samples = [s for s in log.samples_with_times() if s[1] <= now]
        if not samples:
            return None, None
        degc, ts = max(samples, key=lambda s: s[1])
        return degc, ts

    async def _async_read_temperature(
        self, conn: _RingConnection
    ) -> temperature.TemperatureLog | None:
        """
        Read today's temperature history (big-data 0x25), or None when empty.

        A ring with all-day temperature monitoring off answers with a short
        no-block payload (or nothing); that clears the cached day, and the next
        attempt waits for the next 30-minute slot rather than re-probing every
        poll. ``days_ago=0`` is what returns the current day's in-progress
        block (the ring omits today for a non-zero request).
        """
        try:
            logs = await conn.get_temperature_log()
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer temperature history query",
                self._ring_address,
            )
            return self._temp_log  # a failed fetch keeps the cached day
        # ``days_ago=0`` yields at most one block; keep the newest that has any
        # sample so a ring that returns several does not surface a stale day.
        for log in sorted(logs, key=lambda lg: lg.timestamp, reverse=True):
            if any(log.values):
                return log
        LOGGER.debug(
            "Colmi ring %s reported an empty temperature history",
            self._ring_address,
        )
        return None

    async def _async_sleep_reading(
        self,
        conn: _RingConnection,
        *,
        enabled: bool,
        off_wrist: bool,
        sport_bins: list[tuple[datetime, int, int, float]],
    ) -> tuple[str | None, datetime | None]:
        """
        Return (sleep stage label covering now, timestamp), refetched per slot.

        The ring appends a five-minute stage at a time while a night is in
        progress, so the 0x27 history is re-read only when the five-minute slot
        number changes; between slots the cached sessions feed the sensor. Of
        all recorded sessions the stage covering now wins, past the session end
        a bounded ``awake`` grace window reports the wake transition, and beyond
        that the value clears (see :func:`_current_sleep_stage`). Rings whose
        capability bit rules out per-stage sleep are never probed.

        Two overrides beat a merely recorded (lagging) stage. Walking - a fresh
        15-minute step bin over threshold (see :func:`_recent_steps_active`) -
        forces ``awake``, because up-and-moving is inconsistent with sleep even
        before the ring records it; a stage that genuinely covers now (a fresh
        reading) still proves otherwise and wins. When the ring is off the finger
        or on the charger (``off_wrist``) the stage is reported unknown: a removed
        ring cannot tell us whether the wearer is asleep elsewhere or simply
        away, so guessing from a cached night's log would be wrong either way.
        The log is still refetched on its slot so the value resumes the moment
        the ring is worn again.
        """
        if not enabled:
            self._sleep_slot = None
            self._sleep_log = None
            return None, None
        now = date_utils.now()
        slot = int(now.timestamp()) // SLEEP_SLOT_S
        if slot != self._sleep_slot:
            self._sleep_slot = slot
            self._sleep_log = await self._async_read_sleep(conn)
        if off_wrist:
            return None, now
        active = _recent_steps_active(sport_bins, now)
        sessions = self._sleep_log
        if not sessions:
            return ("awake", now) if active else (None, None)
        label, _end, covering = _current_sleep_stage(sessions, now)
        if active and not covering:
            return "awake", now
        return label, now

    async def _async_spo2_reading(
        self, conn: _RingConnection, *, enabled: bool
    ) -> tuple[int | None, datetime | None]:
        """
        Return (newest blood oxygen percent, timestamp), refetched per hour.

        The ring appends one hourly (min, max) pair per hour when its all-day
        SpO2 monitoring is on, so the 0x2A history is re-read only when the
        hour number changes; between hours the cached day feeds the sensor.
        The newest sampled hour wins. Rings whose capability bitmap rules out
        blood oxygen are never probed.
        """
        if not enabled:
            self._spo2_slot = None
            self._spo2_log = None
            return None, None
        now = date_utils.now()
        slot = int(now.timestamp()) // SPO2_SLOT_S
        if slot != self._spo2_slot:
            self._spo2_slot = slot
            self._spo2_log = await self._async_read_spo2(conn)
        log = self._spo2_log
        if log is None:
            return None, None
        # Same future-slot guard as the 30-min logs: anchor to the real UTC
        # day and drop anything the ring clock could place after now.
        samples = [(v, ts) for v, ts in log.samples_with_times() if ts <= now]
        if not samples:
            return None, None
        return max(samples, key=lambda s: s[1])

    async def _async_read_spo2(self, conn: _RingConnection) -> spo2.Spo2Log | None:
        """
        Read today's blood-oxygen history (big-data 0x2A), or None when empty.

        A ring with all-day SpO2 monitoring off answers with an empty payload
        (or nothing); that clears the cached day, and the next attempt waits
        for the next hour rather than re-probing every poll. ``days_ago=0`` is
        what returns the current day's in-progress block.
        """
        try:
            logs = await conn.get_spo2_log()
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer SpO2 history query",
                self._ring_address,
            )
            return self._spo2_log  # a failed fetch keeps the cached day
        # Keep the newest block that has any sampled hour, mirroring
        # _async_read_temperature's treatment of a multi-block reply.
        for log in sorted(logs, key=lambda lg: lg.timestamp, reverse=True):
            if any(lo or hi for lo, hi in log.pairs):
                return log
        LOGGER.debug(
            "Colmi ring %s reported an empty SpO2 history",
            self._ring_address,
        )
        return None

    async def _async_read_sleep(
        self, conn: _RingConnection
    ) -> list[sleep.SleepSession] | None:
        """
        Read the recorded sleep sessions (big-data 0x27), or None when empty.

        A ring with nothing recorded answers short (or not at all); that clears
        the cached sessions, and the next attempt waits for the next five-minute
        slot rather than re-probing every poll. ``days_ago=0`` is what returns
        the current day's in-progress night.
        """
        try:
            sessions = await conn.get_sleep_log()
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer sleep history query",
                self._ring_address,
            )
            return self._sleep_log  # a failed fetch keeps the cached sessions
        if not sessions:
            LOGGER.debug(
                "Colmi ring %s reported an empty sleep history",
                self._ring_address,
            )
            return None
        return sessions

    async def _async_read_hrv(self, conn: _RingConnection) -> hrv_history.HrvLog | None:
        """
        Read today's HRV history log, or None when the ring has nothing.

        Rings without all-day HRV monitoring answer empty (or not at all);
        that clears the cached day, and the next attempt waits for the next
        30-minute slot rather than re-probing every poll.
        """
        try:
            log = await conn.get_hrv_log()
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer HRV history query",
                self._ring_address,
            )
            return self._hrv_log  # a failed fetch keeps the cached day
        if not isinstance(log, hrv_history.HrvLog):
            # Normal for a ring with all-day HRV monitoring off (the HRV
            # Monitoring switch turns it on): debug, not warning.
            LOGGER.debug(
                "Colmi ring %s reported an empty HRV history",
                self._ring_address,
            )
            return None
        return log

    async def async_set_temperature_monitoring(self, enabled: bool) -> bool:
        """
        Write the all-day temperature monitoring preference.

        The ring answers the ``3a 03 02`` write with the preference frame
        itself (an echo), so we trust that as confirmation and skip the
        read-back. The 5-minute reconcile poll will correct the cache if the
        ring somehow ignored the write. Returns the state the ring reports
        via the echo.
        """
        async with self._link.acquire("settings", USER_LOCK_WAIT_S) as conn:
            state = await conn.set_temp_pref(enabled)
        self._temp_pref_cache = state
        return state

    async def async_set_spo2_monitoring(self, enabled: bool) -> bool:
        """
        Write the all-day blood-oxygen monitoring preference.

        The ring answers the 0x2C write with the preference frame itself
        (an echo), so we trust that as confirmation and skip the read-back.
        The 5-minute reconcile poll will correct the cache if the ring
        somehow ignored the write. Returns the state the ring reports via
        the echo.
        """
        async with self._link.acquire("settings", USER_LOCK_WAIT_S) as conn:
            state = await conn.set_spo2_pref(enabled)
        self._spo2_pref_cache = state
        return state

    async def _async_extend_previous_day(
        self,
        conn: _RingConnection,
        include_previous_day: bool,
        series: _DaySeries,
        *,
        hrv_enabled: bool,
    ) -> tuple[_DaySeries, str | None]:
        """
        Merge yesterday's UTC-day ring logs into the backfill series.

        The ring keys its logs to UTC days, so a western user's daytime
        samples land mostly in the *previous* UTC day's log, which today's
        query alone can never reach. Requested only until the backfill
        manager records that day as fetched-and-imported (see
        BackfillManager.async_needs_day / async_sync retry_day).
        Best-effort: a query the ring refuses (or times out on) just leaves
        that metric's series untouched, never a failed poll.

        Returns the merged series plus the ISO date of a day whose HR log the
        ring actually ANSWERED (None when not requested or answered with no
        data), so the manager only stops asking once, not on refusals. The
        HRV history is fetched for the same offset but stays best-effort
        either way: a ring without all-day HRV monitoring should not keep the
        shared previous-day fetch alive forever.
        """
        if not include_previous_day:
            return series, None
        prev_day = date_utils.start_of_day(date_utils.now()) - timedelta(days=1)
        answered: str | None = None
        try:
            log = await conn.get_heart_rate_log(prev_day)
            if isinstance(log, hr.HeartRateLog):
                answered = prev_day.date().isoformat()
                series.hr = series.hr + [
                    (ts, bpm) for bpm, ts in log.heart_rates_with_times() if bpm > 0
                ]
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer previous-day heart-rate query",
                self._ring_address,
            )
        try:
            sport = await conn.get_steps(prev_day)
            if isinstance(sport, list):
                series.sport_bins = series.sport_bins + [
                    (d.timestamp, d.steps, d.distance, d.calories / 1000) for d in sport
                ]
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer previous-day steps query",
                self._ring_address,
            )
        if hrv_enabled:
            # One day back, matching prev_day's offset; the parser anchors a
            # log to the current UTC day, so rebase it before merging.
            try:
                hrv_log = await conn.get_hrv_log(days_ago=1)
                if isinstance(hrv_log, hrv_history.HrvLog):
                    series.hrv = series.hrv + [
                        (ts, value)
                        for value, ts in hrv_log.day_shifted(1).samples_with_times()
                    ]
            except ColmiRingApiClientError:
                LOGGER.debug(
                    "Colmi ring %s did not answer previous-day HRV query",
                    self._ring_address,
                )
        series.hr.sort(key=lambda row: row[0])
        series.sport_bins.sort(key=lambda row: row[0])
        series.hrv.sort(key=lambda row: row[0])
        return series, answered

    async def async_get_hr_settings(self) -> hr_settings.HeartRateLogSettings:
        """Read the ring's heart-rate logging settings."""
        async with self._link.acquire("settings", USER_LOCK_WAIT_S) as conn:
            settings = await conn.get_hr_log_settings()
        self._settings_cache = settings
        return settings

    async def async_set_hr_log_settings(
        self, settings: hr_settings.HeartRateLogSettings
    ) -> hr_settings.HeartRateLogSettings:
        """
        Write the ring's HR logging settings, then read them back to verify.

        Returns the settings as the ring reports them after the write.
        """
        async with self._link.acquire("settings", USER_LOCK_WAIT_S) as conn:
            await conn.set_hr_log_settings(settings)
            await asyncio.sleep(0.5)
            echoed = await conn.get_hr_log_settings()
        self._settings_cache = echoed
        return echoed

    async def async_read_doorbell_metric(self, metric: str) -> dict[str, Any]:
        """
        Read exactly the one metric a 0x73 doorbell announced; return patch keys.

        The doorbell frame carries no values (see :mod:`colmi_codec.
        notifications`), so the announced sample must be fetched - but only
        that metric: the heart-rate doorbell reads the 0x15 day log, the
        SpO2 doorbell the 0x2A day log. None of the scheduled poll's other
        groups run; the next scheduled poll catches up on everything else.

        Returns an empty dict when the ring cannot have what it announced
        (cached capability or preference says the metric is not recorded) or
        when the read came back empty; otherwise the read's own keys, ready
        to merge over the coordinator's cached data. Busy errors propagate -
        the caller skips the opportunistic read when the link is claimed.
        """
        if metric == MEASURE_SPO2:
            caps = self._capability_cache or {}
            patch: dict[str, Any] = {}
            if (
                caps.get("mSupportBloodOxygen") is not False
                and self._spo2_pref_cache is not False
            ):
                async with self._link.acquire("doorbell", USER_LOCK_WAIT_S) as conn:
                    # Force the per-hour cache open: the doorbell means a fresh
                    # pair was just recorded, which is exactly what the cache
                    # would otherwise refuse to re-read until the next hour.
                    self._spo2_slot = None
                    value, timestamp = await self._async_spo2_reading(
                        conn, enabled=True
                    )
                if value is not None:
                    patch = {"spo2": value, "spo2_timestamp": timestamp}
            return patch
        try:
            async with self._link.acquire("doorbell", USER_LOCK_WAIT_S) as conn:
                log = await conn.get_heart_rate_log()
        except ColmiRingApiClientBusyError:
            raise
        except ColmiRingApiClientError:
            LOGGER.debug(
                "Colmi ring %s did not answer the heart-rate doorbell read",
                self._ring_address,
            )
            return {}
        if not isinstance(log, hr.HeartRateLog):
            return {}
        heart_rate, heart_rate_timestamp, hr_entries, hr_zero = _hr_log_fragment(
            log, self._settings_cache
        )
        return {
            "heart_rate": heart_rate,
            "heart_rate_timestamp": heart_rate_timestamp,
            "hr_entries": hr_entries,
            "hr_zero_reading": hr_zero,
        }

    async def async_set_hrv_monitoring(self, enabled: bool) -> bool:
        """
        Write the all-day HRV monitoring preference.

        The ring answers the 0x38 write with the preference frame itself
        (an echo), so we trust that as confirmation and skip the read-back.
        The 5-minute reconcile poll will correct the cache if the ring
        somehow ignored the write. Returns the state the ring reports via
        the echo.
        """
        async with self._link.acquire("settings", USER_LOCK_WAIT_S) as conn:
            state = await conn.set_hrv_pref(enabled)
        self._hrv_pref_cache = state
        return state

    async def async_set_stress_monitoring(self, enabled: bool) -> bool:
        """
        Write the all-day stress monitoring preference.

        The ring answers the 0x36 write with the preference frame itself
        (an echo), so we trust that as confirmation and skip the read-back.
        The 5-minute reconcile poll will correct the cache if the ring
        somehow ignored the write. Returns the state the ring reports via
        the echo.
        """
        async with self._link.acquire("settings", USER_LOCK_WAIT_S) as conn:
            state = await conn.set_stress_pref(enabled)
        self._stress_pref_cache = state
        return state

    async def async_probe_connection(self) -> None:
        """
        Lightweight connection probe: connect, read battery, disconnect.

        Used by the config flow's credential test instead of a full poll.
        Proves the ring is reachable and speaks the Colmi protocol with a
        single command exchange (~2-5s) instead of the full 15+ command
        poll (~30-90s). Raises :class:`ColmiRingApiClientError` if the
        ring cannot be reached or does not answer.
        """
        async with self._link.acquire("probe", USER_LOCK_WAIT_S) as conn:
            await conn.get_battery()

    async def async_get_battery(self) -> dict[str, Any]:
        """Return battery level + charging state."""
        async with self._link.acquire("battery", USER_LOCK_WAIT_S) as conn:
            info = await conn.get_battery()
            return {
                "battery_level": info.battery_level,
                "charging": info.charging,
            }

    async def async_set_time(self, value: datetime) -> Any:
        """Sync the ring clock (required to interpret logged data)."""
        async with self._link.acquire("set-time", USER_LOCK_WAIT_S) as conn:
            return await conn.set_time(value)

    async def async_blink_twice(self) -> Any:
        """Trigger blink-twice on the ring."""
        async with self._link.acquire("blink", USER_LOCK_WAIT_S) as conn:
            return await conn.blink_twice()

    async def async_reboot(self) -> Any:
        """Reboot the ring."""
        async with self._link.acquire("reboot", USER_LOCK_WAIT_S) as conn:
            return await conn.reboot()

    async def async_take_spo2(self) -> dict[str, Any]:
        """
        Take an on-demand SpO2 measurement and return the median sample.

        Returns a dict with ``spo2`` (int %) and ``spo2_timestamp`` (aware
        datetime), or ``spo2`` = None if the ring produced no valid reading.
        """
        self._claim_measurement(MEASURE_SPO2)
        try:
            async with self._link.acquire("spo2", USER_LOCK_WAIT_S) as conn:
                samples = await conn.poll_real_time_reading(
                    real_time.RealTimeReading.SPO2
                )
        finally:
            self._measuring = None
        if not samples:
            return {"spo2": None, "spo2_timestamp": None}
        samples.sort()
        median = samples[len(samples) // 2]
        return {
            "spo2": median,
            "spo2_timestamp": datetime.now(tz=UTC),
        }

    async def async_take_heart_rate(self) -> dict[str, Any]:
        """
        Take an on-demand real-time heart-rate measurement.

        Returns a dict with ``heart_rate`` (int bpm) and ``heart_rate_timestamp``
        (aware datetime), or ``heart_rate`` = None if the ring produced no
        valid reading.
        """
        self._claim_measurement(MEASURE_HEART_RATE)
        try:
            async with self._link.acquire("live-hr", USER_LOCK_WAIT_S) as conn:
                samples = await conn.poll_real_time_reading(
                    real_time.RealTimeReading.HEART_RATE
                )
        finally:
            self._measuring = None
        if not samples:
            return {"heart_rate": None, "heart_rate_timestamp": None}
        samples.sort()
        median = samples[len(samples) // 2]
        return {
            "heart_rate": median,
            "heart_rate_timestamp": datetime.now(tz=UTC),
        }

    async def async_take_hrv(self) -> dict[str, Any]:
        """
        Take an on-demand real-time heart-rate-variability measurement.

        Returns a dict with ``hrv`` (int ms) and ``hrv_timestamp`` (aware
        datetime), or ``hrv`` = None if the ring produced no valid reading.
        """
        self._claim_measurement(MEASURE_HRV)
        try:
            async with self._link.acquire("hrv", USER_LOCK_WAIT_S) as conn:
                samples = await conn.poll_real_time_reading(
                    real_time.RealTimeReading.HRV
                )
        finally:
            self._measuring = None
        if not samples:
            return {"hrv": None, "hrv_timestamp": None}
        samples.sort()
        median = samples[len(samples) // 2]
        return {
            "hrv": median,
            "hrv_timestamp": datetime.now(tz=UTC),
        }

    # How often the stream watchdog inspects link/silence state.
    _STREAM_WATCHDOG_S = 5.0
    # Reconnect delay for a stream that died or could not open: starts short
    # and doubles per consecutive failure. The common causes (a poll still
    # finishing on the one link, a ring that needs a moment to settle) clear in
    # about a second, while a ring that genuinely refuses the stream should be
    # retried politely, not hammered every second for half an hour. The count
    # resets whenever a session opens successfully.
    _STREAM_RETRY_MIN_S = 1.0
    _STREAM_RETRY_MAX_S = 30.0

    # How long an honest stream is given to fall silent after the stop
    # request before the teardown escalates. Measured on an R09 (field probe
    # 2026-11, field log 2026-11-25): that firmware accepts the ``A1 02``
    # frame, goes quiet for it, and then keeps streaming - and blinking its
    # LEDs - until the ring is reset, while staying perfectly connectable
    # (it polled fine the whole time it was latched). Silence therefore
    # confirms a stop only on firmware that stops when it goes quiet; the
    # echo firmware is identified by its stream shape and always ends with a
    # reboot (see ``_confirm_motion_stopped``).
    _MOTION_STOP_GRACE_S = 5.0
    # A stream with a packet stamp this fresh at the window's end was still
    # reporting into the last breath of the grace period and counts as having
    # ignored the stop; both measured firmwares deliver RAW packets at least
    # a few times a second, so a live stream is always this recent.
    _MOTION_STOP_ALIVE_S = 1.0
    # Silence this long, with the session's listener still attached, confirms
    # the stop early instead of holding the link out the whole grace window.
    # Comfortably above the inter-packet gaps of both firmwares (~3/s on the
    # R02, ~4/s on the R09) so a live stream is never misread as stopped.
    _MOTION_STOP_SILENCE_S = 2.0
    # How long the stop frame is given to settle into the ring before the
    # echo firmware's guaranteed reboot follows it, so the two writes do not
    # race each other into the ring's parser.
    _MOTION_STOP_SETTLE_S = 0.5

    @asynccontextmanager
    async def _motion_stream(
        self, on_packet: Callable[[bytearray], None]
    ) -> AsyncIterator[MotionSession]:
        """
        Hold the link with RAW streaming on, until stopped.

        The RAW stream takes the shared link as an *exclusive* lease: it owns
        the ring's attention and its accelerometer outright, so transactions
        refuse fast for the duration (see ``MotionManager.holds_link``) and
        only the command exchange already in flight is waited out, hence the
        generous :data:`STREAM_LOCK_WAIT_S`. The lease holds the transaction
        lock for its whole life, which is also what lets the start/stop writes
        below go out directly without interleaving with anyone's packets.

        On a ring whose model is flagged ``supports_realtime_motion``, the
        session drives the timed raw stream on ``0x69`` instead of RAW mode
        on ``0xA1`` - same lease, watchdog and teardown, different frames,
        chosen once at client construction from the ring's model name (see
        :func:`const.supports_realtime_motion_stream`).

        The RAW stream deliberately does *not* also arm the ring's on-device
        wave detector. Measured on an R02 with the ATC RF03 Writer web tool,
        camera mode (``02 04``) runs on its own with no stream and reports one
        ``02 02`` packet per wave, but no wave report was ever seen while RAW
        mode had the accelerometer - the two features read the same sensor and
        one firmware appears to serve only at a time. So arming it here bought
        nothing; it has its own session now, see :meth:`_wave_session`.
        """
        realtime = self._motion_stream_realtime
        # Which command byte carries this ring's stream: the session listens
        # on it, and the closing log line counts the stream by it.
        stream_cmd = motion.CMD_REALTIME_STREAM if realtime else motion.CMD_RAW_MODE
        async with self._link.hold(
            "motion stream", exclusive=True, wait_s=STREAM_LOCK_WAIT_S
        ) as conn:
            session = MotionSession(conn)
            tally = _StreamTally()
            # Observe the whole link, not just the command bytes we listen for:
            # if the firmware streams on a byte other than the one we chose,
            # the tally still shows packets arriving, which is a different
            # diagnosis and a different fix. Cleared on the way out because the
            # shared link outlives this session and must not keep counting for
            # a tally that is already logged.
            conn.observer = tally.add
            listener = (
                self._make_realtime_stream_listener(session, on_packet)
                if realtime
                else self._make_packet_listener(session, on_packet)
            )
            conn.add_listener(stream_cmd, listener)
            conn.touch_motion()
            await conn.start_motion_stream(realtime=realtime)
            watchdog = asyncio.create_task(
                self._watch_stream(session, realtime=realtime)
            )
            try:
                # Every exit path (including an exception raised inside the
                # body) runs the teardown below while the lease still holds
                # the transaction lock, so the stop write cannot race a
                # transaction starting right behind our release.
                yield session
            finally:
                watchdog.cancel()
                with suppress(asyncio.CancelledError):
                    await watchdog
                # The stop request and its confirmation run before anything
                # else here because both need what the rest of this teardown
                # gives back: the listener still attached (the confirmation
                # reads the packet stamps the listener makes), the tally
                # still counting (the confirmation tells the firmware's
                # character from what the stream sent) and the lease still
                # holding the link (the escalation reboots over it).
                await self._confirm_motion_stopped(conn, tally, realtime=realtime)
                conn.remove_listener(stream_cmd, listener)
                conn.observer = None
                self._log_stream_session(session, tally)

    async def _confirm_motion_stopped(
        self, conn: _RingConnection, tally: _StreamTally, *, realtime: bool = False
    ) -> None:
        """
        Send the RAW-stop request and make sure the stream actually ended.

        The stop request is a request, never a result, and what counts as
        confirming it depends on the firmware - which the stream itself
        identifies, by whether it echoes a fourth packet kind (``0xA1/5``)
        alongside the three every other stream sends per tick:

        - Firmware that streams three kinds per tick (measured on an R02)
          stops sending when it stops streaming. Silence from the session's
          own listener - it stamps ``last_motion`` on every RAW packet -
          therefore confirms the stop early; traffic still arriving when the
          grace window expires is a stream that ignored the request, and is
          ended with a reboot over the still-held lease.

        - Firmware that streams four (measured on an R09) goes quiet for the
          ``A1 02`` frame without honouring it: the field log of 2026-11-25
          shows its notification stream falling silent inside the grace
          window while the LEDs ran on until the ring was reset. Nothing
          readable over the link - battery queries keep answering, the ring
          stays connectable - tells that silenced latch apart from a real
          stop, so on this firmware silence confirms nothing and the stream
          ends with the reboot unconditionally.

        - Firmware on R10/R11/R12 (``needs_reboot_on_motion_stop``) wedges
          when the motion stream is stopped normally: field data (2026-12-13)
          confirms the stream works for over a minute via ESPHome proxies,
          but stopping it bricks the ring (LEDs stuck, BLE unconnectable
          until charged). For these models, skip the stop frames entirely
          and reboot immediately to reset the ring's state machine.

        A session that never delivered packets matches no fingerprint and
        earns no reboot. A link that died during the wait ends the question
        early: there is nothing left to confirm, or to reboot through. A
        stopped stream logs nothing; the echo firmware's routine reboot logs
        at DEBUG; only a reboot write that fails to reach the ring logs
        above that.

        ``realtime`` sends the timed stream's stop frame instead - ``69 06
        04``, measured on the ring to honour it where the RAW stop latches -
        and keeps the same verdict logic: the ``0xA1/5`` fingerprint above
        cannot match a session that streamed on ``0x69``, so that path falls
        straight into the silence-or-reboot loop, which is what a
        25 Hz stream with a firmware-honoured stop needs anyway.
        """
        # R10/R11/R12 hack: skip the stop frames entirely and reboot
        # immediately. The normal A1 02 / 69 06 04 stops wedge these rings.
        if self._needs_reboot_on_stop:
            LOGGER.debug(
                "Colmi ring %s model requires reboot on motion stop (R10/R11/R12"
                " wedge hack); skipping stop frames",
                self._ring_address,
            )
            if not conn.dead.is_set():
                await asyncio.sleep(self._MOTION_STOP_SETTLE_S)
                await self._reboot_to_end_stream(conn)
            return

        await conn.stop_motion_stream(realtime=realtime)
        if tally.saw(motion.CMD_RAW_MODE, 0x05):
            # The 0xA1/5 echo: this firmware's silence is the one thing it
            # cannot be trusted for, so there is no verdict to wait for -
            # let the stop frame settle onto the wire, then reboot anyway.
            if not conn.dead.is_set():
                LOGGER.debug(
                    "Colmi ring %s falls silent for the RAW-stop request"
                    " without honouring it (the 0xA1/5 echo firmware); ending"
                    " the stream with a reboot",
                    self._ring_address,
                )
                await asyncio.sleep(self._MOTION_STOP_SETTLE_S)
                await self._reboot_to_end_stream(conn)
            return
        deadline = time.monotonic() + self._MOTION_STOP_GRACE_S
        while not conn.dead.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            last = conn.last_motion
            if last is not None and (
                time.monotonic() - last >= self._MOTION_STOP_SILENCE_S
            ):
                # Sustained silence with the listener still attached: the
                # stream is stopped; no need to hold the link any longer.
                break
            waiter = asyncio.ensure_future(conn.dead.wait())
            try:
                # A short poll rather than sleeping out ``remaining``: the
                # silence verdict above needs re-checking as packets stop.
                await asyncio.wait({waiter}, timeout=min(remaining, 0.5))
            finally:
                # ``asyncio.wait`` leaves the waiter running on timeout; tidy
                # it up so no task outlives this loop (see ``_watch_stream``).
                if not waiter.done():
                    waiter.cancel()
        if conn.dead.is_set():
            return
        last = conn.last_motion
        if last is not None and last > time.monotonic() - self._MOTION_STOP_ALIVE_S:
            LOGGER.warning(
                "Colmi ring %s was still streaming %.0fs after the RAW-stop"
                " request (this firmware ignores it); rebooting the ring over"
                " the open link to end the stream",
                self._ring_address,
                self._MOTION_STOP_GRACE_S,
            )
            await self._reboot_to_end_stream(conn)

    async def _reboot_to_end_stream(self, conn: _RingConnection) -> None:
        """
        End a stream the ring will not stop by rebooting over the open lease.

        The one software teardown confirmed to survive a latched stream. A
        link that died first leaves nothing to write through; a write that
        does not reach the ring is the only outcome worth telling the user
        about, since the stream - and the blinking - then outlive the
        session.
        """
        if conn.dead.is_set():
            return
        try:
            await conn.reboot()
        except ColmiRingApiClientError:
            LOGGER.warning(
                "Colmi ring %s motion stream is stuck and the reboot write"
                " did not reach the ring; the stream may run until the"
                " ring is reset",
                self._ring_address,
            )

    @asynccontextmanager
    async def _wave_session(
        self, on_packet: Callable[[bytearray], None]
    ) -> AsyncIterator[WaveSession]:
        """
        Hold the link with the ring's own wave detector armed.

        This is the session behind the Wave Detection switch, and it exists
        because a BLE notification only reaches a central that is connected at
        that moment: a wave reported while we are disconnected is simply lost.
        Under the shared link that no longer means *owning* the link, though:
        the lease is shared, so heart-rate polling keeps interleaving with the
        wave listening, and the wave reports themselves need no lock at all -
        they are notifications the listener picks off the link whenever they
        arrive. Only the ``02 04``/``02 06`` writes are locked exchanges (via
        :meth:`SharedLink.gate`) so they cannot interleave with a poll.

        The listener goes in *before* the ``02 04`` write so that a ring which
        does answer the enable cannot have its reply fall on the floor, and the
        matching ``02 06`` goes out on every exit path: the ring remembers the
        setting after we disconnect, so leaving it armed would keep its detector
        running - and costing battery - for as long as the ring is worn.

        No silence timeout, unlike the RAW stream: this session is *expected* to
        hear nothing between waves, which may be hours.
        """
        async with self._link.hold(
            "wave detection", exclusive=False, wait_s=STREAM_LOCK_WAIT_S
        ) as conn:
            session = WaveSession(conn)
            tally = _StreamTally()
            # Same reasoning as the RAW stream: the tally answers "did the ring
            # send nothing, or did it send on a byte we do not listen to?", and
            # only an observer over the whole link can tell those apart. It is
            # cleared on the way out because the shared link outlives this
            # session and must not tally packets for a logged-and-done tally.
            conn.observer = tally.add
            listener = self._make_packet_listener(session, on_packet)
            conn.add_listener(motion.CMD_CAMERA_GESTURE, listener)
            conn.touch_motion()
            async with self._link.gate("wave arm"):
                armed = await conn.set_camera_gesture(True)
            if not armed:
                # The write did not reach the ring. Listening anyway would
                # hold the link open and report nothing, so end the session
                # and let the retry loop (then the switch) deal with it.
                session.request_stop("unarmed")
            watchdog = asyncio.create_task(self._watch_link(session))
            try:
                yield session
            finally:
                watchdog.cancel()
                with suppress(asyncio.CancelledError):
                    await watchdog
                conn.remove_listener(motion.CMD_CAMERA_GESTURE, listener)
                conn.observer = None
                self._log_wave_session(session, tally, armed)
                try:
                    async with self._link.gate("wave disarm"):
                        await conn.set_camera_gesture(False)
                except ColmiRingApiClientError:
                    # Best-effort: the link may already be gone (which is why
                    # this session ended), and then there is nothing to disarm.
                    LOGGER.debug(
                        "Could not send the wave-disarm write to ring %s",
                        self._ring_address,
                    )

    def _log_wave_session(
        self, session: WaveSession, tally: _StreamTally, armed: bool
    ) -> None:
        """Report what a finished wave session saw, and whether it could work."""
        lived = f"{time.monotonic() - session.started_at:.1f}s"
        reason = session.reason or "ABORTED (never stopped by anyone)"
        reports = tally.count_for(motion.CMD_CAMERA_GESTURE)
        if not armed:
            LOGGER.info(
                "Colmi ring %s wave detection closed after %s (%s): the ring"
                " never accepted the enable write (02 04), so no wave could be"
                " reported",
                self._ring_address,
                lived,
                reason,
            )
            return
        if reports:
            LOGGER.debug(
                "Colmi ring %s wave detection closed (%s, after %s): %d"
                " camera-gesture notification(s), %d total: %s",
                self._ring_address,
                reason,
                lived,
                reports,
                tally.count,
                tally.describe(),
            )
            return
        # INFO because "the switch is on but nothing ever fires" is the question
        # this answers, and a session that reported nothing after being armed is
        # the evidence that this firmware does not announce the gesture.
        LOGGER.info(
            "Colmi ring %s wave detection closed after %s (%s) with %d"
            " notification(s) and none of them a wave report (0x%02X/02): %s."
            " If you waved during this session, this firmware probably does"
            " not report the on-device gesture",
            self._ring_address,
            lived,
            reason,
            tally.count,
            motion.CMD_CAMERA_GESTURE,
            tally.describe(),
        )

    @asynccontextmanager
    async def _touch_session(
        self, on_packet: Callable[[bytearray], None]
    ) -> AsyncIterator[TouchSession]:
        """
        Hold the link with the ring's touch input on and its reports subscribed.

        This is the session behind the (R08-only) Touch Control switch. It is a
        shared lease like the wave listener - touch reports are notifications, so
        nothing about *listening* needs the link to itself - but opening it is a
        three-step ritual that has to happen in this order, measured on an R08:

        1. the UART ``3B 02`` enable, confirmed by the ring echoing the frame;
        2. the HID handshake (``2a4c`` bounce, ``2a4e = 01``), because the ring
           boots in Boot protocol and refuses a CCCD write until it is moved to
           Report protocol;
        3. the ``start_notify`` on the resolved Report characteristic.

        Subscribing first is refused, and a refused subscription is silent, so a
        session that inverted steps 2 and 3 would look exactly like firmware
        without touch. Step 2 is redone on *every* connection for the same
        reason: the ring forgets it on reconnect.

        The observer goes in before step 1 so the enable echo and any report that
        arrives immediately cannot fall on the floor, and it is cleared on every
        exit path: the shared link outlives this session, and leaving the tap in
        place would count reports for a logged-and-done tally. The matching
        ``3B 01`` goes out on every exit path too, because the ring keeps
        listening for touches (and keeps powering the capacitive sensor) until
        told otherwise.

        No silence timeout, like the wave listener: silence here means the ring
        is in nobody's hand, which is the normal case for hours at a time.

        While the session is open it also listens for the ring's own news on
        command ``3B`` (see :func:`r08.parse_touch_notice`). A sleep/wake
        notice is logged and otherwise ignored - an *enabled* surface idling
        between touches is normal life, not a disable, and the one thing that
        must never happen is the switch going off because the surface dozed.
        An unasked ``3B 02 01 00 00`` is the opposite: under both upstream
        readings of that frame, touch is no longer delivering reports, so the
        session ends with reason ``"firmware-off"`` (not a retry reason) and
        the switch stops claiming a touch the ring has given up. The listener
        comes off before the teardown's own disable write, so the echo of that
        write is never mistaken for news.
        """
        app_type, sleep_minutes = self._touch_config or (
            r08.TOUCH_APP_TYPE_MEDIA,
            r08.DEFAULT_TOUCH_SLEEP_MINUTES,
        )
        async with self._link.hold(
            "touch control", exclusive=False, wait_s=STREAM_LOCK_WAIT_S
        ) as conn:
            # Not inside a gate: descriptor reads are a handful of small GATT
            # reads on attributes the UART exchange never touches, and one of
            # them is expected to fail on purpose. Holding the transaction lock
            # across them would queue polls behind a session-opening scan.
            # Settle first: ``hold`` may have just opened this link, and a
            # drop in the first second is the observed failure mode.
            await asyncio.sleep(TOUCH_CONNECT_SETTLE_S)
            report_char = await conn.resolve_touch_report_char()
            session = TouchSession(conn, report_char)
            counts = _TouchCounts()
            listener = self._make_packet_listener(session, on_packet)

            def on_report(packet: bytearray) -> None:
                counts.add(packet)
                # Only reports are forwarded. The observer sits above the link's
                # length filter, so it also sees the UART frames this ring has
                # been observed multiplexing onto the report characteristic; the
                # touch caller has no use for those, and neither has the
                # gesture-detecting manager above it.
                if len(packet) == r08.TOUCH_REPORT_LEN:
                    listener(packet)

            notice_listener = self._make_touch_notice_listener(session)

            # Everything that can raise from here on runs inside the try below.
            # The observer is already installed by now, so a session that dies
            # part-way through opening - a refused handshake, a busy gate -
            # would otherwise leave its tap attached to a link this session does
            # not own, counting reports for a tally that was never logged.
            conn.touch_observer = on_report
            # Registered before the enable goes out so no notice can slip
            # through between arming and listening; the enable's own echo
            # classifies as a config frame and is ignored by design.
            conn.add_listener(r08.CMD_TOUCH_CONTROL, notice_listener)
            # Set before anything can raise, so the teardown can always log a
            # real reason rather than tripping over an unbound name.
            armed = "unwritten"
            subscribed = False
            watchdog: asyncio.Task[None] | None = None
            try:
                async with self._link.gate("touch arm"):
                    armed = await conn.set_touch_control(
                        True, app_type=app_type, sleep_minutes=sleep_minutes
                    )
                if armed != "armed":
                    # No point subscribing to a report the ring was never told to
                    # send: that would hold the link open and report nothing. The
                    # reason is the session's closing reason, so the retry loop
                    # can tell a link that dropped the write from firmware that
                    # ignored it - only the former is worth another connection.
                    session.request_stop(armed)
                else:
                    async with self._link.gate("touch handshake"):
                        await conn.hid_touch_handshake()
                        await conn.start_touch_notify(report_char)
                    subscribed = True
                watchdog = asyncio.create_task(self._watch_link(session))
                yield session
            finally:
                if watchdog is not None:
                    watchdog.cancel()
                    with suppress(asyncio.CancelledError):
                        await watchdog
                conn.touch_observer = None
                # Off *before* the disarm write below, so the echo of our own
                # ``3B 02 01`` can never arrive while this session is still
                # listening and be read as the firmware disabling touch.
                conn.remove_listener(r08.CMD_TOUCH_CONTROL, notice_listener)
                # Only what was actually subscribed gets unsubscribed, and by the
                # characteristic object rather than the UUID: four declarations
                # share the UUID, so unsubscribing whichever one the stack finds
                # first leaves the real one live on the ring.
                if subscribed:
                    await conn.stop_touch_notify(report_char)
                self._log_touch_session(session, counts, armed)
                try:
                    async with self._link.gate("touch disarm"):
                        await conn.set_touch_control(False)
                except ColmiRingApiClientError:
                    # Best-effort: the link may already be gone (which is often
                    # why this session ended), and then there is nothing to arm.
                    LOGGER.debug(
                        "Could not tell ring %s to turn touch control off",
                        self._ring_address,
                    )

    def _make_touch_notice_listener(
        self, session: TouchSession
    ) -> Callable[[bytearray], None]:
        """
        Build the listener for the ring's own touch-state frames.

        Split out of :meth:`_touch_session` only because that function is a
        session-opening ritual worth keeping short; everything about the
        behaviour lives here.

        A ``3B 02`` frame can only be news while a session is open, because the
        sole ``3B`` write of an open session is the ``02 00`` enable config:
        anything shaped like a sleep, wake or off notice was not asked for. (The
        previous session's teardown echo is the one exception, and it can only
        reach a session in its first seconds - see the grace below.)
        """

        def on_touch_notice(packet: bytearray) -> None:
            notice = r08.parse_touch_notice(packet)
            if notice is None:
                # ``3B 02 00`` is our own enable echo, expected and dull; any
                # other unclassifiable touch frame is worth naming.
                if packet[2] != r08.SUB_TOUCH_CONFIG:
                    LOGGER.debug(
                        "Colmi ring %s sent a touch frame this session cannot"
                        " classify: %s",
                        self._ring_address,
                        packet.hex(" "),
                    )
                return
            if notice in (r08.TOUCH_NOTICE_SLEEP, r08.TOUCH_NOTICE_WAKE):
                # Informational on purpose. Sleeping and waking is what an
                # *enabled* touch does between touches; the session, the lease
                # and the switch all stay exactly as they are, and the next
                # touch wakes the surface by itself.
                LOGGER.info(
                    "Colmi ring %s touch surface %s (%s); touch control is"
                    " still enabled and the session stays open",
                    self._ring_address,
                    (
                        "went to sleep"
                        if notice == r08.TOUCH_NOTICE_SLEEP
                        else "woke up"
                    ),
                    packet.hex(" "),
                )
                return
            # ``r08.TOUCH_NOTICE_OFF``: the ring disabled its own touch.
            lived = time.monotonic() - session.started_at
            if lived < TOUCH_ECHO_TIMEOUT_S:
                # Too soon after opening to be news: this is the one shape a
                # still-in-flight echo of the *previous* session's disable
                # write could take. A genuine firmware disable that soon after
                # arming has no known trigger, so guessing "echo" is the safe
                # direction - the next notice answers.
                LOGGER.debug(
                    "Colmi ring %s touch-off frame %.1fs after opening the"
                    " session (%s): treated as the previous teardown's echo,"
                    " not the firmware disabling touch",
                    self._ring_address,
                    lived,
                    packet.hex(" "),
                )
                return
            LOGGER.warning(
                "Colmi ring %s turned its own touch control off while this"
                " session was open (%s); closing the session so the switch"
                " stops claiming a touch the ring no longer has",
                self._ring_address,
                packet.hex(" "),
            )
            session.request_stop("firmware-off")

        return on_touch_notice

    def _log_touch_session(
        self, session: TouchSession, counts: _TouchCounts, armed: str
    ) -> None:
        """Report what a finished touch session saw, and whether it could work."""
        lived = f"{time.monotonic() - session.started_at:.1f}s"
        reason = session.reason or "ABORTED (never stopped by anyone)"
        if armed != "armed":
            # INFO: this is the line that answers "I turned it on and nothing
            # happens", and it names which kind of failure it was - "unwritten"
            # is a link problem, "no-echo" means this firmware has no such
            # command and no amount of retrying will teach it one.
            LOGGER.info(
                "Colmi ring %s touch control closed after %s (%s): the ring"
                " never acknowledged the enable command (%s), so no gesture could"
                " be reported",
                self._ring_address,
                lived,
                reason,
                armed,
            )
            return
        unnamed = ", ".join(
            f"bit 0.{bit} x{num}" for bit, num in counts.unknown_usages.most_common(5)
        )
        if reason == "firmware-off":
            # The ring disabled its own touch mid-session (the WARNING at the
            # notice says so). Silence since then is *explained*, so the two
            # branches below - which both blame the firmware for never
            # reporting touches - would be the wrong verdict here.
            LOGGER.info(
                "Colmi ring %s touch control closed after %s (%s): %d report(s)"
                " before the ring disabled its own touch: %s%s",
                self._ring_address,
                lived,
                reason,
                counts.reports,
                counts.describe(),
                f"; unnamed usages: {unnamed}" if unnamed else "",
            )
            return
        if counts.reports:
            LOGGER.debug(
                "Colmi ring %s touch control closed (%s, after %s): %d"
                " report(s) + %d release(s), %d gesture(s): %s%s",
                self._ring_address,
                reason,
                lived,
                counts.reports,
                counts.releases,
                counts.events,
                counts.describe(),
                f"; unnamed usages: {unnamed}" if unnamed else "",
            )
            return
        # INFO, for the same reason as the wave session's equivalent: a session
        # that was armed, subscribed and alive yet heard not even a *release*
        # report is the evidence that this firmware does not report touches.
        LOGGER.info(
            "Colmi ring %s touch control closed after %s (%s) with %d report(s)"
            " and none of them a touch: %s%s. If you touched the ring during this"
            " session, this firmware probably does not report the gesture",
            self._ring_address,
            lived,
            reason,
            counts.releases,
            counts.describe(),
            f"; unnamed usages: {unnamed}" if unnamed else "",
        )

    @staticmethod
    async def _watch_link(session: _LinkSession) -> None:
        """
        Close the session when the link drops.

        The wave listener's only failure mode. The RAW stream's silence rule is
        deliberately absent: here, silence means "no waves", not "broken".
        """
        await session.conn.dead.wait()
        session.request_stop("disconnected")

    def _log_stream_session(self, session: MotionSession, tally: _StreamTally) -> None:
        """
        Report what a finished stream session actually saw.

        The question this answers is whether the ring ever answered the RAW
        command, and there are three answers worth telling apart: packets did
        arrive on 0xA1 (the stream works), packets arrived but on other command
        bytes (our guess of ``CMD_RAW_MODE`` is wrong, which is a decoder fix,
        not a connection fix), or nothing arrived at all (the firmware is not
        streaming, or refused and dropped the link). The last two are logged at
        INFO because they are the ones worth reading without DEBUG enabled.
        """
        lived = f"{time.monotonic() - session.started_at:.1f}s"
        # No reason means nobody asked this session to stop, so it did not end on
        # its own: something unwound it (an exception, or a cancelled task). Saying
        # "stopped" there sends the reader looking at the ring for a teardown we
        # caused ourselves, which is exactly how a 2 ms session read as "the ring
        # refuses to stream".
        reason = session.reason or "ABORTED (never stopped by anyone)"
        stream_cmd = (
            motion.CMD_REALTIME_STREAM
            if self._motion_stream_realtime
            else motion.CMD_RAW_MODE
        )
        stream_count = tally.count_for(stream_cmd)
        if stream_count:
            LOGGER.debug(
                "Colmi ring %s motion stream closed (%s, after %s): %d"
                " stream notification(s), %d notification(s) total: %s",
                self._ring_address,
                reason,
                lived,
                stream_count,
                tally.count,
                tally.describe(),
            )
            return
        LOGGER.info(
            "Colmi ring %s motion stream closed after %s (%s) with %d"
            " notification(s) of which none were stream packets (0x%02X): %s",
            self._ring_address,
            lived,
            reason,
            tally.count,
            stream_cmd,
            tally.describe(),
        )

    @staticmethod
    def _make_packet_listener(
        session: _LinkSession,
        on_packet: Callable[[bytearray], None],
    ) -> Callable[[bytearray], None]:
        """Wrap the caller's callback so the link is marked active on traffic."""

        def listener(packet: bytearray) -> None:
            session.conn.touch_motion()
            on_packet(packet)

        return listener

    def _make_realtime_stream_listener(
        self,
        session: _LinkSession,
        on_packet: Callable[[bytearray], None],
    ) -> Callable[[bytearray], None]:
        """
        Like :meth:`_make_packet_listener`, for a listener registered on 0x69.

        The timed raw stream shares its command byte with the heart-rate and
        SpO2 real-time replies (see :mod:`colmi_codec.real_time`), so only
        type-13 packets count as stream traffic. That filtering is not
        cosmetic: the stop confirmation watches how recently the listener
        last stamped the link, and a stray non-stream packet on 0x69 would
        keep a stream the ring already stopped looking alive. (The stream
        holds the link exclusively, so real measurements cannot actually
        overlap a session; this guards the teardown, where the stop frame's
        own reply traffic arrives.)
        """

        def listener(packet: bytearray) -> None:
            if len(packet) < 2 or packet[1] != motion.REALTIME_STREAM_TYPE:
                return
            session.conn.touch_motion()
            on_packet(packet)

        return listener

    async def _watch_stream(
        self, session: MotionSession, *, realtime: bool = False
    ) -> None:
        """
        Close the session if the link drops or the stream stops reporting.

        The disconnect check wakes on the connection's own event rather than
        waiting for the next sweep, so a dropped link is noticed (and retried)
        within a second instead of up to :data:`_STREAM_WATCHDOG_S` later -
        relevant when the ring is dropped by something else on the link.

        The silence sweep only guards the ``0xA1`` RAW stream. The R09-family
        timed raw stream (``realtime``) is motion-gated: field captures
        (2026-11-29) show it deliver ~20 Hz under the arm but fall to a couple
        of packets when still, so silence on this firmware is "the hand is
        quiet", not a dead session, and the 30 s ``silent`` close would tear a
        healthy stream down every time the ring stops moving. ``0xA1`` keeps
        the sweep because a RAW stream that goes silent really is dead: a ring
        that answers the command but never yields a sample is the failure that
        looks like a silent ring, and without it the session would sit open
        forever publishing nothing.
        """
        while True:
            dead_waiter = asyncio.ensure_future(session.conn.dead.wait())
            try:
                await asyncio.wait({dead_waiter}, timeout=self._STREAM_WATCHDOG_S)
            finally:
                # ``asyncio.wait`` leaves the waiter running on both timeout and
                # cancellation; tidy it up so no task outlives this loop.
                if not dead_waiter.done():
                    dead_waiter.cancel()
            # The event is inspected directly rather than via ``done``: a lost
            # wake-up then costs at most one watchdog sweep, not the session.
            if session.conn.dead.is_set():
                session.request_stop("disconnected")
                return
            if realtime:
                # Silence is this stream's resting state, not a fault; only a
                # dropped link ends it (checked above). The ring's own duration
                # timer is the backstop for a session the user forgot to stop.
                continue
            last = session.conn.last_motion
            if (
                last is not None
                and time.monotonic() - last > MOTION_STREAM_SILENCE_TIMEOUT_S
            ):
                session.request_stop("silent")
                return

    async def async_stream_motion(
        self,
        on_packet: Callable[[bytearray], None],
        should_run: Callable[[], bool],
        on_session: Callable[[MotionSession], None] | None = None,
    ) -> str | None:
        """
        Run motion-stream sessions, restarting them while still wanted.

        ``on_packet`` receives every RAW/gesture notification, ``should_run`` is
        polled before each (re)connect and is what ends the loop when the user
        turns the stream off. Returns the reason the stream finally stopped, or
        ``None`` if it never managed to stay open. See :meth:`_run_sessions` for
        when a failure is retried and when it ends the loop.
        """
        return await self._run_sessions(
            _SessionKind(
                label="motion stream",
                opener=self._motion_stream,
                retry_reasons=("disconnected", "silent"),
            ),
            on_packet,
            should_run,
            on_session,
        )

    async def async_listen_waves(
        self,
        on_packet: Callable[[bytearray], None],
        should_run: Callable[[], bool],
        on_session: Callable[[WaveSession], None] | None = None,
    ) -> str | None:
        """
        Run wave-listener sessions, restarting them while still wanted.

        The motion stream's loop over the wave session. What differs is which
        closing reasons mean "worth another try": silence is this session's
        normal state, so only a dropped link or a ring that refused the ``02 04``
        enable is retried.
        """
        return await self._run_sessions(
            _SessionKind(
                label="wave detection",
                opener=self._wave_session,
                # Silence is normal here, so it is not a reason to reconnect. A
                # ring that refused the enable might just have been busy, and the
                # retry budget bounds how often we ask.
                retry_reasons=("disconnected", "unarmed"),
            ),
            on_packet,
            should_run,
            on_session,
        )

    async def async_listen_touches(
        self,
        on_packet: Callable[[bytearray], None],
        should_run: Callable[[], bool],
        on_session: Callable[[TouchSession], None] | None = None,
        *,
        app_type: int = r08.TOUCH_APP_TYPE_MEDIA,
        sleep_minutes: int = r08.DEFAULT_TOUCH_SLEEP_MINUTES,
    ) -> str | None:
        """
        Run touch-listener sessions, restarting them while still wanted.

        The wave listener's loop over the touch session. Two things are
        different enough to be worth saying:

        The options travel through :attr:`_touch_config` rather than as opener
        arguments, because ``_SessionKind.opener`` is a one-argument contract
        shared with the other two kinds of session. Stashing them here keeps
        that contract intact and also means a session reopened by the retry loop
        re-arms with the frame the user last asked for, not a default.

        ``"no-echo"`` is deliberately *not* a retry reason. A ring that takes the
        enable frame and answers nothing is telling us it has no such command;
        reconnecting cannot add a command to its firmware, and burning 180 s of
        retries on it only delays polling resuming.

        Callers must gate this on :func:`ring_identity.ring_has_touch`: on a
        ring without the HID report characteristics this fails at session open,
        and would spend its whole retry budget finding out what the model name
        already said.
        """
        self._touch_config = (app_type, sleep_minutes)
        return await self._run_sessions(
            _SessionKind(
                label="touch control",
                opener=self._touch_session,
                # Silence is normal here, so it never closes a session; a
                # dropped link is retried, and so is an enable write that never
                # reached the ring, which may just have been a busy moment.
                retry_reasons=("disconnected", "unwritten"),
            ),
            on_packet,
            should_run,
            on_session,
        )

    async def _run_sessions(
        self,
        kind: _SessionKind[_SessionT],
        on_packet: Callable[[bytearray], None],
        should_run: Callable[[], bool],
        on_session: Callable[[_SessionT], None] | None = None,
    ) -> str | None:
        """
        Hold one kind of session open, reopening it while it is wanted.

        Shared by the motion stream, the wave listener and the touch listener:
        they differ only in how the session is opened and in which closing
        reasons are worth another attempt, but all three hold the ring's single
        link for their whole life, so all three owe the host the same courtesy
        about retrying and about knowing when to stop.

        A session that drops or cannot open is retried with a doubling delay
        (:data:`_STREAM_RETRY_MIN_S` up to :data:`_STREAM_RETRY_MAX_S`) for as
        long as :data:`_STREAM_GIVEUP_S`, rather than giving up at the first
        failure. Turning the switch off on the very first error made every brief
        hiccup look like a broken feature, and it also threw away the evidence: a
        session that dies on every attempt at 1 s, 2 s, 4 s intervals reports
        that pattern, where a single attempt reports nothing useful. The budget
        is bounded because while it burns the manager still believes this session
        owns the ring and pauses polling; an unrecoverable failure has to end with
        polling resuming and the switch off. A session that opens at all resets
        the budget.

        Failures are reported by return value rather than raised: a session that
        cannot start should let the caller log one line and mark its switch off,
        not raise out of a service call.
        """
        failing_since: float | None = None
        delay = self._STREAM_RETRY_MIN_S
        while should_run():
            # Declared here so a failed opener entry cannot leave the previous
            # attempt's session visible to the stability check below.
            session: _SessionT | None = None
            try:
                async with kind.opener(on_packet) as session:
                    self._arm_session(session, on_session)
                    reason = await session.wait_stopped()
                # Only a session that stayed up counts as a success for retry
                # accounting. Resetting the budget the moment a session *opens*
                # means a fault that reproduces every time (a session that dies two
                # milliseconds after opening, say) restarts the budget on every
                # attempt and so retries at the minimum delay forever - while the
                # manager believes this session owns the ring and keeps polling
                # paused. Requiring a real lifetime lets the budget run out and the
                # switch go off.
                if self._session_lived(session) >= self._STREAM_STABLE_S:
                    failing_since = None
                    delay = self._STREAM_RETRY_MIN_S
            except ColmiRingApiClientError as err:
                # WARNING, not DEBUG: this is the line explaining why the
                # stream is not up yet, and it now repeats per attempt on
                # purpose - the attempt count and the error text together are
                # the evidence for *why* (busy vs. out of range vs. no UART
                # service all look different here).
                LOGGER.warning(
                    "Colmi ring %s %s could not start: %s",
                    self._ring_address,
                    kind.label,
                    err,
                )
                if await self._stream_pause(should_run, failing_since, delay):
                    failing_since, delay = self._next_retry(failing_since, delay)
                    continue
                return None
            except asyncio.CancelledError:
                # A session abandoned this way reports "closed (stopped)" with no
                # reason, because cancellation unwinds the ``async with`` without
                # ever setting one. Without this line that case is indistinguishable
                # from the ring refusing to serve us, so say it out loud before
                # handing the cancellation back to whoever started it.
                LOGGER.warning(
                    "Colmi ring %s %s task was cancelled while the session was"
                    " open (reload, shutdown, or a cancelled task)",
                    self._ring_address,
                    kind.label,
                )
                raise
            except Exception:  # noqa: BLE001
                # Anything else that escapes the session - including a fault in the
                # caller's own arming callback, which runs inside the transport -
                # used to propagate silently into the stream task, where it was
                # logged under a different logger than this integration's. That is
                # what "the switch turns itself off a moment after enabling" looked
                # like from the inside: a clean teardown, no reason, no retry, and
                # nothing in this component's log explaining it.
                #
                # The traceback is logged once; a fault that reproduces on every
                # attempt gets one line per retry rather than a stack each time.
                if failing_since is None:
                    LOGGER.exception(
                        "Colmi ring %s %s aborted while the session was open;"
                        " closing it and retrying",
                        self._ring_address,
                        kind.label,
                    )
                else:
                    LOGGER.warning(
                        "Colmi ring %s %s aborted again (see the traceback from"
                        " the first attempt)",
                        self._ring_address,
                        kind.label,
                    )
                if await self._stream_pause(should_run, failing_since, delay):
                    failing_since, delay = self._next_retry(failing_since, delay)
                    continue
                return None
            # A session that died on its own is worth retrying only while the
            # user still wants it; a user-requested stop is final, and so is any
            # reason the caller knows cannot be fixed by reconnecting.
            if reason in kind.retry_reasons and should_run():
                if await self._stream_pause(should_run, failing_since, delay):
                    LOGGER.info(
                        "Colmi ring %s %s ended (%s); reconnecting in %.0fs",
                        self._ring_address,
                        kind.label,
                        reason,
                        delay,
                    )
                    failing_since, delay = self._next_retry(failing_since, delay)
                    continue
                LOGGER.warning(
                    "Colmi ring %s %s keeps ending (%s); giving up after %.0fs"
                    " of retries",
                    self._ring_address,
                    kind.label,
                    reason,
                    self._STREAM_GIVEUP_S,
                )
                return None
            return reason
        return None

    # Total time to keep retrying a stream that never stays open before
    # declaring it unworkable and letting the switch go off.
    _STREAM_GIVEUP_S = 180.0

    # How long a session must survive to count as a working stream, and so to
    # reset the retry budget. Anything shorter is the failure this loop exists to
    # chase, not evidence that the ring streams.
    _STREAM_STABLE_S = 10.0

    @staticmethod
    def _arm_session(
        session: _SessionT,
        on_session: Callable[[_SessionT], None] | None,
    ) -> None:
        """
        Hand the open session to the caller, and say so if the arming fails.

        The callback arms the session (listeners, timers, the gesture detector). A
        fault there used to propagate straight out of the transport: the session
        closed a couple of milliseconds after opening with no reason set, and the
        traceback was written by Home Assistant's task handler under a
        ``homeassistant.*`` logger - so this integration's log showed a clean,
        unexplained teardown that read exactly like the ring refusing to stream.
        Naming the arming callback here attributes the fault, and re-raising lets
        the retry loop treat it like any other failure: back off, and give up
        inside the budget rather than hold the ring open on a half-armed session.
        """
        if on_session is None:
            return
        try:
            on_session(session)
        except Exception:
            LOGGER.exception(
                "Colmi ring session arming callback raised; closing the session"
            )
            raise

    @staticmethod
    def _session_lived(session: _LinkSession | None) -> float:
        """
        Seconds a finished session held its lease, or -1 if never opened.

        Measured from the session's own start, not the link's: on a shared link
        a session can fail instantly against an already-live connection, and
        timing it from ``linked_at`` would read as a long, "stable" session and
        silently reset the retry budget on every attempt.
        """
        if session is None:
            return -1.0
        return time.monotonic() - session.started_at

    async def _stream_pause(
        self,
        should_run: Callable[[], bool],
        failing_since: float | None,
        delay: float,
    ) -> bool:
        """
        Sleep out one retry pause; False means the retry budget is done.

        Single place deciding whether to keep trying, so both failure shapes
        (could not open / died at once) obey the same bound and both stop
        instantly when the user turns the switch off.
        """
        if not should_run():
            return False
        if (
            failing_since is not None
            and time.monotonic() - failing_since >= self._STREAM_GIVEUP_S
        ):
            return False
        await asyncio.sleep(delay)
        return True

    def _next_retry(
        self, failing_since: float | None, delay: float
    ) -> tuple[float, float]:
        """Advance the retry state: when the trouble started, and next delay."""
        return (
            failing_since if failing_since is not None else time.monotonic(),
            min(delay * 2, self._STREAM_RETRY_MAX_S),
        )
