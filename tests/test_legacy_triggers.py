"""
Tests for the legacy bus-event trigger scan and its repair issue.

The 0.4.0 clean break removed the ``colmi_ring_touch`` / ``colmi_ring_gesture``
bus events; ``legacy_triggers`` scans the loaded automations for triggers that
still reference them and raises a repair issue so the break is explicit rather
than a silent no-op. These tests drive the scan against a fake automation
component and the issue recorder stubbed in ``conftest``.
"""

from __future__ import annotations

import sys
import types

from custom_components.colmi_ring import legacy_triggers
from custom_components.colmi_ring.const import (
    DOMAIN,
    LEGACY_TRIGGERS_ISSUE_ID,
)

# The recorder stub conftest installed for homeassistant.helpers.issue_registry.
_issue_mod = sys.modules["homeassistant.helpers.issue_registry"]


def _get_recorder():
    """Fetch the shared recorder instance conftest wired into the stub module."""
    return getattr(_issue_mod, "_recorder", None)


class _FakeConfig:
    """Stands in for an automation entity's parsed config."""

    def __init__(self, triggers):
        self.triggers = triggers


class _FakeEntity:
    """Stands in for one entry in the automation component's entities dict."""

    def __init__(self, triggers, entity_id=None):
        self.entity = _FakeConfig(triggers)
        if entity_id is not None:
            self.entity_id = entity_id


class _FakeAutomation:
    """Stands in for hass.data['automation']."""

    def __init__(self, entities):
        self.entities = entities


class _FakeHass:
    def __init__(self, automation=None):
        self.data = {"automation": automation} if automation is not None else {}


def _reset():
    rec = _get_recorder()
    if rec is not None:
        rec.reset()


def test_finds_legacy_touch_trigger() -> None:
    hass = _FakeHass(
        _FakeAutomation(
            {
                "automation.old_tap": _FakeEntity(
                    [
                        {
                            "platform": "event",
                            "event_type": "colmi_ring_touch",
                        }
                    ]
                ),
            }
        )
    )
    assert legacy_triggers.find_legacy_triggers(hass) == ["automation.old_tap"]


def test_finds_legacy_gesture_trigger() -> None:
    hass = _FakeHass(
        _FakeAutomation(
            {
                "automation.old_wave": _FakeEntity(
                    [{"platform": "event", "event_type": "colmi_ring_gesture"}]
                ),
            }
        )
    )
    assert legacy_triggers.find_legacy_triggers(hass) == ["automation.old_wave"]


def test_ignores_modern_triggers() -> None:
    hass = _FakeHass(
        _FakeAutomation(
            {
                "automation.new": _FakeEntity(
                    [
                        {"platform": "event", "event_type": "single_press"},
                        {"platform": "event", "event_type": "multi_press"},
                        {"platform": "event", "event_type": "wave"},
                    ]
                ),
            }
        )
    )
    assert legacy_triggers.find_legacy_triggers(hass) == []


def test_ignores_generic_tap_event_type() -> None:
    """A bare 'tap' could belong to any integration: never flagged."""
    hass = _FakeHass(
        _FakeAutomation(
            {
                "automation.other": _FakeEntity(
                    [{"platform": "event", "event_type": "tap"}]
                )
            }
        )
    )
    assert legacy_triggers.find_legacy_triggers(hass) == []


def test_ignores_non_event_platform() -> None:
    hass = _FakeHass(
        _FakeAutomation(
            {
                "automation.state": _FakeEntity(
                    [{"platform": "state", "entity_id": "light.x"}]
                ),
            }
        )
    )
    assert legacy_triggers.find_legacy_triggers(hass) == []


def test_missing_automation_component_is_safe() -> None:
    """No automation component loaded: scan returns empty, never raises."""
    hass = _FakeHass(automation=None)
    assert legacy_triggers.find_legacy_triggers(hass) == []


def test_malformed_entity_is_safe() -> None:
    """An entity with no readable triggers degrades to 'not affected'."""
    hass = _FakeHass(_FakeAutomation({"automation.broken": types.SimpleNamespace()}))
    assert legacy_triggers.find_legacy_triggers(hass) == []


def test_handles_dict_values_container() -> None:
    """
    Cores that expose `entities` as a dict_values view are still scanned.

    Regression: 0.4.x called ``entities.items()`` unconditionally, which raised
    ``AttributeError: 'dict_values' object has no attribute 'items'`` and failed
    the whole config-entry setup.
    """
    source = {
        "automation.old_tap": _FakeEntity(
            [{"platform": "event", "event_type": "colmi_ring_touch"}],
            entity_id="automation.old_tap",
        ),
        "automation.new": _FakeEntity(
            [{"platform": "event", "event_type": "single_press"}],
            entity_id="automation.new",
        ),
    }
    hass = _FakeHass(_FakeAutomation(source.values()))
    assert legacy_triggers.find_legacy_triggers(hass) == ["automation.old_tap"]


def test_unnamed_entities_are_skipped() -> None:
    """A bare iterable whose members have no usable entity_id yields nothing."""
    hass = _FakeHass(
        _FakeAutomation([{"platform": "event", "event_type": "colmi_ring_touch"}])
    )
    assert legacy_triggers.find_legacy_triggers(hass) == []


def test_exploding_component_is_safe() -> None:
    """Anything unexpected from the core degrades to an empty scan, never raises."""

    class _ExplodingAutomation:
        @property
        def entities(self):  # pragma: no cover - accessed via getattr
            raise RuntimeError("reshaped core")

    hass = _FakeHass(_ExplodingAutomation())
    assert legacy_triggers.find_legacy_triggers(hass) == []


def test_check_creates_issue_for_legacy_trigger() -> None:
    _reset()
    hass = _FakeHass(
        _FakeAutomation(
            {
                "automation.b": _FakeEntity(
                    [{"platform": "event", "event_type": "colmi_ring_touch"}]
                ),
            }
        )
    )
    legacy_triggers.async_check_legacy_triggers(hass)
    rec = _get_recorder()
    assert rec is not None
    assert len(rec.created) == 1
    issue = rec.created[0]
    assert issue["domain"] == DOMAIN
    assert issue["issue_id"] == LEGACY_TRIGGERS_ISSUE_ID
    assert issue["translation_placeholders"]["automations"] == "automation.b"
    assert issue["is_persistent"] is False
    assert rec.deleted == []


def test_check_deletes_issue_when_clean() -> None:
    _reset()
    hass = _FakeHass(
        _FakeAutomation(
            {
                "automation.new": _FakeEntity(
                    [{"platform": "event", "event_type": "single_press"}]
                ),
            }
        )
    )
    legacy_triggers.async_check_legacy_triggers(hass)
    rec = _get_recorder()
    assert rec is not None
    assert rec.created == []
    assert (DOMAIN, LEGACY_TRIGGERS_ISSUE_ID) in rec.deleted
