"""
Detect automations that still reference the removed bus-event triggers.

The 0.4.0 clean break deleted the ``colmi_ring_touch`` and
``colmi_ring_gesture`` bus events in favour of the standard event-entity
pattern (``single_press``/``multi_press`` for the tap, gesture keys for the
rest). Home Assistant validates automation YAML only structurally, so an
automation keyed to a deleted event type stays valid and simply never fires -
a silent failure. This module scans the loaded automations at setup and raises
a repair issue naming the affected ones, so the break is explicit instead.

Only the two integration-unique event-type strings are scanned
(:data:`const.LEGACY_BUS_EVENT_TYPES`): a generic ``tap`` event type could
belong to any other integration, so flagging it would risk false alarms.

The automation trigger configs are read through the automation component's
internal state (the same data the frontend uses). There is no stable public
API for it, so every access is defensive: a shape change degrades to "scan
found nothing", which is the safe direction (no issue, same behaviour as
before this module existed) rather than a crash during setup.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    LEGACY_BUS_EVENT_TYPES,
    LEGACY_TRIGGERS_ISSUE_ID,
    LEGACY_TRIGGERS_LEARN_MORE_URL,
    LOGGER,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import HomeAssistant


def find_legacy_triggers(hass: HomeAssistant) -> list[str]:
    """
    Return the entity IDs of automations with a removed-event-type trigger.

    Reads each loaded automation's trigger list and flags it when any trigger
    is an ``event`` trigger whose ``event_type`` is one of
    :data:`const.LEGACY_BUS_EVENT_TYPES`. Defensive throughout: a missing or
    reshaped automation component yields an empty list rather than raising.
    """
    try:
        automation_component = hass.data.get("automation")
        if automation_component is None:
            return []
        entities = getattr(automation_component, "entities", None)
        if not entities:
            return []

        affected: list[str] = []
        for entity_id, entity in _entity_pairs(entities):
            for trigger in _triggers_of(entity):
                if not isinstance(trigger, dict):
                    continue
                if (
                    trigger.get("platform") == "event"
                    and trigger.get("event_type") in LEGACY_BUS_EVENT_TYPES
                ):
                    affected.append(entity_id)
                    break
        return sorted(set(affected))
    except Exception:  # noqa: BLE001
        # Any unexpected shape must degrade to "scan found nothing": a repair
        # issue is a nicety, never a reason to fail config-entry setup.
        LOGGER.debug("Colmi ring: legacy trigger scan aborted, unrecognised shape")
        return []


def _entity_pairs(entities: object) -> list[tuple[str, object]]:
    """
    Normalise the core's automation-entity container into ``(id, entity)`` pairs.

    Cores have exposed this as a mapping keyed by entity ID and as a bare
    iterable of entity objects (a ``dict_values`` view); take the ID from the
    keys when there are any, otherwise from each entity's own ``entity_id`` and
    skip the ones we cannot name.
    """
    items_fn = getattr(entities, "items", None)
    if callable(items_fn):
        return [(str(entity_id), entity) for entity_id, entity in items_fn()]

    pairs: list[tuple[str, object]] = []
    for entity in cast("Iterable[object]", entities):
        entity_id = getattr(entity, "entity_id", None)
        if isinstance(entity_id, str) and entity_id:
            pairs.append((entity_id, entity))
    return pairs


def _triggers_of(entity: object) -> list:
    """
    Best-effort extraction of an automation entity's trigger list.

    The automation component keeps the parsed config on the entity; different
    cores have put it at slightly different attributes, so try the known
    shapes and fall back to an empty list.
    """
    config = getattr(entity, "entity", None)
    if config is None:
        return []
    triggers = getattr(config, "triggers", None)
    if isinstance(triggers, list):
        return triggers
    # Some cores expose the config dict directly.
    conf = getattr(config, "config", None)
    if isinstance(conf, dict):
        triggers = conf.get("trigger")
        if isinstance(triggers, list):
            return triggers
    return []


def async_check_legacy_triggers(hass: HomeAssistant) -> None:
    """
    Raise or clear the repair issue for legacy bus-event triggers.

    Called from setup: one issue per install (the registry dedupes by
    ``(domain, issue_id)``), non-persistent so it never raises a notification,
    and cleared as soon as no automation matches so fixing the last one makes
    it disappear.
    """
    affected = find_legacy_triggers(hass)
    if affected:
        ir.async_create_issue(
            hass,
            DOMAIN,
            LEGACY_TRIGGERS_ISSUE_ID,
            breaks_in_ha_version="2026.12.0",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="legacy_bus_event_triggers",
            translation_placeholders={"automations": ", ".join(affected)},
            learn_more_url=LEGACY_TRIGGERS_LEARN_MORE_URL,
        )
        LOGGER.warning(
            "Colmi ring: %s reference removed bus-event triggers and will "
            "never fire; see the repair issue for migration steps",
            ", ".join(affected),
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, LEGACY_TRIGGERS_ISSUE_ID)
