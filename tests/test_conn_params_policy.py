"""
Tests for the address-gated connection-parameter policy (issue #70).

The policy module keeps its gating logic (``make_gated``) separate from
the habluetooth patching (``install``), and the kernel staging call
(``_stage_relaxed``) separate from the gate, precisely so both can be
exercised here without habluetooth installed: a fake ``orig`` stands in
for the original ``_load_conn_params`` and a fake stage for the bluez
management write.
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


def test_registered_address_stages_relaxed_parameters(monkeypatch) -> None:
    # The fix for "lenient mode only works after a reboot": skipping the
    # preset leaves the FAST entry the previous attempt staged in the
    # kernel, so a registered address must *write* relaxed values.
    staged: list = []

    def fake_stage(scanner, device):
        staged.append((scanner, device.address))
        return True

    monkeypatch.setattr(policy, "_stage_relaxed", fake_stage)
    calls: list = []
    gated = policy.make_gated(_make_orig(calls))
    policy.register_lenient("31:35:45:31:63:06")

    scanner = SimpleNamespace(adapter_idx=0)
    device = SimpleNamespace(address="31:35:45:31:63:06")
    gated(None, scanner, device, "FAST", False, "desc")
    gated(None, scanner, device, "MEDIUM", False, "desc")

    assert staged == [(scanner, device.address)] * 2
    assert calls == []  # the preset itself never reaches habluetooth


def test_relaxed_values_are_the_documented_relaxations() -> None:
    # 30-50 ms interval, latency 4, 5 s supervision timeout, in the units
    # the bluez mgmt API wants; if these ever drift the BLE spec check in
    # the module comment needs revisiting, so pin them here.
    assert (
        policy._RELAXED_MIN_INTERVAL,  # noqa: SLF001
        policy._RELAXED_MAX_INTERVAL,  # noqa: SLF001
        policy._RELAXED_LATENCY,  # noqa: SLF001
        policy._RELAXED_TIMEOUT,  # noqa: SLF001
    ) == (0x0018, 0x0028, 4, 500)


def test_stage_failure_still_skips_preset(monkeypatch) -> None:
    # Fail open: a staging blow-up must not escape into habluetooth's
    # connect path, and must not forward the preset either.
    def boom(scanner, device):
        msg = "nope"
        raise RuntimeError(msg)

    monkeypatch.setattr(policy, "_stage_relaxed", boom)
    calls: list = []
    gated = policy.make_gated(_make_orig(calls))
    policy.register_lenient("31:35:45:31:63:06")

    gated(
        None,
        SimpleNamespace(adapter_idx=0),
        SimpleNamespace(address="31:35:45:31:63:06"),
        "FAST",
        False,
        "desc",
    )
    assert calls == []


def test_stage_returns_false_without_adapter() -> None:
    # A remote (ESPHome proxy) scanner has no adapter_idx: nothing was ever
    # preset-staged for it, so the real _stage_relaxed declines before it
    # would import habluetooth - which the offline test env lacks anyway.
    assert (
        policy._stage_relaxed(  # noqa: SLF001
            SimpleNamespace(adapter_idx=None),
            SimpleNamespace(address="AA:BB:CC:DD:EE:FF"),
        )
        is False
    )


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
