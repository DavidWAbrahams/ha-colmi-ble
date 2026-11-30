"""
Import + smoke checks for ``ycbt_api`` under the HA storage stub.

Only the single HA symbol the module imports at load time
(``homeassistant.helpers.storage.Store``) needs to be a real object; the rest of
the conftest stubs satisfy the import chain, and these checks exercise the pure
helpers and the constructor.
"""

from __future__ import annotations

from custom_components.colmi_ring.ycbt_api import (
    YcbtRingApiClient,
    _YcbtConnection,
    hrs_bpm,
)


def test_hrs_bpm_decoding() -> None:
    assert hrs_bpm(bytes([0x00, 72])) == 72, "8-bit HR"
    assert hrs_bpm(bytes([0x01, 0xA0, 0x00])) == 160, "16-bit LE HR"
    assert hrs_bpm(bytes([0x04, 60])) is None, "not-worn must be ignored"
    assert hrs_bpm(bytes([0x14, 60])) is None, "not-worn with 16-bit flag too"
    assert hrs_bpm(b"") is None
    assert hrs_bpm(bytes([0x00])) is None, "truncated"


def test_client_constructor_smoke() -> None:
    client = YcbtRingApiClient(hass=object(), ring_address="07:35:00:04:6B:81")
    assert client._store.key.endswith("07:35:00:04:6b:81")
    assert callable(client.async_get_data)
    assert callable(client.async_take_heart_rate)
    assert callable(client.async_take_spo2)
    assert callable(client.async_get_battery)
    assert callable(client.async_set_time)
    assert callable(client.async_probe_family)
    assert hasattr(_YcbtConnection, "async_init")
