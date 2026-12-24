"""
Tests for the Bermuda-inspired proximity additions.

Covers the pieces added for plans/bermuda-learnings.md:

- the challenger freshness guard in the top-K vote (D),
- ``recent_sources`` used by the area-less-proxy repair (B),
- ``find_proxies_without_area`` / ``async_check_proxies_without_area`` (B),
- the proxy -> Area resolver in ``proximity`` (A/G plumbing),
- the Area sensor's state selection (A).

The coordinator and entities are built with ``__new__`` plus the few attributes
each tested path actually reads, so the tests exercise the real methods without
the HA runtime (which conftest stubs away).
"""

from __future__ import annotations

import time
from collections import deque
from types import SimpleNamespace

import pytest

from custom_components.colmi_ring import coordinator as coordinator_module
from custom_components.colmi_ring import proximity, proximity_repairs
from custom_components.colmi_ring.const import (
    CONF_AUTO_ASSIGN_AREA,
    CONF_PROXIMITY_MIN_RSSI,
    CONF_PROXIMITY_SAMPLES_N,
    CONF_PROXIMITY_TOP_K,
    CONF_PROXIMITY_VOTE_MARGIN,
    DEFAULT_PROXIMITY_MIN_RSSI,
    DOMAIN,
    PROXIMITY_CHALLENGE_MAX_AGE_S,
    PROXIMITY_MIN_RSSI_MAX,
    PROXIMITY_MIN_RSSI_MIN,
    PROXY_WITHOUT_AREA_ISSUE_ID,
    clamp_proximity_min_rssi,
)
from custom_components.colmi_ring.coordinator import (
    ColmiRingDataUpdateCoordinator,
    _Sighting,
)
from custom_components.colmi_ring.proximity import ProxyArea

# The recorder stub conftest installed for homeassistant.helpers.issue_registry.
_issue_mod = __import__("sys").modules["homeassistant.helpers.issue_registry"]


# ---------------------------------------------------------------------------
# Coordinator fixture: the real methods over hand-set attributes.
# ---------------------------------------------------------------------------


def _make_coordinator(sightings, options=None, last_seen_source=None):
    """A real coordinator object with only the state the vote path touches."""
    coord = ColmiRingDataUpdateCoordinator.__new__(ColmiRingDataUpdateCoordinator)
    coord._sightings = deque(sightings)
    coord.last_seen_source = last_seen_source
    coord.last_seen_rssi = None
    coord.config_entry = SimpleNamespace(
        options=options
        or {
            CONF_PROXIMITY_SAMPLES_N: 45,
            CONF_PROXIMITY_TOP_K: 12,
            CONF_PROXIMITY_VOTE_MARGIN: 0,
        }
    )
    return coord


def _pool(source, count, *, now, age_each=0.0, signal=-50):
    """``count`` chronological (oldest-first) sightings from ``source``.

    The newest sighting sits at ``now - age_each`` (the last element), each
    earlier one 1 s older - matching the sightings deque's chronological
    order, which ``newest_when_of`` scans from the end.
    """
    return [
        _Sighting(when=now - age_each - (count - 1 - i), source=source, signal=signal)
        for i in range(count)
    ]


class TestChallengeFreshnessGuard:
    """D: a challenger may only unseat the incumbent on fresh evidence."""

    def test_stale_challenger_cannot_win(self):
        now = time.monotonic()
        # Incumbent A holds 4 slots; challenger B has 6 but all of them are
        # older than PROXIMITY_CHALLENGE_MAX_AGE_S (dual-report lag: B's
        # copies simply aged out here before A's did).
        sightings = _pool("A", 4, now=now, signal=-60)
        sightings += _pool(
            "B", 6, now=now, age_each=PROXIMITY_CHALLENGE_MAX_AGE_S + 10, signal=-50
        )
        coord = _make_coordinator(sightings, last_seen_source="A")
        winner, _ = coord._async_credit_proxy(now)
        assert winner == "A"

    def test_fresh_challenger_wins(self):
        now = time.monotonic()
        sightings = _pool("A", 4, now=now, signal=-60)
        sightings += _pool("B", 6, now=now, age_each=1.0, signal=-50)
        coord = _make_coordinator(sightings, last_seen_source="A")
        winner, _ = coord._async_credit_proxy(now)
        assert winner == "B"

    def test_exactly_at_limit_is_fresh(self):
        now = time.monotonic()
        sightings = _pool("A", 4, now=now, signal=-60)
        sightings += _pool(
            "B", 6, now=now, age_each=PROXIMITY_CHALLENGE_MAX_AGE_S, signal=-50
        )
        coord = _make_coordinator(sightings, last_seen_source="A")
        winner, _ = coord._async_credit_proxy(now)
        assert winner == "B"


class TestSignalFloor:
    """The configured dBm floor keeps far rings (the neighbor's house) out."""

    def test_sub_floor_proxy_gets_no_credit(self):
        # Every sample of the only hearing proxy is below the floor: the vote
        # reports no credit instead of crowning the least-bad proxy.
        now = time.monotonic()
        sightings = _pool("Neighbor", 6, now=now, signal=-100)
        coord = _make_coordinator(sightings, last_seen_source=None)
        winner, score = coord._async_credit_proxy(now)
        assert winner is None
        assert score is None

    def test_over_floor_proxy_still_wins(self):
        # Same pool one dB stronger than the floor: normal plurality resumes.
        now = time.monotonic()
        sightings = _pool("Kitchen", 6, now=now, signal=DEFAULT_PROXIMITY_MIN_RSSI)
        coord = _make_coordinator(sightings, last_seen_source=None)
        winner, _ = coord._async_credit_proxy(now)
        assert winner == "Kitchen"

    def test_floor_beats_more_sub_floor_slots(self):
        # Neighbor holds K slots but all sub-floor; the distant-but-honest
        # proxy with one above-floor sighting gets the credit.
        now = time.monotonic()
        sightings = _pool("Neighbor", 6, now=now, signal=-100)
        sightings += _pool("Kitchen", 1, now=now, signal=-70)
        coord = _make_coordinator(
            sightings,
            options={
                CONF_PROXIMITY_SAMPLES_N: 45,
                CONF_PROXIMITY_TOP_K: 3,
                CONF_PROXIMITY_VOTE_MARGIN: 0,
                CONF_PROXIMITY_MIN_RSSI: -90,
            },
            last_seen_source=None,
        )
        winner, _ = coord._async_credit_proxy(now)
        assert winner == "Kitchen"

    def test_unmeasured_sightings_are_exempt(self):
        # Level-less sightings keep voting (a proxy that reports no RSSI must
        # not be blinded), even while every measured one sits below the floor.
        now = time.monotonic()
        sightings = _pool("Silent", 3, now=now, signal=None)
        sightings += _pool("Faint", 3, now=now, signal=-120)
        coord = _make_coordinator(sightings, last_seen_source=None)
        winner, _ = coord._async_credit_proxy(now)
        assert winner == "Silent"

    def test_option_clamps_and_falls_back(self):
        assert clamp_proximity_min_rssi(None) == DEFAULT_PROXIMITY_MIN_RSSI
        assert clamp_proximity_min_rssi("garbage") == DEFAULT_PROXIMITY_MIN_RSSI
        assert clamp_proximity_min_rssi(-200) == PROXIMITY_MIN_RSSI_MIN
        assert clamp_proximity_min_rssi(0) == PROXIMITY_MIN_RSSI_MAX
        assert clamp_proximity_min_rssi(-85) == -85

    def test_incumbent_coasts_on_stale_evidence(self):
        # The incumbent is exempt: even the freshest sighting in the pool
        # being the incumbent's stale copy must not evict it on its own.
        now = time.monotonic()
        sightings = _pool(
            "A", 8, now=now, age_each=PROXIMITY_CHALLENGE_MAX_AGE_S + 60, signal=-50
        )
        coord = _make_coordinator(sightings, last_seen_source="A")
        winner, _ = coord._async_credit_proxy(now)
        assert winner == "A"


class TestRecentSources:
    def test_dedupes_in_sighting_order(self):
        coord = _make_coordinator(
            [
                _Sighting(when=1.0, source="AA", signal=None),
                _Sighting(when=2.0, source="BB", signal=None),
                _Sighting(when=3.0, source="AA", signal=None),
            ]
        )
        assert coord.recent_sources() == ["AA", "BB"]


# ---------------------------------------------------------------------------
# B: the area-less-proxy repair.
# ---------------------------------------------------------------------------


class _FakeDevice:
    def __init__(self, area_id, name="Proxy"):
        self.area_id = area_id
        self.name = name
        self.name_by_user = None


def _fake_lookup(devices):
    return lambda hass, source: devices.get(source)


def _reset_recorder():
    recorder = getattr(_issue_mod, "_recorder", None)
    assert recorder is not None, "conftest did not install the issue recorder"
    recorder.reset()
    return recorder


def test_find_proxies_without_area_reports_only_area_less_registered(monkeypatch):
    devices = {
        "AA": _FakeDevice(None, "Hallway"),
        "BB": _FakeDevice("kitchen", "Kitchen"),
    }
    lookup = _fake_lookup(devices)
    monkeypatch.setattr(proximity_repairs, "find_proxy_device", lookup)
    # proxy_name() resolves the lookup inside proximity's own namespace.
    monkeypatch.setattr(proximity, "find_proxy_device", lookup)
    coord = _make_coordinator([], last_seen_source="AA")
    coord.recent_sources = lambda: ["AA", "BB", "CC"]  # CC unregistered
    assert proximity_repairs.find_proxies_without_area(None, coord) == ["Hallway"]


def test_repair_raised_and_cleared(monkeypatch):
    recorder = _reset_recorder()
    coord = _make_coordinator([], last_seen_source=None)
    coord.recent_sources = list
    monkeypatch.setattr(
        proximity_repairs, "find_proxies_without_area", lambda hass, c: ["Hallway"]
    )
    proximity_repairs.async_check_proxies_without_area(None, coord)
    assert recorder.created
    assert recorder.created[-1]["issue_id"] == PROXY_WITHOUT_AREA_ISSUE_ID
    assert recorder.created[-1]["domain"] == DOMAIN
    assert "Hallway" in recorder.created[-1]["translation_placeholders"]["proxies"]

    monkeypatch.setattr(
        proximity_repairs, "find_proxies_without_area", lambda hass, c: []
    )
    proximity_repairs.async_check_proxies_without_area(None, coord)
    assert (DOMAIN, PROXY_WITHOUT_AREA_ISSUE_ID) in recorder.deleted


# ---------------------------------------------------------------------------
# A/G: the proxy -> Area resolver.
# ---------------------------------------------------------------------------


class _FakeAreaReg:
    def __init__(self, areas):
        self._areas = areas

    def async_get_area(self, area_id):
        return self._areas.get(area_id)


class _FakeFloorReg:
    def __init__(self, floors):
        self._floors = floors

    def async_get_floor(self, floor_id):
        return self._floors.get(floor_id)


def test_resolve_proxy_area_full_walk(monkeypatch):
    monkeypatch.setattr(
        proximity, "find_proxy_device", lambda hass, src: _FakeDevice("kitchen")
    )
    monkeypatch.setattr(
        proximity.ar,
        "async_get",
        lambda hass: _FakeAreaReg(
            {
                "kitchen": SimpleNamespace(
                    area_id="kitchen", name="Kitchen", icon="mdi:fridge", floor_id="g"
                )
            }
        ),
    )
    monkeypatch.setattr(
        proximity.fr,
        "async_get",
        lambda hass: _FakeFloorReg({"g": SimpleNamespace(name="Ground", level=0)}),
    )
    resolved = proximity.resolve_proxy_area(None, "AA:BB")
    assert resolved is not None
    assert (resolved.name, resolved.area_id, resolved.icon) == (
        "Kitchen",
        "kitchen",
        "mdi:fridge",
    )
    assert (resolved.floor_name, resolved.floor_level) == ("Ground", 0)


def test_resolve_proxy_area_registered_but_arealess(monkeypatch):
    monkeypatch.setattr(
        proximity, "find_proxy_device", lambda hass, src: _FakeDevice(None)
    )
    resolved = proximity.resolve_proxy_area(None, "AA:BB")
    assert resolved is not None
    assert resolved.name is None
    assert resolved.area_id is None


def test_resolve_proxy_area_unknown_proxy(monkeypatch):
    monkeypatch.setattr(proximity, "find_proxy_device", lambda hass, src: None)
    assert proximity.resolve_proxy_area(None, "AA:BB") is None


# ---------------------------------------------------------------------------
# Assigning the ring's own device entry to the credited proxy's Area.
# ---------------------------------------------------------------------------


class _FakeRingDevice:
    def __init__(self, area_id=None):
        self.id = "ring-device"
        self.area_id = area_id


class _FakeDeviceRegistry:
    def __init__(self, device):
        self.device = device
        self.updates: list[dict] = []

    def async_get_device_by_identifier(self, identifier, identifier_id):
        assert identifier == (DOMAIN, "entry-1")
        assert identifier_id == "entry-1"
        return self.device

    def async_update_device(self, *, device_id, area_id):
        assert device_id == self.device.id
        self.updates.append({"device_id": device_id, "area_id": area_id})
        self.device.area_id = area_id


def test_assign_ring_area_moves_device_to_proxy_area(monkeypatch):
    registry = _FakeDeviceRegistry(_FakeRingDevice(area_id=None))
    monkeypatch.setattr(proximity.dr, "async_get", lambda hass: registry)
    assert proximity.async_assign_ring_area(None, "entry-1", "kitchen") is True
    assert registry.updates == [{"device_id": "ring-device", "area_id": "kitchen"}]
    assert registry.device.area_id == "kitchen"


def test_assign_ring_area_is_noop_when_already_there(monkeypatch):
    # The dedupe that stops our own EVENT_DEVICE_REGISTRY_UPDATED from
    # re-triggering an assignment forever.
    registry = _FakeDeviceRegistry(_FakeRingDevice(area_id="kitchen"))
    monkeypatch.setattr(proximity.dr, "async_get", lambda hass: registry)
    assert proximity.async_assign_ring_area(None, "entry-1", "kitchen") is False
    assert registry.updates == []


def test_assign_ring_area_never_clears(monkeypatch):
    registry = _FakeDeviceRegistry(_FakeRingDevice(area_id="kitchen"))
    monkeypatch.setattr(proximity.dr, "async_get", lambda hass: registry)
    assert proximity.async_assign_ring_area(None, "entry-1", None) is False
    assert proximity.async_assign_ring_area(None, "entry-1", "") is False
    assert registry.updates == []
    assert registry.device.area_id == "kitchen"


def test_assign_ring_area_unknown_device_or_registry(monkeypatch):
    monkeypatch.setattr(
        proximity.dr,
        "async_get",
        lambda hass: _FakeDeviceRegistry(None),
    )
    assert proximity.async_assign_ring_area(None, "entry-1", "kitchen") is False
    monkeypatch.setattr(proximity.dr, "async_get", lambda hass: None)
    assert proximity.async_assign_ring_area(None, "entry-1", "kitchen") is False


def test_assign_ring_area_swallows_registry_errors(monkeypatch):
    def boom(hass):
        raise AttributeError("registry gone")

    monkeypatch.setattr(proximity.dr, "async_get", boom)
    assert proximity.async_assign_ring_area(None, "entry-1", "kitchen") is False


def test_resolve_area_assigns_ring_device(monkeypatch):
    # _async_resolve_area now writes the ring's device area, not just the
    # sensor state: a Kitchen credit moves the device, an area-less one
    # leaves it where it was.
    assigned: list[tuple] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_assign_ring_area",
        lambda hass, entry_id, area_id: assigned.append((entry_id, area_id)),
    )
    monkeypatch.setattr(
        coordinator_module, "async_check_proxies_without_area", lambda hass, c: None
    )
    coord = _make_area_coord("AA")
    coord.config_entry = SimpleNamespace(entry_id="entry-1")
    monkeypatch.setattr(
        coordinator_module,
        "resolve_proxy_area",
        lambda hass, src: ProxyArea(
            source="AA", name="Kitchen", area_id="kitchen", icon=None
        ),
    )
    coord._async_resolve_area()
    assert assigned == [("entry-1", "kitchen")]

    assigned.clear()
    monkeypatch.setattr(
        coordinator_module,
        "resolve_proxy_area",
        lambda hass, src: ProxyArea(source="BB", name=None, area_id=None, icon=None),
    )
    coord._async_resolve_area()
    # Area-less: the coordinator short-circuits before any registry write,
    # so the device keeps its last area.
    assert assigned == []


def test_assign_ring_area_guard_blocks_reentry(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_assign_ring_area",
        lambda hass, entry_id, area_id: calls.append(1),
    )
    coord = _make_area_coord("AA")
    coord.config_entry = SimpleNamespace(entry_id="entry-1")
    coord._ring_area_assigning = True  # nested pass from our own write
    coord._async_assign_ring_area("kitchen")
    assert calls == []
    coord._ring_area_assigning = False
    coord._async_assign_ring_area("kitchen")
    assert calls == [1]


@pytest.mark.parametrize(
    ("options", "expected_calls"),
    [
        # Disabled: the device entry is left alone so a manual Area
        # assignment stands; the Area sensor still resolves (tested above).
        ({CONF_AUTO_ASSIGN_AREA: False}, []),
        # Explicitly on, and absent entirely (pre-option entries), both
        # keep the default-on behaviour.
        ({CONF_AUTO_ASSIGN_AREA: True}, [1]),
        ({}, [1]),
    ],
)
def test_assign_ring_area_respects_auto_assign_option(
    monkeypatch, options, expected_calls
):
    calls: list[int] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_assign_ring_area",
        lambda hass, entry_id, area_id: calls.append(1),
    )
    coord = _make_area_coord("AA")
    coord.config_entry = SimpleNamespace(entry_id="entry-1", options=options)
    coord._async_assign_ring_area("kitchen")
    assert calls == expected_calls


# ---------------------------------------------------------------------------
# A/G: coordinator area resolution (what the Area/Floor sensors read).
# ---------------------------------------------------------------------------


def _make_area_coord(source):
    coord = ColmiRingDataUpdateCoordinator.__new__(ColmiRingDataUpdateCoordinator)
    coord.last_seen_source = source
    coord.last_seen_area = None
    coord.area_last_seen = None
    coord.hass = None
    coord._sightings = deque()
    return coord


def test_resolve_area_sets_state_and_sticky_last_seen(monkeypatch):
    resolved = ProxyArea(
        source="AA",
        name="Kitchen",
        area_id="kitchen",
        icon="mdi:fridge",
        floor_id="g",
        floor_name="Ground",
        floor_level=0,
    )
    monkeypatch.setattr(
        coordinator_module, "resolve_proxy_area", lambda hass, src: resolved
    )
    monkeypatch.setattr(
        coordinator_module, "async_check_proxies_without_area", lambda hass, c: None
    )
    coord = _make_area_coord("AA")
    coord._async_resolve_area()
    assert coord.last_seen_area is resolved
    assert coord.area_last_seen == "Kitchen"


def test_resolve_area_keeps_sticky_last_seen_when_arealess(monkeypatch):
    # A handover to an area-less proxy must not clear the sticky last-seen name.
    monkeypatch.setattr(
        coordinator_module,
        "resolve_proxy_area",
        lambda hass, src: ProxyArea(source="BB", name=None, area_id=None, icon=None),
    )
    monkeypatch.setattr(
        coordinator_module, "async_check_proxies_without_area", lambda hass, c: None
    )
    coord = _make_area_coord("BB")
    coord.area_last_seen = "Kitchen"
    coord._async_resolve_area()
    assert coord.last_seen_area is not None
    assert coord.last_seen_area.name is None
    assert coord.area_last_seen == "Kitchen"


def test_resolve_area_no_source(monkeypatch):
    monkeypatch.setattr(
        coordinator_module, "async_check_proxies_without_area", lambda hass, c: None
    )
    coord = _make_area_coord(None)
    coord._async_resolve_area()
    assert coord.last_seen_area is None


# ---------------------------------------------------------------------------
# async_start_area_tracking must only use area-registry API that exists.
# Regression (2026-12): it called
# ``area_registry.async_listen_area_registry_updates()`` - a helper the area
# registry has never had - so every entry's setup died with AttributeError.
# conftest's auto-dummy finder fabricates any ``homeassistant.*`` attribute,
# which is exactly why the suite missed it; the stand-in below therefore
# *omits* the helper, so reintroducing that call fails here with the same
# AttributeError as in the field, while the supported bus-event path passes.
# ---------------------------------------------------------------------------


class _FakeBus:
    def __init__(self):
        self.listened: list[tuple[str, object]] = []

    def async_listen(self, event_type, handler, **kwargs):
        self.listened.append((event_type, handler))
        return lambda: None


class _FakeBusHass:
    def __init__(self):
        self.bus = _FakeBus()


def _make_tracking_coord():
    coord = _make_area_coord(None)
    coord.hass = _FakeBusHass()
    coord.last_seen = None
    coord._seen_listeners = []
    coord.config_entry = SimpleNamespace(async_on_unload=lambda unsub: None)
    return coord


def test_start_area_tracking_uses_bus_events_not_missing_helpers(monkeypatch):
    """Setup-safe: both registries are watched via bus events; no listen helpers.

    The registry fakes deliberately lack any ``async_listen`` attribute: the
    real modules have none, and the 2026-12 bug was calling one. A missing
    attribute here must raise AttributeError, as on the real modules.
    """
    monkeypatch.setattr(
        coordinator_module, "async_check_proxies_without_area", lambda hass, c: None
    )
    monkeypatch.setattr(
        coordinator_module,
        "area_registry_helper",
        SimpleNamespace(EVENT_AREA_REGISTRY_UPDATED="area_registry_updated"),
    )
    monkeypatch.setattr(
        coordinator_module,
        "device_registry_helper",
        SimpleNamespace(EVENT_DEVICE_REGISTRY_UPDATED="device_registry_updated"),
    )
    coord = _make_tracking_coord()

    # Must not raise: this call crashing is exactly the reported bug.
    coord.async_start_area_tracking()

    assert [(et, h) for et, h in coord.hass.bus.listened] == [
        ("area_registry_updated", coord._async_on_registry_change),
        ("device_registry_updated", coord._async_on_registry_change),
    ]


def test_registry_change_listener_re_resolves_and_pushes(monkeypatch):
    """The bus/device handler re-resolves the area and notifies seen-listeners."""
    calls: list[int] = []
    monkeypatch.setattr(
        coordinator_module,
        "async_check_proxies_without_area",
        lambda hass, c: calls.append(1),
    )
    monkeypatch.setattr(
        coordinator_module,
        "area_registry_helper",
        SimpleNamespace(EVENT_AREA_REGISTRY_UPDATED="area_registry_updated"),
    )
    monkeypatch.setattr(
        coordinator_module,
        "device_registry_helper",
        SimpleNamespace(EVENT_DEVICE_REGISTRY_UPDATED="device_registry_updated"),
    )
    coord = _make_tracking_coord()
    seen: list[object] = []
    coord._seen_listeners.append(seen.append)

    coord.async_start_area_tracking()
    assert [et for et, _ in coord.hass.bus.listened] == [
        "area_registry_updated",
        "device_registry_updated",
    ]
    event_type, handler = coord.hass.bus.listened[0]
    assert event_type == "area_registry_updated"
    calls.clear()  # setup's own resolve already ran; isolate the handler
    handler(None)

    assert calls == [1]  # _async_resolve_area ran (via the repair check)
    assert len(seen) == 1  # the Area/tracker entities were pushed


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
