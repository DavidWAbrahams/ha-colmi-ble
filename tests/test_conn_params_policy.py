"""
Tests for the address-gated connection-parameter policy (issue #70).

The policy module keeps its gating logic (``make_gated``) separate from
the habluetooth patching (``install``) precisely so the gate can be
exercised here without habluetooth installed: a fake ``orig`` stands in
for the original ``_load_conn_params``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.colmi_ring import conn_params_policy as policy


@pytest.fixture(autouse=True)
def _clean_registry():
    """Give each test a fresh registry / warning memo."""
    policy._LENIENT.clear()  # noqa: SLF001
    policy._warned.clear()  # noqa: SLF001
    yield
    policy._LENIENT.clear()  # noqa: SLF001
    policy._warned.clear()  # noqa: SLF001


def _make_orig(calls: list) -> callable:
    def orig(self, scanner, device, params, debug_logging, description):
        calls.append((device.address, params))

    return orig


def test_registered_address_skips_preset() -> None:
    calls: list = []
    gated = policy.make_gated(_make_orig(calls))
    unregister = policy.register_lenient("31:35:45:31:63:06")

    device = SimpleNamespace(address="31:35:45:31:63:06")
    gated(None, None, device, "FAST", False, "desc")
    gated(None, None, device, "MEDIUM", False, "desc")
    assert calls == []  # both presets dropped for the registered ring

    unregister()


def test_unregistered_address_forwards_untouched() -> None:
    calls: list = []
    gated = policy.make_gated(_make_orig(calls))
    policy.register_lenient("AA:BB:CC:DD:EE:FF")

    other = SimpleNamespace(address="30:35:42:37:41:03")
    gated(None, None, other, "FAST", False, "desc")
    assert calls == [("30:35:42:37:41:03", "FAST")]


def test_multiple_rings_do_not_interfere() -> None:
    calls: list = []
    gated = policy.make_gated(_make_orig(calls))
    ring_a = SimpleNamespace(address="AA:00:00:00:00:0A")
    ring_b = SimpleNamespace(address="BB:00:00:00:00:0B")

    un_a = policy.register_lenient(ring_a.address)
    # Ring B is untouched while only A is registered:
    gated(None, None, ring_b, "FAST", False, "d")
    assert calls == [(ring_b.address, "FAST")]

    un_b = policy.register_lenient(ring_b.address)
    calls.clear()
    gated(None, None, ring_a, "FAST", False, "d")
    gated(None, None, ring_b, "FAST", False, "d")
    assert calls == []

    # Unregistering one ring leaves the other lenient, and forgets only
    # the removed address's state:
    un_b()
    assert not policy.is_lenient(ring_b.address)
    assert policy.is_lenient(ring_a.address)
    un_a()
    assert not policy.is_lenient(ring_a.address)


def test_case_normalisation() -> None:
    unregister = policy.register_lenient("aa:bb:cc:dd:ee:ff")
    assert policy.is_lenient("AA:BB:CC:DD:EE:FF")
    unregister()
    assert not policy.is_lenient("aa:bb:cc:dd:ee:ff")


def test_install_is_fail_open_without_habluetooth() -> None:
    # The offline test environment has no habluetooth, so install() must
    # degrade to "does nothing and says so" rather than raising: a
    # lenient-mode user keeps the stock (failing) behavior, never a crash.
    assert policy.install() is False
    assert policy.install() is False  # idempotent


def test_register_without_patch_logs_and_still_registers() -> None:
    # register_lenient must not blow up when the patch cannot activate;
    # the address still enters the registry so is_lenient stays honest.
    unregister = policy.register_lenient("11:22:33:44:55:66")
    assert policy.is_lenient("11:22:33:44:55:66")
    unregister()
    assert not policy.is_lenient("11:22:33:44:55:66")
