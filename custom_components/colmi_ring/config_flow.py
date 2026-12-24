"""Adds config flow for Blueprint."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import probatio
from homeassistant import config_entries
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.device_registry import format_mac

from .api import (
    ColmiRingApiClient,
    ColmiRingApiClientAuthenticationError,
    ColmiRingApiClientCommunicationError,
    ColmiRingApiClientError,
)
from .const import (
    CONF_AUTO_ASSIGN_AREA,
    CONF_DEVICE_FAMILY,
    CONF_ENABLE_R10_MOTION_STREAM,
    CONF_GESTURE_HOLD_CHOP_S,
    CONF_GESTURE_HOLD_FLIP_S,
    CONF_GESTURE_HOLD_RAISED_S,
    CONF_GESTURE_HOLD_STILL_S,
    CONF_HR_STALE_POLLS,
    CONF_MOTION_HOLE_AXIS,
    CONF_MOTION_LOG_SAMPLES,
    CONF_MOTION_SENSOR_UPDATE_S,
    CONF_MOTION_STREAM_TIMEOUT,
    CONF_PIPELINE_POLL,
    CONF_POLL_MAX_INTERVAL,
    CONF_PROXIMITY_MIN_RSSI,
    CONF_PROXIMITY_SAMPLES_N,
    CONF_PROXIMITY_TOP_K,
    CONF_PROXIMITY_VOTE_MARGIN,
    CONF_TOUCH_MULTI_TAP_WINDOW,
    CONF_TOUCH_SLEEP_MINUTES,
    CONF_TOUCH_TIMEOUT,
    CONF_VERTICAL_FLAT_DEG,
    CONF_VERTICAL_UPRIGHT_DEG,
    CONF_WAVE_TIMEOUT,
    DEFAULT_AUTO_ASSIGN_AREA,
    DEFAULT_GESTURE_HOLD_CHOP_S,
    DEFAULT_GESTURE_HOLD_FLIP_S,
    DEFAULT_GESTURE_HOLD_RAISED_S,
    DEFAULT_GESTURE_HOLD_STILL_S,
    DEFAULT_MOTION_HOLE_AXIS,
    DEFAULT_MOTION_SENSOR_UPDATE_S,
    DEFAULT_MOTION_STREAM_TIMEOUT,
    DEFAULT_POLL_MAX_INTERVAL,
    DEFAULT_PROXIMITY_MIN_RSSI,
    DEFAULT_PROXIMITY_SAMPLES_N,
    DEFAULT_PROXIMITY_TOP_K,
    DEFAULT_PROXIMITY_VOTE_MARGIN,
    DEFAULT_TOUCH_MULTI_TAP_WINDOW,
    DEFAULT_TOUCH_SLEEP_MINUTES,
    DEFAULT_TOUCH_TIMEOUT,
    DEFAULT_VERTICAL_FLAT_DEG,
    DEFAULT_VERTICAL_UPRIGHT_DEG,
    DEFAULT_WAVE_TIMEOUT,
    DOMAIN,
    FAMILY_COLMI,
    FAMILY_YCBT,
    LOGGER,
    MOTION_HOLE_AXIS_CHOICES,
    MULTI_TAP_WINDOW_MAX,
    MULTI_TAP_WINDOW_MIN,
    TOUCH_SLEEP_MINUTES_MAX,
    TOUCH_SLEEP_MINUTES_MIN,
    VERTICAL_FLAT_ANCHOR_MAX_DEG,
    VERTICAL_UPRIGHT_ANCHOR_MIN_DEG,
)
from .ring_identity import ring_has_touch
from .ycbt_api import YcbtRingApiClient

if TYPE_CHECKING:
    from homeassistant.helpers.service_info.bluetooth import BluetoothServiceInfo

# Advertisement-level hints for the two protocol families. These only pick
# the default of the family picker; the authoritative decision is the
# connect-time probe in _test_credentials, which fails the flow loudly if
# the ring does not speak the selected protocol.
_COLMI_SERVICE = "6e40fff0-b5a3-f393-e0a9-e50e24dcca9e"
_YCBT_SERVICE = "be940000-7333-be46-b7ae-689e71722bd5"
_YCBT_FEE7_SERVICE = "0000fee7-0000-1000-8000-00805f9b34fb"
# Company IDs seen in Yucheng ring manufacturer data (little-endian in the
# adv payload, which HA already parses into the dict key).
_YCBT_MFG_IDS = frozenset({0x7830, 0x7810})
# Colmi rings advertise as "Rnn_XXXX" (R02_3090, R06_3090, ...). The underscore
# is what distinguishes them from the Yucheng names (R20, R99, R11M, no
# underscore), so unlike a bare "Rnn" this name shape is a genuine Colmi hint.
_COLMI_NAME_RE = re.compile(r"^R\d\d_", re.IGNORECASE)


def _ycbt_mfg_data_is_ring(info: BluetoothServiceInfo) -> bool:
    """
    True if a Yucheng manufacturer-data record carries the ring's own MAC.

    A genuine Yucheng ring's payload under company ``0x7810``/``0x7830``
    ends with its own 6-byte device address. Mere presence of those company
    IDs is NOT sufficient: cheap IoT devices (e.g. a fiber modem) flood
    ``manufacturer_data`` with records keyed by colliding company IDs, and
    some of those collide with ``0x7830`` (30768). Requiring the trailing
    MAC rejects those collisions while still accepting real rings.
    """
    try:
        mac = bytes.fromhex(info.address.replace(":", ""))
    except ValueError:
        return False
    for mfg_id, data in (info.manufacturer_data or {}).items():
        if mfg_id in _YCBT_MFG_IDS and len(data) >= 6 and data[-6:] == mac:
            return True
    return False


def _family_hint_from_discovery(info: BluetoothServiceInfo) -> str:
    """
    Best guess at the ring's protocol family from its advertisement.

    Returns ``FAMILY_COLMI``/``FAMILY_YCBT`` or ``""`` when the
    advertisement looks like neither.
    """
    services = {s.lower() for s in info.service_uuids or ()}
    if _COLMI_SERVICE in services:
        return FAMILY_COLMI
    # A bare "Rnn" name is ambiguous (Colmi R02s advertise that too), so the
    # name alone never hints YCBT. The Yucheng vendor service (be940000/fee7)
    # or a manufacturer-data record carrying the device's own MAC does. A bare
    # company-ID match is not enough -- see _ycbt_mfg_data_is_ring.
    if (
        _YCBT_SERVICE in services
        or _YCBT_FEE7_SERVICE in services
        or _ycbt_mfg_data_is_ring(info)
    ):
        return FAMILY_YCBT
    # An "Rnn_" name (R02_3090, R06_3090, R11C_FA01) is the Colmi shape:
    # older Yucheng rings (R20/R99/R11M) advertise without the underscore,
    # but newer models like R11C/R12 use the underscore too. The service UUID
    # check above takes precedence, so this is only a fallback hint. Rings
    # that advertise nothing but flags and a name (some R06 firmwares) land
    # here.
    if _COLMI_NAME_RE.match(info.name or ""):
        return FAMILY_COLMI
    return ""


class BlueprintFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Config flow for Blueprint."""

    # Version 3 added the device family; see async_migrate_entry in
    # __init__.py, which stamps pre-v3 entries as ``colmi``. Version 4 merged
    # the hr/steps backfill options into one flag; version 5 split the gesture
    # hold option into a per-gesture pair (see async_migrate_entry).
    VERSION = 5

    # Ring we were started from (Bluetooth discovery), if any: used to
    # pre-populate the address field, default the family picker, and name
    # the entry after the ring's advertisement name ("R88 5CA3").
    _discovered_address: str | None = None
    _discovered_family_hint: str = ""
    _discovered_name: str | None = None

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfo
    ) -> config_entries.ConfigFlowResult:
        """Handle a flow initialized by Bluetooth discovery."""
        family_hint = _family_hint_from_discovery(discovery_info)
        # Hard gate: only advertise a config card for advertisements that look
        # like a supported ring. The manifest matcher is the first line of
        # defence, but its changes only land after a reload, and company-ID
        # matchers can be spoofed by devices whose manufacturer-data records
        # collide (e.g. a fiber modem). This in-flow check is reload-independent
        # and rejects anything with no genuine Colmi/Yucheng signal.
        if not family_hint:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(format_mac(discovery_info.address))
        self._abort_if_unique_id_configured()
        self._discovered_address = discovery_info.address
        self._discovered_name = discovery_info.name or None
        self._discovered_family_hint = family_hint
        self.context["title_placeholders"] = {
            "name": discovery_info.name or discovery_info.address
        }
        return await self.async_step_user()

    async def async_step_user(
        self,
        user_input: dict | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Handle a flow initialized by the user."""
        _errors = {}
        if user_input is not None:
            try:
                await self._test_credentials(
                    ring_address=user_input[CONF_ADDRESS],
                    family=user_input[CONF_DEVICE_FAMILY],
                )
            except ColmiRingApiClientAuthenticationError as exception:
                LOGGER.warning(exception)
                _errors["base"] = "auth"
            except ColmiRingApiClientCommunicationError as exception:
                LOGGER.error(exception)
                _errors["base"] = "connection"
            except ColmiRingApiClientError as exception:
                LOGGER.exception(exception)
                _errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(format_mac(user_input[CONF_ADDRESS]))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=self._entry_title(user_input[CONF_ADDRESS]),
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_ADDRESS, default=self._discovered_address
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.TEXT
                        ),
                    ),
                    probatio.Required(
                        CONF_DEVICE_FAMILY,
                        default=self._discovered_family_hint or FAMILY_COLMI,
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value=FAMILY_COLMI, label="Colmi"
                                ),
                                selector.SelectOptionDict(
                                    value=FAMILY_YCBT,
                                    label="Yucheng (YCBT: R20/R99 family)",
                                ),
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                },
            ),
            errors=_errors,
        )

    def _entry_title(self, ring_address: str) -> str:
        """
        Name the entry after the ring's advertisement name if we know it.

        The entry title is what the integrations card and the device show
        as their default name, so a bare MAC makes every ring read like an
        error. Prefer the name from the discovery that started this flow;
        for a hand-typed address fall back to the name HA's Bluetooth
        cache holds from its recent advertisements (the family probe in
        _test_credentials has just confirmed the ring is in range, so it
        is almost always cached). The address only wins when the ring
        genuinely advertises no name.
        """
        if self._discovered_name:
            return self._discovered_name
        from homeassistant.components.bluetooth import (  # noqa: PLC0415
            async_ble_device_from_address,
        )

        device = async_ble_device_from_address(
            self.hass, ring_address, connectable=True
        )
        if device is not None and device.name:
            return device.name
        return ring_address

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: config_entries.ConfigEntry,
    ) -> ColmiRingOptionsFlowHandler:
        """Return the options flow handler."""
        return ColmiRingOptionsFlowHandler()

    async def _test_credentials(self, ring_address: str, family: str) -> None:
        """
        Open a real connection and prove the ring speaks ``family``.

        Both branches raise :class:`ColmiRingApiClientCommunicationError`
        (surfaced as the ``connection`` error) when the ring refuses the
        protocol it was assigned, so a wrong picker choice can never store
        an entry that will poll-fail forever. The Yucheng branch raises
        :class:`ColmiRingApiClientAuthenticationError` only in the strong
        "not bound" case - the ring answers *every* init command with the
        ``0xFC`` refusal even after the bind retry - which means another
        central holds it (or it is not a Yucheng ring at all), so the UI
        can suggest forgetting the device and power-cycling it.
        """
        if family == FAMILY_YCBT:
            ycbt_client = YcbtRingApiClient(
                hass=self.hass,
                ring_address=ring_address,
            )
            await ycbt_client.async_probe_family()
        else:
            colmi_client = ColmiRingApiClient(
                hass=self.hass,
                ring_address=ring_address,
            )
            # Lightweight probe (single battery command) instead of a full
            # poll: proves the ring is reachable and speaks the Colmi
            # protocol in ~2-5s instead of ~30-90s. The first real poll
            # runs after the entry is set up (see __init__.py).
            await colmi_client.async_probe_connection()


class ColmiRingOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle colmi_ring options."""

    async def async_step_init(
        self,
        user_input: dict | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_HR_STALE_POLLS,
                        default=self.config_entry.options.get(CONF_HR_STALE_POLLS, 3),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=24,
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_POLL_MAX_INTERVAL,
                        default=self.config_entry.options.get(
                            CONF_POLL_MAX_INTERVAL, DEFAULT_POLL_MAX_INTERVAL
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=5,
                            max=180,
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    # Experiment: burst poll groups instead of serial
                    # command/reply; applies on reload (see api.py).
                    probatio.Optional(
                        CONF_PIPELINE_POLL,
                        default=self.config_entry.options.get(
                            CONF_PIPELINE_POLL, False
                        ),
                    ): selector.BooleanSelector(),
                    # --- Proximity ("Seen by") vote tunables -----------------
                    # See const.py for the semantics; the coordinator reads
                    # and clamps these live, so changes apply on reload.
                    probatio.Optional(
                        CONF_PROXIMITY_SAMPLES_N,
                        default=self.config_entry.options.get(
                            CONF_PROXIMITY_SAMPLES_N,
                            DEFAULT_PROXIMITY_SAMPLES_N,
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=10,
                            max=300,
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_PROXIMITY_TOP_K,
                        default=self.config_entry.options.get(
                            CONF_PROXIMITY_TOP_K,
                            DEFAULT_PROXIMITY_TOP_K,
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=3,
                            max=100,
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_PROXIMITY_VOTE_MARGIN,
                        default=self.config_entry.options.get(
                            CONF_PROXIMITY_VOTE_MARGIN,
                            DEFAULT_PROXIMITY_VOTE_MARGIN,
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=20,
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    # Signal floor (dBm): weaker samples never vote, and a
                    # ring heard only through sub-floor samples reports no
                    # room at all (see const.py; -94 ~= Bermuda's path-loss
                    # defaults at 20 m).
                    probatio.Optional(
                        CONF_PROXIMITY_MIN_RSSI,
                        default=self.config_entry.options.get(
                            CONF_PROXIMITY_MIN_RSSI,
                            DEFAULT_PROXIMITY_MIN_RSSI,
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=-127,
                            max=-40,
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    # Write the credited proxy's Area onto the ring's own
                    # device entry (see proximity.async_assign_ring_area).
                    # Off leaves a manual device-page Area assignment alone.
                    probatio.Optional(
                        CONF_AUTO_ASSIGN_AREA,
                        default=self.config_entry.options.get(
                            CONF_AUTO_ASSIGN_AREA, DEFAULT_AUTO_ASSIGN_AREA
                        ),
                    ): selector.BooleanSelector(),
                    probatio.Optional(
                        CONF_GESTURE_HOLD_STILL_S,
                        default=self.config_entry.options.get(
                            CONF_GESTURE_HOLD_STILL_S, DEFAULT_GESTURE_HOLD_STILL_S
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=1,
                            max=360,
                            step=0.5,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_GESTURE_HOLD_FLIP_S,
                        default=self.config_entry.options.get(
                            CONF_GESTURE_HOLD_FLIP_S, DEFAULT_GESTURE_HOLD_FLIP_S
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=1,
                            max=15,
                            step=0.5,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_GESTURE_HOLD_RAISED_S,
                        default=self.config_entry.options.get(
                            CONF_GESTURE_HOLD_RAISED_S, DEFAULT_GESTURE_HOLD_RAISED_S
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=1,
                            max=60,
                            step=0.5,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_GESTURE_HOLD_CHOP_S,
                        default=self.config_entry.options.get(
                            CONF_GESTURE_HOLD_CHOP_S, DEFAULT_GESTURE_HOLD_CHOP_S
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=1,
                            max=60,
                            step=0.5,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_MOTION_STREAM_TIMEOUT,
                        default=self.config_entry.options.get(
                            CONF_MOTION_STREAM_TIMEOUT,
                            DEFAULT_MOTION_STREAM_TIMEOUT,
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            # 0 means "stay on until switched off".
                            min=0,
                            max=480,
                            step=5,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_WAVE_TIMEOUT,
                        default=self.config_entry.options.get(
                            CONF_WAVE_TIMEOUT, DEFAULT_WAVE_TIMEOUT
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            # 0 means "stay on until switched off".
                            min=0,
                            max=1440,
                            step=15,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_MOTION_HOLE_AXIS,
                        default=self.config_entry.options.get(
                            CONF_MOTION_HOLE_AXIS, DEFAULT_MOTION_HOLE_AXIS
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value=choice, label=choice.upper()
                                )
                                for choice in MOTION_HOLE_AXIS_CHOICES
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    probatio.Optional(
                        CONF_MOTION_SENSOR_UPDATE_S,
                        default=self.config_entry.options.get(
                            CONF_MOTION_SENSOR_UPDATE_S,
                            DEFAULT_MOTION_SENSOR_UPDATE_S,
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            # 0 means "publish every sample the ring sends".
                            min=0,
                            max=5,
                            step=0.05,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_VERTICAL_FLAT_DEG,
                        default=self.config_entry.options.get(
                            CONF_VERTICAL_FLAT_DEG, DEFAULT_VERTICAL_FLAT_DEG
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=VERTICAL_FLAT_ANCHOR_MAX_DEG,
                            step=0.1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_VERTICAL_UPRIGHT_DEG,
                        default=self.config_entry.options.get(
                            CONF_VERTICAL_UPRIGHT_DEG, DEFAULT_VERTICAL_UPRIGHT_DEG
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            # 90 is the uncorrected map; below 70 the gain
                            # would distort ordinary readings too much.
                            min=VERTICAL_UPRIGHT_ANCHOR_MIN_DEG,
                            max=90,
                            step=0.1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_MOTION_LOG_SAMPLES,
                        default=self.config_entry.options.get(
                            CONF_MOTION_LOG_SAMPLES, False
                        ),
                    ): selector.BooleanSelector(),
                    probatio.Optional(
                        CONF_ENABLE_R10_MOTION_STREAM,
                        default=self.config_entry.options.get(
                            CONF_ENABLE_R10_MOTION_STREAM, False
                        ),
                    ): selector.BooleanSelector(),
                }
                | self._touch_options(),
            ),
        )

    def _touch_options(self) -> dict[probatio.Optional, Any]:
        """Touch-surface options, for rings that have a touch surface."""
        # The same gate setup used to build (or omit) the TouchManager, so the
        # options form offers touch settings exactly when some entity reads
        # them.
        if not ring_has_touch(self.hass, self.config_entry):
            return {}
        return {
            probatio.Optional(
                CONF_TOUCH_TIMEOUT,
                default=self.config_entry.options.get(
                    CONF_TOUCH_TIMEOUT, DEFAULT_TOUCH_TIMEOUT
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    # 0 means "stay on until switched off".
                    min=0,
                    max=1440,
                    step=15,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            probatio.Optional(
                CONF_TOUCH_SLEEP_MINUTES,
                default=self.config_entry.options.get(
                    CONF_TOUCH_SLEEP_MINUTES, DEFAULT_TOUCH_SLEEP_MINUTES
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=TOUCH_SLEEP_MINUTES_MIN,
                    max=TOUCH_SLEEP_MINUTES_MAX,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            probatio.Optional(
                CONF_TOUCH_MULTI_TAP_WINDOW,
                default=self.config_entry.options.get(
                    CONF_TOUCH_MULTI_TAP_WINDOW, DEFAULT_TOUCH_MULTI_TAP_WINDOW
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    # 0 fires every tap as its own single-tap event.
                    min=MULTI_TAP_WINDOW_MIN,
                    max=MULTI_TAP_WINDOW_MAX,
                    step=0.05,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }
