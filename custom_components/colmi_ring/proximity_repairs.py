"""
Raise a repair when a bluetooth proxy that can claim the ring has no Area.

The Area sensor reports the room of the proxy the proximity vote credits with
hearing the ring. If that proxy (or any proxy currently hearing the ring) has
no Area assigned in Home Assistant, the room cannot be determined and the
feature silently degrades to naming the radio. This is the same class of
"configured wrong, fails quietly" problem as the legacy bus-event triggers, so
it uses the same remedy: a non-persistent repair issue that lists the offenders
and clears itself as soon as they are all assigned a room.

The offenders are derived from the coordinator's sighting pool (proxies that
are actually hearing the ring) plus the currently credited proxy, so a proxy
the user removed from HA does not linger in the message.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, LOGGER, PROXY_WITHOUT_AREA_ISSUE_ID
from .proximity import find_proxy_device, proxy_name

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import ColmiRingDataUpdateCoordinator


def find_proxies_without_area(
    hass: HomeAssistant, coordinator: ColmiRingDataUpdateCoordinator
) -> list[str]:
    """
    Friendly labels of proxies hearing the ring that have no Area assigned.

    A source with no device-registry entry at all is skipped (too early after
    startup, or an unregistered scanner - flagging it would be a false alarm
    the user cannot act on); only a proxy that *is* registered but lacks an
    area is reported, because that is exactly what the user can go assign.
    """
    labels: list[str] = []
    for source in dict.fromkeys(
        [coordinator.last_seen_source, *coordinator.recent_sources()]
    ):
        if source is None:
            continue
        device = find_proxy_device(hass, source)
        if device is None:
            continue
        if device.area_id is None:
            labels.append(proxy_name(hass, source))
    return sorted(set(labels))


def async_check_proxies_without_area(
    hass: HomeAssistant, coordinator: ColmiRingDataUpdateCoordinator
) -> None:
    """
    Raise or clear the repair for area-less proxies.

    One issue per install (the registry dedupes by ``(domain, issue_id)``),
    non-persistent so it never raises a notification, and cleared as soon as no
    proxy matches so assigning the last room makes it disappear.
    """
    offenders = find_proxies_without_area(hass, coordinator)
    if offenders:
        ir.async_create_issue(
            hass,
            DOMAIN,
            PROXY_WITHOUT_AREA_ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="proxy_without_area",
            translation_placeholders={"proxies": ", ".join(offenders)},
        )
        LOGGER.debug(
            "Colmi ring: proxy/proxies without an assigned area: %s",
            ", ".join(offenders),
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, PROXY_WITHOUT_AREA_ISSUE_ID)
