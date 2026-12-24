"""Constants for colmi_ring."""

import re
from logging import Logger, getLogger

LOGGER: Logger = getLogger(__package__)

DOMAIN = "colmi_ring"

RING_ADDRESS_CONFIG_NAME = "ring_address"

# --- Device family ----------------------------------------------------------
#
# Two ring protocol families share this integration. The family is decided
# once, at config time (the config flow probes the device), stored in the
# entry data, and read everywhere a platform or the client factory needs to
# know which protocol speaks to the ring. Old entries migrate to "colmi".
CONF_DEVICE_FAMILY = "device_family"
FAMILY_COLMI = "colmi"
FAMILY_YCBT = "ycbt"

# --- Remembered advertisement name ------------------------------------------
#
# Colmi rings advertise a name that carries the model (``R08_5703``), and
# model-gated features (the R08 touch surface, the R08 hole axis) need that
# name. Neither user-facing label can be trusted to hold it: the entry title
# only mirrors the advertisement name for entries created by discovery and
# can be renamed, and the device name is the user's to choose. So the
# advertisement name seen while the ring is in range gets stamped into the
# entry's *data*, which no UI exposes for editing. Sourced and stamped by
# ``ring_identity.remember_advertisement_name``; read by
# ``ring_identity.ring_model_name``.
CONF_ADVERTISED_NAME = "advertised_name"

CONF_HR_STALE_POLLS = "hr_stale_after_polls"

# Upper bound (minutes) for the adaptive BLE poll interval: the coordinator
# polls at the ring's HR sampling interval, but never slower than this
# option allows. See ColmiRingDataUpdateCoordinator._apply_poll_interval().
CONF_POLL_MAX_INTERVAL = "poll_max_interval"
DEFAULT_POLL_MAX_INTERVAL = 30

# Yucheng rings have no readable HR-sampling setting (no read opcode exists),
# so the integration's chosen background monitoring interval lives here in
# the entry options and is re-sent to the ring on every connect. The number
# entity writes it, the init burst applies it, and the coordinator matches
# its poll/staleness cadence to it.
CONF_YCBT_MONITOR_INTERVAL = "ycbt_monitor_interval"
DEFAULT_YCBT_MONITOR_INTERVAL = 30
# The monitor payload is {enable, intervalMinutes}; the OEM SDK documents
# 1..240 minutes but its app clamps ring requests up to 30 ("the ring's
# all-day sampler refuses intervals under 30 minutes"), with a 60-minute
# firmware default. Anything below 30 is silently ignored by the firmware,
# so the effective floor here matches what the hardware actually honours.
YCBT_MONITOR_INTERVAL_MIN = 30
YCBT_MONITOR_INTERVAL_MAX = 240


def clamp_ycbt_monitor_interval(value: object) -> int:
    """
    Coerce an option value to a valid Yucheng monitor interval (minutes).

    Missing/garbage option values fall back to the default so a hand-edited
    or half-migrated entry never yields an out-of-range wire value.
    """
    try:
        minutes = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        minutes = DEFAULT_YCBT_MONITOR_INTERVAL
    return max(YCBT_MONITOR_INTERVAL_MIN, min(YCBT_MONITOR_INTERVAL_MAX, minutes))


# --- Proximity ("Seen by") ---------------------------------------------------
#
# Option keys (the tunables appear in the integration's options UI):
CONF_PROXIMITY_SAMPLES_N = "proximity_samples_n"
CONF_PROXIMITY_TOP_K = "proximity_top_k"
CONF_PROXIMITY_VOTE_MARGIN = "proximity_vote_margin"
#
# Which bluetooth proxy hears the ring is decided by a top-K vote over a
# rolling pool of the ring's recent advertisements: keep the K strongest
# (by the hearing proxy's own RSSI measurement) and report whichever source
# holds the most of those K slots. Strongest-signal-first is what makes
# this behave in a real house: deep fades from body shadowing and walls
# only ever push RSSI down, so the top of the pool is the best distance
# estimator, and fades trim themselves out instead of needing a filter.
#
# This also sidesteps the trap the earlier per-proxy count scoring fell
# into: ESPHome proxies time-share one radio between BLE and WiFi, so
# which proxy catches a given advertisement is strongly determined by
# that proxy's WiFi duty cycle, not by distance. A proxy that hears less
# simply earns fewer slots in the ranking - an honest share of evidence -
# rather than losing a tiebreak engineered for dense ~1/s capture.
#
# Pool size N: how many recent advertisements are kept and re-voted on
# every sighting. Sized for the sparse capture proxies actually get
# (~1 per proxy per 10 s in a typical multi-proxy house): 45 samples is a
# couple of minutes of evidence from each in-range proxy, enough that a
# distant proxy needs many anomalously strong readings - not one lucky
# spike - to take the credit.
DEFAULT_PROXIMITY_SAMPLES_N = 45
# How many of the pool's strongest samples get a vote. About a quarter of
# the pool: clearly past the noise floor, small enough that the proxy in
# the ring's own room dominates the slots.
DEFAULT_PROXIMITY_TOP_K = 12
# Incumbent advantage: a challenger must beat the current winner's vote
# count by this many slots. Votes and near-ties otherwise go to the
# incumbent, so a single sample can never hand the ring to another room.
DEFAULT_PROXIMITY_VOTE_MARGIN = 2
# A sample older than this is dropped even if the pool has room: a ring
# that left the house must not keep its last room credited forever.
PROXIMITY_MAX_AGE_S = 300.0
# Challenger freshness: a proxy may only take the credit away from the
# incumbent when its own newest sighting is fresher than this. The same
# advertisement reaches two proxies slightly offset in time (radio +
# WiFi-reporting latency), so a lagging proxy's stale-but-strong sample
# must not win a handover purely because the incumbent's copy aged out
# first. Well under PROXIMITY_MAX_AGE_S (which bounds presence) and
# comfortably over realistic inter-proxy skew. The incumbent is exempt:
# coasting on older evidence is fine, *initiating* a move is not.
PROXIMITY_CHALLENGE_MAX_AGE_S = 5.0
# Sane RSSI bounds (dBm) for trusting a sample's level. Bleak types rssi
# as "int | None"; ESP32 controllers report 127 (0x7F) as "no
# measurement" and some stacks hand over 0 or positive junk. A ring on a
# wrist realistically never reads stronger than -20 dBm. A sighting with an
# out-of-band level still joins the pool (it can still vote), it just
# never ranks among the strongest.
PROXIMITY_RSSI_FLOOR_DB = -127
PROXIMITY_RSSI_CEIL_DB = -20

PROXIMITY_SAMPLES_N_MIN = 10
PROXIMITY_SAMPLES_N_MAX = 300
PROXIMITY_TOP_K_MIN = 3
PROXIMITY_TOP_K_MAX = 100
PROXIMITY_VOTE_MARGIN_MIN = 0
PROXIMITY_VOTE_MARGIN_MAX = 20

# A sample weaker than this floor never earns a top-K slot in the vote, and
# when *nothing* usable in the pool clears it the vote reports no credit
# (Area/tracker go unknown) rather than crowning the least-bad proxy. This is
# the calibration-free answer to the neighbor's house: a ring two houses down
# may be the strongest thing a proxy ever hears, but it should not be credited
# with a room. The default mirrors Bermuda's path-loss defaults (ref_power
# -55, attenuation 3, whose ``10 ** ((ref - rssi) / (10 * att))`` puts 20 m
# at rssi = -94 dBm): sightings within ~20 m of a proxy still vote, anything
# beyond is refused. Sightings with no usable level at all are exempt (they
# keep the vote alive where a proxy reports no RSSI; they never outrank a
# measured sample anyway - the ranking puts unmeasured samples last).
CONF_PROXIMITY_MIN_RSSI = "proximity_min_rssi"
DEFAULT_PROXIMITY_MIN_RSSI = -94
PROXIMITY_MIN_RSSI_MIN = -127
PROXIMITY_MIN_RSSI_MAX = -40


def _clamp_int(value: object, *, low: int, high: int, fallback: int) -> int:
    """Coerce an option to an int in [low, high], falling back when unusable."""
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def clamp_proximity_samples_n(value: object) -> int:
    """Clamp the pool size option."""
    return _clamp_int(
        value,
        low=PROXIMITY_SAMPLES_N_MIN,
        high=PROXIMITY_SAMPLES_N_MAX,
        fallback=DEFAULT_PROXIMITY_SAMPLES_N,
    )


def clamp_proximity_top_k(value: object, samples_n: int) -> int:
    """
    Clamp the vote-size option.

    Also capped by the pool size: voting on more samples than the pool
    holds would silently let faded samples into the ranking and defeat
    the strongest-first selection.
    """
    k = _clamp_int(
        value,
        low=PROXIMITY_TOP_K_MIN,
        high=PROXIMITY_TOP_K_MAX,
        fallback=DEFAULT_PROXIMITY_TOP_K,
    )
    return min(k, max(PROXIMITY_TOP_K_MIN, samples_n))


def clamp_proximity_vote_margin(value: object) -> int:
    """Clamp the incumbent-advantage option."""
    return _clamp_int(
        value,
        low=PROXIMITY_VOTE_MARGIN_MIN,
        high=PROXIMITY_VOTE_MARGIN_MAX,
        fallback=DEFAULT_PROXIMITY_VOTE_MARGIN,
    )


def clamp_proximity_min_rssi(value: object) -> int:
    """Clamp the signal floor option (dBm)."""
    return _clamp_int(
        value,
        low=PROXIMITY_MIN_RSSI_MIN,
        high=PROXIMITY_MIN_RSSI_MAX,
        fallback=DEFAULT_PROXIMITY_MIN_RSSI,
    )


# Import samples recorded on the ring while out of BLE range into HA history
# (direct recorder states insert). Heart rate is a plain MEASUREMENT and
# imports cleanly; the steps/distance/calories sensors are TOTAL_INCREASING
# day totals imported as cumulative bins (raw history only, no long-term
# statistics for old ranges); see plans/hr-backfill-plan.md.
CONF_BACKFILL_ON_RECONNECT = "backfill_on_reconnect"

# Experiment: send each Colmi poll group's commands as a burst and collect the
# replies together instead of one serial request/reply per command. Off by
# default; flip per entry to compare group timings (R08+ answer ~10s late).
CONF_PIPELINE_POLL = "pipeline_poll"

# --- Motion / gesture detection -------------------------------------------
#
# The gesture and touch events live entirely on the event entities (gesture
# keys as event types, and the BUTTON-standard single_press/multi_press for
# the tap); the old colmi_ring_gesture / colmi_ring_touch bus events were
# removed in the 0.4.0 clean break to the standard pattern.
#
# Automations that still reference the removed bus-event types are detected
# at setup and raise a repair issue (see legacy_triggers.py). Only the two
# integration-unique strings are scanned: a generic "tap" event type could
# belong to any other integration, so flagging it would be a false alarm.
LEGACY_BUS_EVENT_TYPES = frozenset({"colmi_ring_touch", "colmi_ring_gesture"})
LEGACY_TRIGGERS_ISSUE_ID = "legacy_bus_event_triggers"
LEGACY_TRIGGERS_LEARN_MORE_URL = (
    "https://github.com/DavidWAbrahams/ha-colmi-ble/releases/tag/v0.8.0"
)

# Repair raised when a bluetooth proxy that could claim the ring has no Area
# assigned (see proximity_repairs.py): without an area the Area sensor can only
# report the proxy's name, so room presence degrades to "which radio heard it".
PROXY_WITHOUT_AREA_ISSUE_ID = "proxy_without_area"

# Whether the coordinator writes the credited proxy's Area onto the ring's
# own device-registry entry (see proximity.async_assign_ring_area), so the
# ring follows the user around. On by default; off leaves the Area/Floor
# sensors working as before but lets a manual device-page Area assignment
# stand instead of being overwritten on the next credit change.
CONF_AUTO_ASSIGN_AREA = "auto_assign_area"
DEFAULT_AUTO_ASSIGN_AREA = True

# The two sessions refuse each other with these (see MotionManager): RAW mode
# takes the accelerometer for itself and silences the ring's camera-gesture
# reports, so the modes cannot run at once even though they now share one link.
# One message per kind of session, so the refusal names the switch to turn off.
STREAM_BUSY_MESSAGE = "Unavailable while the motion stream is on"
WAVE_BUSY_MESSAGE = "Unavailable while wave detection is on"
TOUCH_BUSY_MESSAGE = "Unavailable while touch control is on"

# The ring's optical sensor lights different LEDs per reading type, so the
# on-demand measurements (Read Heart Rate / Read SpO2 / Read Temperature /
# Read HRV) can only run one at a time. The coordinator's ``ring_busy`` flag
# carries the running measurement's name while the controls grey each other
# out.
MEASURE_HEART_RATE = "heart rate"
MEASURE_HRV = "heart rate variability"
MEASURE_SPO2 = "SpO2"
MEASURE_TEMPERATURE = "skin temperature"


def measurement_busy_message(running: str) -> str:
    """Why a fresh measurement cannot start while another holds the sensor."""
    return (
        "The ring can only take one measurement at a time:"
        f" {running} measurement in progress"
    )


# Seconds the hand must stay still for the stillness gesture. Longer than the
# flip hold on purpose: a resting hand should take its time announcing itself,
# so casual pauses do not fire the event.
CONF_GESTURE_HOLD_STILL_S = "gesture_hold_still_s"
DEFAULT_GESTURE_HOLD_STILL_S = 10.0

# Seconds each palm pose must be held for the flip gesture (palm up for X s,
# flipped, palm down for X s). Short because the flip is an intentional two-
# part gesture, not a resting state.
CONF_GESTURE_HOLD_FLIP_S = "gesture_hold_flip_s"
DEFAULT_GESTURE_HOLD_FLIP_S = 2.0

# Seconds the hand must stay still *and* raised for the raised-hand gesture.
# Shorter than the stillness hold: raising the hand is a deliberate act, so it
# announces itself faster than a resting hand is allowed to.
CONF_GESTURE_HOLD_RAISED_S = "gesture_hold_raised_s"
DEFAULT_GESTURE_HOLD_RAISED_S = 4.0

# Seconds each half of the hand chop must be held: vertical first, then
# horizontal. One option for both halves because the gesture is symmetric -
# it is the shift between the two poses that is the gesture.
CONF_GESTURE_HOLD_CHOP_S = "gesture_hold_chop_s"
DEFAULT_GESTURE_HOLD_CHOP_S = 2.0

# Minutes the RAW stream stays open before it is turned off automatically, so a
# forgotten switch cannot flatten the battery. Restarted on every gesture.
CONF_MOTION_STREAM_TIMEOUT = "motion_stream_timeout"
DEFAULT_MOTION_STREAM_TIMEOUT = 15

# Debug opt-in for R10/R11/R12 motion streaming. These rings accept the A1 04 04
# RAW start and stream accelerometer data, but stopping the stream (via A1 02,
# 69 06 04, HR session, or timed raw stream) wedges the ring: LEDs stuck, BLE
# unconnectable until charged. Field data (2026-12-13) confirms this across
# multiple protocol variants. The motion stream switch is NOT created for these
# models by default; this option must be explicitly enabled to expose it.
CONF_ENABLE_R10_MOTION_STREAM = "enable_r10_motion_stream"

# Minutes the wave listener holds the ring's link before switching itself off.
# Its own option because the cost is different in kind: the wave listener does
# not stream, so it is meant to be left on, but while it is on the ring's single
# link is taken and heart rate, battery and steps stop updating. So it gets a
# longer default than the stream, and 0 means "leave it on until I say
# otherwise" (see CONF_MOTION_STREAM_TIMEOUT for the same convention).
CONF_WAVE_TIMEOUT = "wave_timeout"
DEFAULT_WAVE_TIMEOUT = 0

# Log every decoded accelerometer sample at DEBUG level (tuning aid).
CONF_MOTION_LOG_SAMPLES = "motion_log_samples"

# Minimum seconds between updates of the accelerometer sensors; 0 publishes every
# sample. Configurable because the stream rate is a firmware property rather than
# a fixed one: stock R02 firmware reports at 1 Hz, where any throttle is
# invisible, while a firmware that reports several samples per second is throttled
# by this. Every sensor update is a recorder row, so four axes at 25 Hz would
# write a hundred rows per second; the one-second default keeps the database
# usable, and CONF_MOTION_LOG_SAMPLES remains the way to see the full-rate signal.
CONF_MOTION_SENSOR_UPDATE_S = "motion_sensor_update_s"
DEFAULT_MOTION_SENSOR_UPDATE_S = 1.0

# --- Detector tuning ------------------------------------------------------
#
# All of these are best guesses pending the Phase 0 capture; see
# plans/motion-gestures-plan.md.

# Time constant of the gravity estimate (slow exponential average of the raw
# vector). Long enough that a gesture does not tilt the reference frame, short
# enough to follow the wrist as it settles.
MOTION_GRAVITY_TAU_S = 3.0

# When the raw magnitude sits within this much of 1 g, the ring is not
# accelerating, so the raw vector is itself a good gravity estimate and the
# filter is allowed to converge fast (see MOTION_GRAVITY_FAST_TAU_S). Without
# this, a wrist that changes pose while the slow estimate is still pointing the
# old way looks like a long, slow acceleration for as much as a second: exactly
# what happens when a stream resumes after a gap, or after samples are dropped.
MOTION_GRAVITY_TRUST_G = 0.2

# Time constant used while the magnitude says "not accelerating". Short enough
# to absorb a pose change, long enough that the brief moment a real movement
# spends near 1 g (its very first samples) is not eaten.
MOTION_GRAVITY_FAST_TAU_S = 0.08

# A sample counts as *still* when the gravity-removed acceleration stays under
# this much. A walking or gesturing hand shakes by far more than this; a held
# pose, even a slightly unsteady one, sits well inside it.
MOTION_STILL_ACCEL_G = 0.25

# A held pose tolerates this much wander from the direction it was anchored to
# before the hold is considered broken. Comfortably above sensor and hand
# jitter, comfortably below the tens of degrees of a deliberate pose change.
MOTION_HOLD_TOLERANCE_DEG = 20.0

# The two poses of a flip must be at least this far apart. A palm-up to
# palm-down rotation is 180 degrees; the margin below it absorbs a flip that is
# not quite complete and the heading error of a single unsmoothed sample.
# Deliberately far from the hold tolerance: an angle between the two belongs to
# neither, and ends the old hold without ever completing a new one.
MOTION_FLIP_MIN_ANGLE_DEG = 120.0

# The turn between the two holds of a flip must not take longer than this.
# It is a floor: the detector uses max(this, MOTION_FLIP_TRANSITION_DT_FACTOR
# times the measured sample interval), because a stream that reports once per
# second cannot observe a transition of under a second at all - one second is
# the shortest measurable transition, not a license to accept slow ones.
MOTION_FLIP_TRANSITION_BASE_S = 1.0
MOTION_FLIP_TRANSITION_DT_FACTOR = 2.0

# A longer silence than this between samples is a gap (reconnect, dropped
# burst), not a measurement: it ends the current hold, re-arms the stillness
# gesture, and must not move the gravity estimate or the rate estimate.
MOTION_SAMPLE_GAP_MAX_S = 5.0

# --- Vertical angle tuning --------------------------------------------------
#
# See :class:`VerticalAngleTracker`. The RAW stream carries no gyroscope, so the
# only pose information in it is the direction of gravity in the sensor's own
# frame; the reported angle is how far the ring's hole axis is deflected from
# the horizontal plane, measured absolutely against gravity.

# Which sensor axis runs through the ring hole. The reported angle is the
# elevation of this axis above the horizontal plane, so the axis choice is the
# whole calibration: if the sensor reads 90 degrees with the hole axis flat on
# a table (and 0 held upright), the firmware maps the axes differently, and
# this is the fallback for rings whose model is not in the table below.
MOTION_VERTICAL_AXIS = "z"

# The axes an ``AccelSample`` exposes; an option naming anything else is
# garbage and falls back rather than raising deep inside the packet path.
MOTION_HOLE_AXES = frozenset({"x", "y", "z"})

# Matches the R08's advertisement name, which is what the config entry is
# titled after (see config_flow._entry_title). Shared by every per-model R08
# quirk below so a rename is fixed in one place. Match the ``Rnn_``
# advertisement shape (see config_flow._COLMI_NAME_RE); ``?`` covers the
# ``R8_``-style spelling some firmwares use for single-digit models.
_R08_NAME_RE = re.compile(r"^R0?8[ _]", re.IGNORECASE)

# Per-model hole-axis overrides, keyed by the advertisement name. Most Colmi
# firmware maps the hole onto the Z axis, but the R08 runs the hole through the
# Y axis instead: held upright on a finger, its Z reads near zero and Y reads
# 1 g. A ring that misreads by a quarter turn is a table entry, not a code
# change.
_HOLE_AXIS_BY_MODEL: tuple[tuple[re.Pattern[str], str], ...] = ((_R08_NAME_RE, "y"),)

# Option selecting the hole axis for the vertical angle and the angle-gated
# gestures. "auto" (the default) picks it from the model-name table above, so
# a newly discovered axis mapping is a table entry that existing entries pick
# up on reload; an explicit X/Y/Z overrides the table for a unit that turns
# out to differ. Changing the option reloads the entry, which rebuilds the
# motion manager, so the tracker never changes axis mid-session.
CONF_MOTION_HOLE_AXIS = "motion_hole_axis"
DEFAULT_MOTION_HOLE_AXIS = "auto"
MOTION_HOLE_AXIS_CHOICES = (DEFAULT_MOTION_HOLE_AXIS, "x", "y", "z")


def resolve_hole_axis(axis_option: object, model_name: object) -> str:
    """
    Work out which sensor axis the hole runs through for this ring.

    An explicit X/Y/Z option always wins (it is the user's direct answer to
    "which axis reads 1 g when the finger points up"); anything else,
    including the "auto" default and garbage, consults the model table with
    the ring's name and falls back to ``MOTION_VERTICAL_AXIS``. Never raises:
    this runs on a packet-adjacent path, and a wrong-but-plausible axis is
    exactly the failure the calibration anchors already exist to be able to
    deny, so an unusable input must degrade to the old behaviour.
    """
    if isinstance(axis_option, str) and axis_option.lower() in MOTION_HOLE_AXES:
        return axis_option.lower()
    name = model_name if isinstance(model_name, str) else ""
    for pattern, axis in _HOLE_AXIS_BY_MODEL:
        if pattern.search(name):
            return axis
    return MOTION_VERTICAL_AXIS


# Per-model byte offset, in a type-13 realtime packet, of the s16 slot that
# carries the hole/vertical axis (gravity when held finger-up). The realtime
# decoder relabels whichever slot this names onto z, so a model that carries it
# elsewhere is a table entry, not a code change. R09-family rings use the middle
# slot (11); the R08 carries it in the first slot (9) - measured by field test
# (2026-11-30), where the R08 read ~1 g on x instead of z until the slots were
# normalised.
_REALTIME_VERTICAL_SLOT_BY_MODEL: tuple[tuple[re.Pattern[str], int], ...] = (
    (_R08_NAME_RE, 9),
)

#: Slot for models absent from the table above: the middle s16 slot, the R09
#: layout and the codec's own default.
_REALTIME_VERTICAL_SLOT_DEFAULT = 11


def realtime_vertical_slot(model_name: object) -> int:
    """
    Byte offset of the hole/vertical s16 slot in a model's 0x69 stream.

    The realtime decoder (``colmi_codec.motion.parse_realtime_accel_packet``)
    maps whatever slot this returns onto ``z``, keeping every realtime ring in
    the same z-vertical frame the angle tracker and gestures read. Never raises:
    an unusable name falls back to the R09 layout.
    """
    name = model_name if isinstance(model_name, str) else ""
    for pattern, slot in _REALTIME_VERTICAL_SLOT_BY_MODEL:
        if pattern.search(name):
            return slot
    return _REALTIME_VERTICAL_SLOT_DEFAULT


# Time constant of the low-pass applied to the elevation angle. The angle is
# smoothed rather than read from each raw sample: the accelerometer's least
# significant bit is 4 g / 2048, which at 1 g is about 0.11 degrees, and asin
# has an infinite derivative at +/-1 - so raw samples would jitter by several
# degrees around a hand that is not moving at all.
MOTION_VERTICAL_TAU_S = 0.5

# Once the raw target is this far from the current estimate, follow it with the
# short time constant below. Without this a large, deliberate change of pose -
# laying a vertical ring flat, say - looks like the reading is stuck, because
# an exponential chases the last part of a step slowly, and the flip itself is
# excluded by the trust gate, so the chase only starts once the hand settles.
# Above this divergence the movement is unambiguous, not noise, so following it
# quickly costs nothing in stability.
MOTION_VERTICAL_SNAP_DEG = 15.0

# Time constant used while the estimate and the raw target disagree by more
# than MOTION_VERTICAL_SNAP_DEG. Short enough that a snap of the wrist reads as
# one move rather than a slow slide.
MOTION_VERTICAL_SNAP_TAU_S = 0.1

# Discard samples whose magnitude strays this far from 1 g. Their direction is
# then mostly the movement rather than gravity, so letting them in would drag the
# pose estimate toward wherever the hand happens to be accelerating; the estimate
# simply holds its value while they last.
MOTION_VERTICAL_TRUST_G = 0.3

# How high (degrees, on the Vertical Angle sensor's calibrated scale) the hole
# axis must point for the hand to count as raised in the raised-hand gesture.
# Comfortably below the 90 a fully vertical finger reads, so a natural raised
# hand with a slightly bent finger still qualifies, and comfortably above the
# ~45 of a hand held out in front.
MOTION_RAISED_HAND_MIN_DEG = 70.0

# --- Hand chop tuning -------------------------------------------------------
#
# The chop is a move between two elevation bands: it starts above the raised
# band, drops through the gap between the bands (which is not part of either
# hold), and ends below the flat band. The bands are deliberately separated:
# a hand resting somewhere between them belongs to neither half of the
# gesture, and the transition window expires the armed state on its own.

# How high the hole axis must be held (degrees, calibrated scale) to arm the
# chop. Same bar as the raised-hand gesture: the user raises the hand first.
MOTION_CHOP_RAISED_MIN_DEG = 70.0

# How flat (degrees, calibrated scale) the hole axis must land for the chop to
# complete. Comfortably below the raised bar and below the gap: a hand laid
# flat on a table reads well inside it, while one merely lowered to chest
# height does not.
MOTION_CHOP_FLAT_MAX_DEG = 20.0

# --- Vertical angle calibration --------------------------------------------
#
# The reported elevation is a straight rescale of the filtered one, anchored at
# both ends: the raw elevation that means "flat" maps to 0, and the raw elevation
# that means "vertical" maps to 90, linearly in between. A monotonic map loses
# nothing - distinct poses still read distinctly, and nothing saturates except
# the two endpoints - while a snap band would have to assert a precision the
# hardware does not have.
#
# The high end matters because ``asin`` amplifies horizontal error without limit:
# at 1 g, 0.05 g of horizontal reading - sensor bias, cross-axis error, or a hand
# that is not perfectly still - pins the raw elevation near 87 degrees no matter
# how well the signal is filtered, because the offset is a nonzero mean rather
# than noise. Averaging cannot remove it; only an anchor can.
#
# Both are options rather than constants because the offset is a property of the
# unit and the wear, not of the code. Both default to the uncorrected map: the
# raw elevation already reads 0 flat and 90 upright.

# Raw elevation (degrees) that reads as flat, i.e. is reported as 0.
CONF_VERTICAL_FLAT_DEG = "vertical_flat_deg"
DEFAULT_VERTICAL_FLAT_DEG = 0.0

# Raw elevation (degrees) that reads as vertical, i.e. is reported as 90.
CONF_VERTICAL_UPRIGHT_DEG = "vertical_upright_deg"
DEFAULT_VERTICAL_UPRIGHT_DEG = 90.0

# How far either anchor may move from its uncorrected value. Beyond these the
# map would gain so much that ordinary readings stop being meaningful: the flat
# end may be pushed up to 20, while the upright end may be pulled down to 70 so
# a hand that never reads fully vertical still reaches 90.
VERTICAL_FLAT_ANCHOR_MAX_DEG = 20.0
VERTICAL_UPRIGHT_ANCHOR_MIN_DEG = 70.0


def resolve_vertical_anchors(flat: object, upright: object) -> tuple[float, float]:
    """
    Coerce the two anchor options into a valid ``(flat, vertical)`` pair.

    Garbage, or an upright anchor outside the usable 70..90 range, falls back to
    the uncorrected default rather than to a plausible-looking map, because a
    silently wrong calibration is worse than an obviously uncorrected one. That
    also covers entries saved before the upright anchor had a real default. A
    pair that cannot define an increasing map - the flat anchor at or above the
    vertical one - is rejected outright.
    """
    try:
        flat_deg = float(flat)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        flat_deg = DEFAULT_VERTICAL_FLAT_DEG
    try:
        upright_deg = float(upright)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        upright_deg = DEFAULT_VERTICAL_UPRIGHT_DEG

    flat_deg = min(max(flat_deg, 0.0), VERTICAL_FLAT_ANCHOR_MAX_DEG)
    if not VERTICAL_UPRIGHT_ANCHOR_MIN_DEG <= upright_deg <= 90.0:
        upright_deg = DEFAULT_VERTICAL_UPRIGHT_DEG

    if upright_deg <= flat_deg:
        return 0.0, 90.0
    return flat_deg, upright_deg


# How long the RAW stream may stay silent before the session is considered
# dead and closed. Generous because the stock firmware is known to report
# slowly, and proxy latency adds to it.
#
# Applies to the RAW stream only. The wave listener must never use it: silence is
# that session's normal state, often for hours at a time.
MOTION_STREAM_SILENCE_TIMEOUT_S = 30.0

# Minimum seconds between published waves from the ring's own detector.
#
# The detector is in the firmware, so a burst of report packets for one wave is
# something we can only smooth here: ``MotionManager._on_wave_packet`` is a
# report translation, not a detector, so without this a ring that repeats itself
# fires one HA event per packet. Set below the gap a deliberate double-wave has
# in practice, so two real waves stay two events.
WAVE_REPORT_COOLDOWN_S = 0.8


# --- R08 touch surface ------------------------------------------------------
#
# A touch-sensitive outer surface, reported over Bluetooth HID rather than the
# Colmi UART (see colmi_codec/r08.py). Nothing here has been observed on a
# non-R08 ring: the surface is absent on the R07, and the R20/R99 family speaks
# a different protocol entirely. Gating on the advertisement name follows the
# hole-axis table above for the same reason - the capability is a property of
# the model, and a name match means an existing entry picks the capability up
# on reload without a config-entry migration.
def supports_touch(model_name: object) -> bool:
    """
    True if this ring is known to have a touch surface we can read.

    Takes a model name (sourced for an entry by
    ``ring_identity.ring_model_name``) rather than a capability bit, because
    the ring offers no capability query for touch: the only honest answer
    available before connecting is which model it is.
    Anything unusable - ``None``, a non-string, an unknown model - is False, so
    a ring we have never seen gets no touch entities rather than ones that can
    never fire.
    """
    name = model_name if isinstance(model_name, str) else ""
    return bool(_R08_NAME_RE.search(name))


# --- R09+ motion-stream generation gate --------------------------------------
#
# One capability divides the Colmi models this integration supports, and it
# is the motion stream. R09 firmware honours the 0x69 type-13 timed raw
# stream, including its stop (field-verified 2026-11-11, ring0 protocol
# notes), while its 0xA1 RAW mode latches on stop until the ring is reset
# (field log 2026-11-25). Older models (R02/R06/R07) are only measured on
# the 0xA1 path. The ring answers no capability query for this, so - like
# touch above - the gate is the advertisement name's model prefix.
_MODEL_NUMBER_RE = re.compile(r"^R(\d{1,3})", re.IGNORECASE)

# Model numbers that do NOT support the 0x69 timed raw stream, despite having
# a model number >= _REALTIME_STREAM_MIN_MODEL. Field test (2026-12-10) showed
# R10/R11/R12 rings send only 1 packet in ~15 seconds (essentially no streaming),
# suggesting they use a different protocol or don't support this stream at all.
# These rings fall back to the older 0xA1 RAW mode instead.
_REALTIME_STREAM_EXCLUDE_MODELS = frozenset({10, 11, 12})

# Model number from which the timed raw stream is offered, chosen by field
# test (2026-11-30) rather than the R09-only original: the R08 streams it too
# (at the ~20 Hz rate that is the whole reason to prefer it over the 1 Hz 0xA1
# path), while the R02 and R06 accept the ``69 0D`` start (the LED even lights,
# since they parse the ``0x69`` real-time byte for heart rate/SpO2) but emit no
# type-13 accelerometer data, so they stay on RAW. R10/R11/R12 are excluded
# (see above) despite sitting in the R09 number range. If a model turns out
# never to stream, the session simply delivers no samples and the stream loop
# turns the switch off once its retry budget runs out - a clean no-op, never a
# latch - rather than leaving anything stuck.
_REALTIME_STREAM_MIN_MODEL = 8


def supports_realtime_motion_stream(model_name: object) -> bool:
    """
    True if this ring should stream motion through 0x69 rather than 0xA1.

    Takes a model name (sourced for an entry by
    ``ring_identity.ring_model_name``) exactly like :func:`supports_touch`.
    Anything that does not carry a model-shaped name - ``None``, garbage, a
    ring that advertises no name at all - gets the old RAW path, the one the
    older models this integration has been measured on use.

    Models in :data:`_REALTIME_STREAM_EXCLUDE_MODELS` are excluded even if
    their model number is >= :data:`_REALTIME_STREAM_MIN_MODEL`, because
    field testing showed they do not actually stream on the 0x69 protocol.
    """
    name = model_name if isinstance(model_name, str) else ""
    match = _MODEL_NUMBER_RE.match(name)
    if match is None:
        return False
    model_num = int(match.group(1))
    if model_num in _REALTIME_STREAM_EXCLUDE_MODELS:
        return False
    return model_num >= _REALTIME_STREAM_MIN_MODEL


def needs_reboot_on_motion_stop(model_name: object) -> bool:
    """
    True if this ring's model wedges when the motion stream is stopped normally.

    R10/R11/R12 rings accept the ``A1 04 04`` RAW start and stream
    accelerometer data, but the ``A1 02`` stop command (or any stop attempt)
    leaves the ring in a wedged state: LEDs stuck on, BLE unconnectable
    until charged. Field data (2026-12-13) confirms the stream works for
    over a minute via ESPHome proxies, but stopping it bricks the ring.

    For these models, the motion manager should send a reboot command
    (``08 01``) instead of the normal stop frames. The reboot resets the
    ring's state machine cleanly, avoiding the wedge.
    """
    name = model_name if isinstance(model_name, str) else ""
    match = _MODEL_NUMBER_RE.match(name)
    if match is None:
        return False
    model_num = int(match.group(1))
    return model_num in _REALTIME_STREAM_EXCLUDE_MODELS


# Minutes the touch listener holds the ring's link before switching itself off.
# Same convention as CONF_WAVE_TIMEOUT, and the same cost: the listener does not
# stream, so it is meant to be left on, but while it is on the ring's single
# link is taken and heart rate, battery and steps stop updating. So it defaults
# to 0 ("leave it on until I say otherwise").
CONF_TOUCH_TIMEOUT = "touch_timeout"
DEFAULT_TOUCH_TIMEOUT = 0

# Minutes the ring's touch surface stays awake between touches, sent as the
# sleep byte of the touch config frame. The firmware default is 5 (the OEM app's
# ``touchMusicKeys`` frame); after that the surface sleeps and the next tap may
# need a re-arm, which is why it is an option rather than a constant.
# ``colmi_codec.r08.DEFAULT_TOUCH_SLEEP_MINUTES`` is the wire-side twin.
CONF_TOUCH_SLEEP_MINUTES = "touch_sleep_minutes"
DEFAULT_TOUCH_SLEEP_MINUTES = 5
TOUCH_SLEEP_MINUTES_MIN = 1
TOUCH_SLEEP_MINUTES_MAX = 255

# Which HID usage profile the firmware lights up. 1 is the documented media-key
# profile and the only one touch reports have been captured under; 4 is the OEM
# app's "touch fallback". Not yet exposed in the options flow: the media profile
# already produces the reports, so there is no user-visible reason to choose.
CONF_TOUCH_APP_TYPE = "touch_app_type"
DEFAULT_TOUCH_APP_TYPE = 1

# Seconds a tap chain stays open: each tap restarts the timer, and the gesture
# is announced once the window lapses, carrying ``press_count`` so an
# automation can tell one press from two or three. The ring itself cannot tell -
# it reports every press separately - so the coalescing is ours, in
# ``TouchManager``. A chain of one is published as a single press; a chain of
# two or more as a multi press. 0 disables the window: every press fires
# immediately as its own single press, so a double press never announces as one.
CONF_TOUCH_MULTI_TAP_WINDOW = "touch_multi_tap_window"
DEFAULT_TOUCH_MULTI_TAP_WINDOW = 0.3
MULTI_TAP_WINDOW_MIN = 0.0
MULTI_TAP_WINDOW_MAX = 2.0
