"""Sensor platform for colmi_ring."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .api import sleep_stage_is_stale
from .const import (
    CONF_DEVICE_FAMILY,
    FAMILY_YCBT,
    LOGGER,
)
from .entity import ColmiRingEntity

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .colmi_codec.motion import AccelSample
    from .coordinator import ColmiRingDataUpdateCoordinator
    from .data import ColmiRingConfigEntry

ENTITY_DESCRIPTIONS = (
    SensorEntityDescription(
        key="heart_rate",
        name="Heart Rate",
        icon="mdi:heart-pulse",
        native_unit_of_measurement="bpm",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="battery_level",
        name="Battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="steps",
        name="Steps",
        icon="mdi:shoe-print",
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="distance",
        name="Distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.METERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="calories",
        name="Calories",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_CALORIE,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="spo2",
        name="Blood Oxygen",
        icon="mdi:lungs",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # HRV in milliseconds; both families fill it, by different means: the
    # Yucheng all-metrics history stream, or a Colmi on-demand real-time
    # reading (the Read HRV button). No device class fits HRV, so it rides
    # on a plain measurement sensor.
    SensorEntityDescription(
        key="hrv",
        name="Heart Rate Variability",
        icon="mdi:heart-multiple",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
)

# Skin temperature is common to both protocol families, sourced differently:
# the Yucheng all-metrics history stream (and the on-demand temperature
# session) for YCBT, and the Colmi big-data 0x25 daily log for the Colmi
# family (gated on the ring's temperature capability, see available below).
SKIN_TEMPERATURE_DESCRIPTION = SensorEntityDescription(
    key="skin_temperature",
    name="Skin Temperature",
    device_class=SensorDeviceClass.TEMPERATURE,
    native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=1,
)

# Stress comes from the Colmi daily stress ("pressure") history log, which the
# Yucheng protocol client does not implement, so this sensor is created for
# Colmi entries only. The ring fills one 0-100 score per 30-minute slot.
COLMI_ENTITY_DESCRIPTIONS = (
    SensorEntityDescription(
        key="stress",
        name="Stress",
        icon="mdi:brain",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    # The sleep stage the sleeper is in right now, sourced from the Colmi
    # big-data 0x27 log (gated on the ring's per-stage sleep capability, see
    # available below). One of the ring's four stages; the value moves through
    # them as the night progresses, so it reads as a text sensor rather than a
    # number. Yucheng rings keep their sleep in a different log and are not
    # given this entity.
    SensorEntityDescription(
        key="sleep_stage",
        name="Sleep Stage",
        icon="mdi:sleep",
        device_class=SensorDeviceClass.ENUM,
        options=["awake", "deep", "light", "rem"],
    ),
)


@dataclass(frozen=True, slots=True)
class _AccelSensor:
    """One face of the raw sample: how to describe it, and which part to read."""

    description: SensorEntityDescription
    field: str


# The raw accelerometer stream, kept as raw as the ring sends it: one sensor per
# axis, in the ring's own frame, in units of g (gravity included). No filtering,
# no tilt solving, no gesture logic -- that is what the gesture events are for.
#
# Deliberately no device class or unit enum here: the codec's unit is simply "g",
# and the ACCELERATION device class is newer than some cores this integration
# runs on, so depending on it would risk failing the whole sensor platform at
# import for a cosmetic gain. The axis icons do carry the meaning.
ACCELEROMETER_SENSORS: tuple[_AccelSensor, ...] = (
    _AccelSensor(
        SensorEntityDescription(
            key="accel_x",
            name="Acceleration X",
            icon="mdi:axis-x-arrow",
            native_unit_of_measurement="g",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=3,
        ),
        field="x",
    ),
    _AccelSensor(
        SensorEntityDescription(
            key="accel_y",
            name="Acceleration Y",
            icon="mdi:axis-y-arrow",
            native_unit_of_measurement="g",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=3,
        ),
        field="y",
    ),
    _AccelSensor(
        SensorEntityDescription(
            key="accel_z",
            name="Acceleration Z",
            icon="mdi:axis-z-arrow",
            native_unit_of_measurement="g",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=3,
        ),
        field="z",
    ),
    _AccelSensor(
        SensorEntityDescription(
            key="accel_magnitude",
            name="Acceleration",
            icon="mdi:speedometer",
            native_unit_of_measurement="g",
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=3,
        ),
        field="magnitude_g",
    ),
)

# How far the ring's hole axis is deflected from the horizontal plane, measured
# absolutely against gravity. This is the one derived value among the
# accelerometer entities, and it is deliberately its own sensor rather than
# another face of the raw sample above: the axes stay exactly as the ring sent
# them, while this number is filtered and orientation-independent.
#
# No device class and no unit enum: the angle is a plain degree count against
# gravity, not an orientation the ACCELEROMETER or ROTATION classes mean, and
# the plain "°" unit keeps the import safe on older cores.
VERTICAL_ANGLE_SENSOR = SensorEntityDescription(
    key="vertical_angle",
    name="Vertical Angle",
    icon="mdi:angle-acute",
    native_unit_of_measurement="°",
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=1,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ColmiRingConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    coordinator: ColmiRingDataUpdateCoordinator = entry.runtime_data.coordinator
    descriptions = [*ENTITY_DESCRIPTIONS, SKIN_TEMPERATURE_DESCRIPTION]
    if entry.data.get(CONF_DEVICE_FAMILY) != FAMILY_YCBT:
        descriptions.extend(COLMI_ENTITY_DESCRIPTIONS)
    async_add_entities(
        ColmiRingSensor(
            coordinator=coordinator,
            entity_description=entity_description,
        )
        for entity_description in descriptions
    )
    async_add_entities(
        [
            ColmiRingLastSeenSensor(coordinator=coordinator),
            ColmiRingLastSeenBySensor(hass, coordinator=coordinator),
            ColmiRingSignalStrengthSensor(coordinator=coordinator),
            ColmiRingAreaSensor(coordinator=coordinator),
            ColmiRingAreaLastSeenSensor(coordinator=coordinator),
        ]
    )
    # The Floor sensor only means something on an install that actually groups
    # its areas into floors; without any floor the entity would sit permanently
    # unknown, so it is created only when the current area resolves a floor.
    if coordinator.last_seen_area is not None and coordinator.last_seen_area.floor_id:
        async_add_entities([ColmiRingFloorSensor(coordinator=coordinator)])
    # The accelerometer sensors only have data while the RAW stream is on, which
    # is up to the user to switch on. Yucheng rings have no motion manager at
    # all, so they are gated out.
    if entry.runtime_data.motion is None:
        return
    async_add_entities(
        ColmiRingAccelerometerSensor(coordinator=coordinator, sensor=sensor)
        for sensor in ACCELEROMETER_SENSORS
    )
    async_add_entities(
        [
            ColmiRingVerticalAngleSensor(
                coordinator=coordinator, description=VERTICAL_ANGLE_SENSOR
            )
        ]
    )


class ColmiRingSensor(ColmiRingEntity, SensorEntity):
    """colmi_ring Sensor class."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ColmiRingDataUpdateCoordinator,
        entity_description: SensorEntityDescription,
    ) -> None:
        """Initialize the sensor class."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        if entity_description.key == "heart_rate":
            # Keep the unique id the HR sensor was originally registered with
            # (plain entry id from the base class) so its history/entity_id is
            # preserved when adding further sensors.
            self._attr_unique_id = coordinator.config_entry.entry_id
        else:
            self._attr_unique_id = (
                f"{coordinator.config_entry.entry_id}_{entity_description.key}"
            )

    @property
    def native_value(self) -> int | float | None:
        """Return the native value of the sensor."""
        data = self.coordinator.data
        if not data:
            return None
        key = self.entity_description.key
        value = data.get(key)
        if key == "sleep_stage" and self._sleep_stage_is_stale(data):
            # The sleep log only advances while the ring is reachable, so a
            # stage the coordinator keeps serving from its cache after the ring
            # has been out of range for a few poll cycles can no longer be
            # "now"; drop it to unknown rather than freeze the last known stage.
            return None
        return value

    def _sleep_stage_is_stale(self, data: dict[str, object]) -> bool:
        """True when a cached sleep stage is too old to still report as now."""
        updated = data.get("sleep_stage_timestamp")
        poll = self.coordinator.update_interval or timedelta(minutes=5)
        return sleep_stage_is_stale(
            updated if isinstance(updated, datetime) else None,
            datetime.now(tz=UTC),
            poll,
        )

    # Sensors whose presence depends on a capability the Colmi firmware reports
    # at connect time: key on the entity, value on the coordinator data key that
    # carries that capability.
    _CAPABILITY_KEY_BY_SENSOR: ClassVar[dict[str, str]] = {
        "hrv": "supports_hrv",
        "stress": "supports_stress",
        "skin_temperature": "supports_temperature",
        "sleep_stage": "supports_sleep",
    }

    @property
    def available(self) -> bool:
        """
        Gate capability-dependent sensors (HRV, stress, skin temp) on the ring.

        Only a definite ``False`` from the matching ``supports_*`` flag hides the
        sensor. A Yucheng ring sources these from its own history stream and never
        reports the Colmi capability, and a Colmi ring that has not answered the
        capability query yet leaves the key ``None``; both cases keep the sensor
        available so its history is preserved.
        """
        capability = self._CAPABILITY_KEY_BY_SENSOR.get(self.entity_description.key)
        if (
            capability is not None
            and (self.coordinator.data or {}).get(capability) is False
        ):
            return False
        return super().available

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data (adds battery charging / spo2 timestamp attrs)."""
        if self.coordinator.last_update_success and self.coordinator.data:
            if self.entity_description.key == "battery_level":
                charging = self.coordinator.data.get("battery_charging")
                if charging is not None:
                    self._attr_extra_state_attributes = {"charging": bool(charging)}
            elif self.entity_description.key == "spo2":
                timestamp = self.coordinator.data.get("spo2_timestamp")
                self._attr_extra_state_attributes = {"timestamp": timestamp}
            elif self.entity_description.key == "skin_temperature":
                timestamp = self.coordinator.data.get("skin_temperature_timestamp")
                self._attr_extra_state_attributes = {"timestamp": timestamp}
            elif self.entity_description.key == "hrv":
                timestamp = self.coordinator.data.get("hrv_timestamp")
                self._attr_extra_state_attributes = {"timestamp": timestamp}
            elif self.entity_description.key == "stress":
                timestamp = self.coordinator.data.get("stress_timestamp")
                self._attr_extra_state_attributes = {"timestamp": timestamp}
        super()._handle_coordinator_update()


class ColmiRingLastSeenSensor(ColmiRingEntity, SensorEntity):
    """
    When this ring was last heard from, to the second.

    Pushed rather than polled: the coordinator notes every advertisement HA's
    scanner sees and every GATT notification the clients receive, throttled to
    one update per second (the timestamp is floored to whole seconds, so
    repeats within a second are no-ops). Deliberately not tied to the
    coordinator's data refresh: the ring is visible long between polls, and a
    poll failure must not make the ring look unseen.

    Disabled by default: even throttled, this entity can write a recorder row
    every second whenever the ring is in range, which is far more history than
    most users want to pay for. Enable it per-install if second-granular
    presence history is wanted; its availability and recent value are useful
    even while disabled, via the entity's diagnostics.
    """

    _attr_has_entity_name = True
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: ColmiRingDataUpdateCoordinator) -> None:
        """Name and unique-id the sensor (the seen signal comes in added)."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_last_seen"
        self._attr_name = "Last Seen"

    @callback
    def _async_on_seen(self, _seen: datetime) -> None:
        """The ring was just heard from; repaint now, not at the next poll."""
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Subscribe to the (throttled) seen signal once fully added."""
        await super().async_added_to_hass()
        # Subscribed here rather than in __init__: a seen event can fire from
        # the bluetooth scanner at any moment, and writing state before the
        # entity is registered would raise.
        self.async_on_remove(self.coordinator.add_seen_listener(self._async_on_seen))

    @property
    def native_value(self) -> datetime | None:
        """The last (second-floored) time any traffic from the ring arrived."""
        return self.coordinator.last_seen


class ColmiRingLastSeenBySensor(ColmiRingEntity, SensorEntity):
    """
    Which bluetooth adapter last heard the ring: the local one or a proxy.

    Every advertisement HA's stack processes carries the ``source`` of the
    scanner that heard it - for an ESPHome proxy that is the proxy's MAC,
    which is also how the proxy is registered as a device. Mapping it back
    through the device registry gives the proxy's friendly name, so the
    state of this sensor is e.g. "Living Room Proxy" (or "Home Assistant"
    when the host's own adapter heard the ring). The area id of the proxy
    device, if it has one, is exposed as an attribute, which makes
    whole-area zoning templates trivial.

    Which proxy is credited is decided by a top-K vote over the ring's
    recent advertisements (see
    ColmiRingDataUpdateCoordinator._async_credit_proxy): of the strongest
    K samples in the pool, the proxy holding the most of them wins, and
    the current one keeps the credit unless a challenger beats its slot
    count by a configurable margin. Voting on signal strength rather than
    raw counts, with that handover margin, means overlapping coverage and
    uneven proxy capture rates never oscillate the state, so history
    records room changes rather than radio noise.

    Push-driven like the Last Seen sensor, but state changes only when the
    credit moves, so history stays sparse.

    Disabled by default: the Area / Area Last Seen sensors answer the question
    most users actually ask ("which room is it in") in the friendly form,
    whereas this one names the *proxy*, which matters mainly when debugging the
    vote itself. The default only applies to registry entries that do not exist
    yet, so installations that already have the entity enabled keep it enabled
    (the registry stores their choice) - exactly the migration we want, with no
    code to run for it.

    GATT notifications (while a link is open) carry no source, so during a
    poll or stream the value is simply retained between advertisements.
    """

    _attr_has_entity_name = True
    # "Seen by", not "Last seen by": the value is the proxy credited by the
    # top-K proximity vote, not literally the last advertiser.
    _attr_name = "Seen by"
    _attr_icon = "mdi:bluetooth-audio"
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, hass: HomeAssistant, coordinator: ColmiRingDataUpdateCoordinator
    ) -> None:
        """Keep the hass reference for device-registry name lookups."""
        super().__init__(coordinator)
        self._hass = hass
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_last_seen_by"
        self._last_reported_source: str | None = None

    @callback
    def _async_on_seen(self, _seen: datetime) -> None:
        """Repaint when the observer changed (or before the first report)."""
        source = self.coordinator.last_seen_source
        if source != self._last_reported_source:
            self._last_reported_source = source
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Subscribe to the seen signal once fully added."""
        await super().async_added_to_hass()
        # Seed so the first advertisement after setup repaints, and paint now
        # in case the ring was already heard before this entity existed.
        self._last_reported_source = None
        self.async_on_remove(self.coordinator.add_seen_listener(self._async_on_seen))
        self._last_reported_source = self.coordinator.last_seen_source
        self.async_write_ha_state()

    def _proxy_device(self, source: str) -> dr.DeviceEntry | None:
        """Find the proxy/adapter device whose bluetooth MAC is ``source``.

        The proxy belongs to the bluetooth/ESPHome integration, not this
        entry, so the lookup is cross-entry: ``async_get_devices`` with no
        ``config_entry_id`` searches every entry (``async_get_device`` and
        ``async_get_device_by_connection`` are scoped to one entry and would
        miss it). The first match wins, as before.
        """
        registry = dr.async_get(self._hass)
        for candidate in (source, source.upper(), source.lower()):
            devices = registry.async_get_devices(
                connections={(dr.CONNECTION_BLUETOOTH, candidate)}
            )
            if devices:
                return devices[0]
        return None

    @property
    def native_value(self) -> str | None:
        """Name of the adapter that last heard the ring, None until it has."""
        source = self.coordinator.last_seen_source
        if source is None:
            return None
        device = self._proxy_device(source)
        if device is None:
            # Not (yet) in the registry: fall back to the raw source so the
            # sensor still zoning-ably distinguishes the observers.
            return source
        return device.name_by_user or device.name or source

    @property
    def available(self) -> bool:
        """Unknown until the first advertisement has been seen."""
        return self.coordinator.last_seen_source is not None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Expose the raw source and the proxy's area for zoning templates."""
        source = self.coordinator.last_seen_source
        attrs: dict[str, object] = {"source": source}
        if source is not None and (device := self._proxy_device(source)):
            attrs["area_id"] = device.area_id
        return attrs


class ColmiRingSignalStrengthSensor(ColmiRingEntity, SensorEntity):
    """
    The ring's signal strength, as the credited proxy has been hearing it.

    HA's bluetooth stack carries the hearing adapter's own ``rssi`` (dBm)
    alongside every advertisement, so this is free - no extra scanning. The
    value is the RSSI of the most recent advertisement the credited proxy
    heard (the same proxy the Seen by sensor names) - that proxy's live
    view of the ring, never another proxy's stronger reading. It jitters
    like raw RSSI does; staleness is the Last Seen sensor's job.

    Disabled by default: RSSI jitters by several dB between consecutive
    advertisements, so while enabled every (once-per-second, throttled) seen
    notification is a genuine state change and a recorder row - the same
    history cost as the Last Seen sensor. Enable per-install if RSSI history
    is wanted; the live value and its attributes are available through
    diagnostics while disabled, and a template sensor can snapshot it on
    gesture events without paying continuous history.

    RSSI is a rough distance proxy at best: body shadowing, orientation and
    antenna pattern move it more than a metre of distance does. Fine as a
    "roughly here vs roughly gone" signal next to the zonal Seen by
    value; not a ranging measurement.
    """

    _attr_has_entity_name = True
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_name = "Signal Strength"

    def __init__(self, coordinator: ColmiRingDataUpdateCoordinator) -> None:
        """Name and unique-id the sensor (the seen signal drives repaints)."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_signal_strength"

    @callback
    def _async_on_seen(self, _seen: datetime) -> None:
        """The ring was just heard from; repaint with the fresh RSSI."""
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Subscribe to the (throttled) seen signal once fully added."""
        await super().async_added_to_hass()
        # Subscribed here rather than in __init__: a seen event can fire from
        # the bluetooth scanner at any moment, and writing state before the
        # entity is registered would raise.
        self.async_on_remove(self.coordinator.add_seen_listener(self._async_on_seen))

    @property
    def native_value(self) -> int | None:
        """dBm of the credited proxy's most recent hearing of the ring."""
        return self.coordinator.last_seen_rssi


class ColmiRingSeenSensorBase(ColmiRingEntity, SensorEntity):
    """
    Shared plumbing for the proximity sensors that repaint on a seen event.

    The Area/Floor sensors and the Last Seen by sensor all read the credited
    proxy's registry data, so they all want the same thing: subscribe to the
    coordinator's seen signal once registered, and repaint whenever it fires
    (which includes a registry change, see async_start_area_tracking).
    """

    _attr_has_entity_name = True

    async def async_added_to_hass(self) -> None:
        """Subscribe to the (throttled) seen signal once fully added."""
        await super().async_added_to_hass()
        # Subscribed here rather than in __init__: a seen event can fire from
        # the bluetooth scanner at any moment, and writing state before the
        # entity is registered would raise.
        self.async_on_remove(self.coordinator.add_seen_listener(self._repaint))


class ColmiRingAreaSensor(ColmiRingSeenSensorBase):
    """
    Which room the ring is in: the Area of the proxy credited with hearing it.

    This is the Home Assistant-native answer to "what room is the ring in":
    the user assigns each bluetooth proxy to an Area once in HA's own UI, and
    the ring inherits that Area through the proxy the proximity vote credits.
    The coordinator assigns the ring's own device entry to the same Area
    (see ``proximity.async_assign_ring_area``), so the device page and
    area-filtered dashboards follow too; this sensor is the readable
    mirror of that assignment. The state is the Area's name; the Area's
    ``area_id`` (and the floor id, when the area belongs to one) are exposed
    as attributes so automations and templates key on the stable id rather
    than the display name.

    Deliberately a plain text sensor rather than ``SensorDeviceClass.ENUM``:
    the set of areas is dynamic (the user can add rooms at any time) and
    ENUM's contract requires a static ``options`` list, which would go stale.

    When the credited proxy has no Area assigned the state is ``None`` and the
    ``seen_by`` attribute still names the proxy, so nothing is silently lost;
    the ``proxy_without_area`` repair is what tells the user to fix it.
    """

    _attr_name = "Area"
    _attr_icon = "mdi:land-plots-marker"

    def __init__(self, coordinator: ColmiRingDataUpdateCoordinator) -> None:
        """Name and unique-id the Area sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_area"

    @property
    def native_value(self) -> str | None:
        """Name of the area the credited proxy stands for, None until known."""
        area = self.coordinator.last_seen_area
        return area.name if area is not None else None

    @property
    def icon(self) -> str:
        """The area's own icon when it has one, else the room default."""
        area = self.coordinator.last_seen_area
        if area is not None and area.icon:
            return area.icon
        return self._attr_icon

    @property
    def available(self) -> bool:
        """Unknown until the ring has been heard by a proxy."""
        return self.coordinator.last_seen_source is not None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Expose the stable area/floor ids and the proxy that decided them."""
        area = self.coordinator.last_seen_area
        if area is None:
            return {"source": self.coordinator.last_seen_source}
        return {
            "area_id": area.area_id,
            "floor_id": area.floor_id,
            "source": area.source,
        }


class ColmiRingFloorSensor(ColmiRingSeenSensorBase):
    """
    Which floor the ring is on, from its current Area's floor.

    Follows HA's floor registry: an Area belongs to a Floor, so once the Area
    sensor resolves, the floor comes along for free. Created only on installs
    that group areas into floors (see async_setup_entry), so installs without
    floors never see a permanently-unknown entity.
    """

    _attr_name = "Floor"
    _attr_icon = "mdi:selection-marker"

    def __init__(self, coordinator: ColmiRingDataUpdateCoordinator) -> None:
        """Name and unique-id the Floor sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_floor"

    @property
    def native_value(self) -> str | None:
        """Name of the floor of the ring's current area, None when unresolvable."""
        area = self.coordinator.last_seen_area
        return area.floor_name if area is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Expose the floor id and level alongside the name."""
        area = self.coordinator.last_seen_area
        if area is None:
            return {}
        return {"floor_id": area.floor_id, "floor_level": area.floor_level}


class ColmiRingAreaLastSeenSensor(ColmiRingSeenSensorBase, RestoreSensor):
    """
    The last room the ring was credited with, sticky across restarts.

    Where the Area sensor goes ``None`` the moment the credited proxy loses its
    area (a handover to an area-less proxy, or the ring going quiet), this one
    keeps the last non-empty area name. That is what an automation wants for
    "the ring left the Kitchen" logic: a value that does not blink to unknown
    on every gap. Restored from the recorder on startup so a restart does not
    fire spurious state transitions.
    """

    _attr_name = "Area Last Seen"
    _attr_icon = "mdi:history"

    def __init__(self, coordinator: ColmiRingDataUpdateCoordinator) -> None:
        """Name and unique-id the Area Last Seen sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_area_last_seen"

    async def async_added_to_hass(self) -> None:
        """Restore the persisted area name, then adopt the live value."""
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            self._attr_native_value = str(last.native_value)
            self.coordinator.area_last_seen = str(last.native_value)

    @property
    def native_value(self) -> str | None:
        """The last non-empty area name the ring was credited with."""
        return self.coordinator.area_last_seen


class ColmiRingAccelerometerSensor(ColmiRingEntity, SensorEntity):
    """
    One axis (or the magnitude) of the ring's live RAW accelerometer stream.

    Push-driven instead of polled: these values only exist while the connection
    is held open with the stream on, so the motion manager says "there is a new
    sample" and we re-read :attr:`MotionManager.last_sample`. Consequently the
    sensors are ``unknown`` whenever the Motion Stream switch is off, which is
    the honest answer rather than a stale last reading.

    The number is whatever the ring sent, divided only by the full-scale
    conversion: no low-pass filter, no gravity removal, no orientation solving.
    Expect roughly ``1.0 g`` on whichever axis points up when the hand is still.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ColmiRingDataUpdateCoordinator,
        sensor: _AccelSensor,
    ) -> None:
        """Initialize one accelerometer sensor."""
        super().__init__(coordinator)
        self.entity_description = sensor.description
        self._field = sensor.field
        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_{sensor.description.key}"
        )
        self._unsubscribe: Callable[[], None] | None = None

    @property
    def native_value(self) -> float | None:
        """Return the current value of this axis, or None between sessions."""
        motion = self._motion_manager()
        sample: AccelSample | None = motion.last_sample if motion else None
        if sample is None:
            return None
        return getattr(sample, self._field)

    async def async_added_to_hass(self) -> None:
        """Start following the stream once the entity is registered."""
        await super().async_added_to_hass()
        motion = self._motion_manager()
        if motion is None:  # pragma: no cover - setup order guard
            LOGGER.debug(
                "Colmi ring accelerometer sensor %s has no motion manager",
                self.entity_description.key,
            )
            return
        self._unsubscribe = motion.add_sample_listener(self._on_sample)
        self.async_on_remove(self._unsubscribe)

    @callback
    def _on_sample(self) -> None:
        """The manager published a sample; republish our part of it."""
        self.async_write_ha_state()


class ColmiRingVerticalAngleSensor(ColmiRingEntity, SensorEntity):
    """
    How far the ring's hole axis is tilted from horizontal.

    Push-driven like the axis sensors, but reading the vertical angle tracker's
    answer rather than a raw sample. The value is the elevation, in degrees, of
    the axis through the ring hole above the horizontal plane, always between
    ``0`` and ``90``: ``0`` when the hole axis is horizontal (the ring is being
    held flat, with little or no gravity along that axis), ``90`` when it points
    at the sky or the floor (about 1 g along it, either sign).

    Three properties are worth knowing before building an automation on it:

    * it is absolute. Nothing is zeroed against a starting pose, so the reading
      cannot drift and needs no calibration;
    * it is insensitive to rotation in the horizontal plane: spinning the ring
      like a doorknob (or turning the hand) leaves the elevation of the axis
      alone, which is a property of gravity, not of this code;
    * it folds the two vertical ends together: the ring tip pointing up and
      pointing down both read 90.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ColmiRingDataUpdateCoordinator,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize the vertical angle sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{description.key}"

    @property
    def native_value(self) -> float | None:
        """Return the current angle, or None until the stream has a sample."""
        motion = self._motion_manager()
        return motion.last_angle_deg if motion is not None else None

    async def async_added_to_hass(self) -> None:
        """Start following the stream once the entity is registered."""
        await super().async_added_to_hass()
        motion = self._motion_manager()
        if motion is None:  # pragma: no cover - setup order guard
            LOGGER.debug(
                "Colmi vertical angle sensor %s has no motion manager",
                self.entity_description.key,
            )
            return
        self.async_on_remove(motion.add_sample_listener(self._on_sample))

    @callback
    def _on_sample(self) -> None:
        """The manager published a sample; republish our angle from it."""
        self.async_write_ha_state()
