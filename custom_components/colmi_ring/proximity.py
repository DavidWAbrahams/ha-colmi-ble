"""
Resolve what a bluetooth proxy (adapter) means in Home Assistant terms.

The coordinator credits one *source* - the MAC of the adapter that heard an
advertisement - with hearing the ring. Turning that MAC into something a user
acts on ("the ring is in the Kitchen") is a two-step registry walk: source ->
device entry (registered by the bluetooth/ESPHome/Shelly integration) -> the
Area that entry sits in, and from there the Area's floor.

This module owns that walk so the ``Seen by``/``Area``/``Floor``/``Area Last
Seen`` sensors, the ``device_tracker`` entity and the area-less-proxy repair
all answer from one implementation. They previously each re-derived the device
entry, which is how the ``Seen by`` sensor came to report a raw MAC while a
sibling sensor reported a friendly name.

Every lookup is defensive: registries change under us (a proxy can be removed,
an area renamed or deleted) between the coordinator's vote and an entity's
repaint, so a miss yields ``None`` and the caller decides its own fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import floor_registry as fr

from .const import DOMAIN, LOGGER

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@dataclass(frozen=True, slots=True)
class ProxyArea:
    """
    The Home Assistant location a proxy stands for.

    ``name``/``icon`` are what an entity reports as state/icon; ``area_id``
    and ``floor_id`` are what automations and templates key on. ``name`` is
    ``None`` when the proxy is known but has no area assigned - the caller
    then either falls back to the proxy's friendly name (the ``Seen by``
    sensor) or raises the area-less repair (``proximity_repairs``).
    """

    source: str
    name: str | None
    area_id: str | None
    icon: str | None
    floor_id: str | None = None
    floor_name: str | None = None
    floor_level: int | None = None


def find_proxy_device(hass: HomeAssistant, source: str) -> dr.DeviceEntry | None:
    """
    Find the proxy/adapter device whose bluetooth MAC is ``source``.

    The proxy belongs to the bluetooth/ESPHome integration, not this config
    entry, so the lookup is cross-entry: ``async_get_devices`` with no
    ``config_entry_id`` searches every entry (``async_get_device`` and
    ``async_get_device_by_connection`` are scoped to one entry and would miss
    it). The first match wins.

    HA has stored bluetooth connections upper-cased for a long time but the
    coordinator's ``source`` and older registries may differ in case, so all
    three spellings are tried.

    A registry that cannot be reached (setup races, or a non-HA runtime) reads
    as "unknown proxy" rather than raising: the seen path must never fail just
    because a location could not be resolved.
    """
    try:
        registry = dr.async_get(hass)
        if registry is None:
            return None
        for candidate in (source, source.upper(), source.lower()):
            devices = registry.async_get_devices(
                connections={(dr.CONNECTION_BLUETOOTH, candidate)}
            )
            if devices:
                return devices[0]
    except (TypeError, AttributeError):
        return None
    return None


def proxy_name(hass: HomeAssistant, source: str) -> str:
    """Friendly name of the proxy that heard the ring, falling back to ``source``.

    Prefers the user's own rename (``name_by_user``) over the integration
    default, so a proxy the user labelled "Kitchen" reports as "Kitchen".
    """
    device = find_proxy_device(hass, source)
    if device is None:
        return source
    return device.name_by_user or device.name or source


def resolve_proxy_area(hass: HomeAssistant, source: str) -> ProxyArea | None:
    """
    Resolve a proxy source MAC to its Area (and that Area's floor).

    Returns ``None`` only when the proxy is not in the device registry at all
    (too early after startup, or a scanner that HA never registered); a proxy
    that is registered but has no area assigned still returns a ``ProxyArea``,
    with ``area_id``/``name`` left ``None`` so the caller can distinguish
    "unknown proxy" from "proxy with no room" - the latter is what the repair
    reports.
    """
    device = find_proxy_device(hass, source)
    if device is None:
        return None

    area_id = device.area_id
    if area_id is None:
        return ProxyArea(source=source, name=None, area_id=None, icon=None)

    area = ar.async_get(hass).async_get_area(area_id)
    if area is None:
        # Area deleted while still referenced by the device entry.
        return ProxyArea(source=source, name=None, area_id=None, icon=None)

    # Reuse the registry key rather than reading it back off the entry:
    # AreaEntry.id/area_id was renamed across HA versions (2026.x removed the
    # area_id attribute, crashing every advertisement callback, 2026-12).
    result = ProxyArea(
        source=source,
        name=area.name,
        area_id=area_id,
        icon=area.icon,
        floor_id=area.floor_id,
    )
    if area.floor_id is not None:
        floor = fr.async_get(hass).async_get_floor(area.floor_id)
        if floor is not None:
            return ProxyArea(
                source=source,
                name=area.name,
                area_id=area_id,
                icon=area.icon,
                floor_id=area.floor_id,
                floor_name=floor.name,
                floor_level=floor.level,
            )
    return result


def async_assign_ring_area(
    hass: HomeAssistant, entry_id: str, area_id: str | None
) -> bool:
    """
    Assign the ring's own device entry to ``area_id`` in the device registry.

    The write half of :func:`resolve_proxy_area`: the coordinator resolves
    the credited proxy's area (the read) and then asks here to make the
    *ring's* device entry live in that same area, so the ring follows the
    user around - its device page, area-filtered dashboards and
    area-based automations all see the room the nearest proxy stands for,
    not just the Area sensor.

    Only ever *sets* an area, never clears one: ``None`` (no credit yet,
    an unregistered proxy, or a proxy with no area of its own) is a no-op,
    so a handover to an area-less proxy - or a quiet ring - leaves the
    last known area in place rather than blanking it, mirroring the
    sticky ``area_last_seen`` behaviour. And a call naming the area the
    device already sits in is a no-op: :func:`async_update_device` fires
    ``EVENT_DEVICE_REGISTRY_UPDATED``, which the coordinator listens to
    and re-resolves from, so without the dedupe every registry event
    would re-trigger an assignment (and a second event) forever.

    Returns True when the registry entry actually changed. Like the
    read walk, this never raises: the registry may be unreachable during
    setup races, and the seen path must not fail because a location
    could not be written. Runs synchronously on the event loop, matching
    ``DeviceRegistry.async_update_device`` (a ``@callback``, not a
    coroutine).
    """
    if not area_id:
        return False
    try:
        registry = dr.async_get(hass)
        if registry is None:
            return False
        # The ring's entry is this integration's own, keyed exactly as
        # ColmiRingEntity registers it: (DOMAIN, entry_id). The
        # per-entry identifier lookup (as in ring_identity) is the
        # supported replacement for the deprecated async_get_device.
        device = registry.async_get_device_by_identifier((DOMAIN, entry_id), entry_id)
        if device is None or device.area_id == area_id:
            return False
        registry.async_update_device(device_id=device.id, area_id=area_id)
    except (TypeError, AttributeError, KeyError):
        LOGGER.debug(
            "Colmi ring: could not assign ring device to area %s",
            area_id,
            exc_info=True,
        )
        return False
    LOGGER.debug(
        "Colmi ring: assigned ring device (entry %s) to area %s", entry_id, area_id
    )
    return True
