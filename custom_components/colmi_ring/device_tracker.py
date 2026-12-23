"""Device tracker platform for colmi_ring: a Home/Not-Home presence entity.

The ring advertises about once a second whenever it is not connected, so
"have we heard from it lately" is an authoritative presence signal (see
``ColmiRingDataUpdateCoordinator.ring_present``). Turning that into a
``device_tracker`` entity is what puts the ring inside Home Assistant's
presence ecosystem: it can be assigned to a *Person* for Home/Away, it shows
up wherever presence is summarised, and existing presence automations work on
it unchanged - none of which a text sensor can do.

This is deliberately coarse (Home / Not Home). The *room* is the Area
sensor's job; the tracker answers only the question a Person integration and
the zone machinery understand.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.device_tracker import SourceType
from homeassistant.core import HomeAssistant, callback

# ``BaseScannerEntity`` lives in device_tracker.config_entry on HA <= 2025.x;
# 2026.x removed the re-export there (ImportError on setup of every entry,
# 2026-12) and exposes it on the device_tracker package root. Import from the
# root, falling back to the historical location for older cores.
try:
    from homeassistant.components.device_tracker import BaseScannerEntity
except ImportError:
    from homeassistant.components.device_tracker.config_entry import (  # type: ignore[no-redef]
        BaseScannerEntity,
    )

from .entity import ColmiRingEntity
from .proximity import proxy_name

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import ColmiRingDataUpdateCoordinator
    from .data import ColmiRingConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 required by the platform signature
    entry: ColmiRingConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the ring's presence entity."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities([ColmiRingDeviceTracker(coordinator)])


class ColmiRingDeviceTracker(ColmiRingEntity, BaseScannerEntity):
    """Home/Not-Home presence for the ring, from its advertisements."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Presence"
    _attr_source_type = SourceType.BLUETOOTH_LE
    _attr_icon = "mdi:bluetooth-connect"

    def __init__(self, coordinator: ColmiRingDataUpdateCoordinator) -> None:
        """Name and unique-id the tracker."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_presence"

    @callback
    def _async_on_seen(self, _seen: datetime) -> None:
        """The ring was heard from (or its area changed); refresh presence."""
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Subscribe to the seen signal so home/away flips are prompt."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.add_seen_listener(self._async_on_seen))

    @property
    def is_connected(self) -> bool:
        """True when the ring is connected or heard advertising recently."""
        return self.coordinator.ring_present

    @property
    def ip_address(self) -> None:
        """No IP: this is a bluetooth-only device."""
        return None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Name the hearing proxy and the area it resolved to."""
        source = self.coordinator.last_seen_source
        area = self.coordinator.last_seen_area
        return {
            "scanner": proxy_name(self.coordinator.hass, source) if source else None,
            "area": area.name if area is not None else None,
        }
