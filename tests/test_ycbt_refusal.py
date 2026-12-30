"""
Regression for issue #59: a YCBT 0xFC is a per-command refusal, not a bind verdict.

Drives the real ``_YcbtConnection`` notification path (``_handle_notify`` ->
opcode queues / refusals -> ``async_init`` / ``async_set_monitor_interval`` /
``async_probe_family``) with synthetic reply frames from the real codec, over a
fake transport. Before the per-command fix, a lone 0xFC bumped a shared counter
and the whole burst was treated as refused; scenario 1 catches that.

The driver swaps ``ycbt_api.asyncio`` for a shim whose ``sleep`` is a no-op and
whose ``wait_for`` clamps reply timeouts, so bursts finish instantly instead of
paying the real ~3 s bursts and 10 s timeouts. A fixture installs and removes
the shim around each test so it never leaks into others.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from typing import Any

import pytest

from custom_components.colmi_ring import ycbt_api
from custom_components.colmi_ring.api import (
    ColmiRingApiClientAuthenticationError,
    ColmiRingApiClientCommunicationError,
)
from custom_components.colmi_ring.colmi_codec.ycbt import constants as yc
from custom_components.colmi_ring.colmi_codec.ycbt import packet as yc_pkt

ADDRESS = "AA:BB:CC:DD:EE:FF"

# Every opcode async_init puts on the wire, in burst order (attempt 1).
INIT_BURST_OPS = [
    yc.SETTING_TIME,
    yc.SET_MONITOR_INTERVAL,
    yc.SET_BLOOD_PRESSURE_MONITOR,
    yc.SET_TEMPERATURE_MONITOR,
    yc.ENABLE_BG_SPO2_MONITOR,
    yc.ENABLE_HEALTH_SENSORS,
    yc.GET_DEVICE_NAME,
    yc.GET_DEVICE_INFO,
    yc.GET_POWER_STATISTICS,
    yc.GET_NOW_STEP,
]

# Opcodes this firmware family answers with a generic 1-byte status echo.
SETTING_ECHO_OPS = frozenset(INIT_BURST_OPS) | {yc.SETTING_USER_BIND_ECHO}


class _Char:
    """Stands in for the BleakGATTCharacteristic arg of _handle_notify."""

    uuid = "simulated"


class FakeRing:
    """
    A YCBT firmware simulator: consumes written frames, returns replies.

    ``refuse``: opcodes answered with the 1-byte 0xFC refusal.
    ``silent``: answer nothing at all (a Colmi-family ring ignores these).
    """

    def __init__(self, refuse: Any = frozenset(), silent: bool = False):
        self.refuse = set(refuse)
        self.silent = silent
        self.writes: list[yc_pkt.YcbtPacket] = []

    def on_write(self, packet: yc_pkt.YcbtPacket) -> list[yc_pkt.YcbtPacket]:
        self.writes.append(packet)
        if self.silent:
            return []
        op = packet.data_type
        if op in self.refuse:
            return [yc_pkt.YcbtPacket(op, bytes([yc.REJECTION_BYTE]))]
        if op == yc.GET_DEVICE_NAME:
            # The issue #59 ring reports "R11M" (5231314d00).
            return [yc_pkt.YcbtPacket(op, b"R11M\x00")]
        if op in SETTING_ECHO_OPS:
            return [yc_pkt.YcbtPacket(op, b"\x00")]
        return []


# The burst when no interval has been set: no monitor writes at all, so the
# ring's own monitor switches/interval are left alone.
INIT_BURST_OPS_NO_MONITORS = [
    op
    for op in INIT_BURST_OPS
    if op
    not in {
        yc.SET_MONITOR_INTERVAL,
        yc.SET_BLOOD_PRESSURE_MONITOR,
        yc.SET_TEMPERATURE_MONITOR,
        yc.ENABLE_BG_SPO2_MONITOR,
    }
]


def _make_connection(ring: FakeRing, monitor_interval: int | None = 30):
    """A real _YcbtConnection whose transport is the FakeRing."""
    conn = ycbt_api._YcbtConnection(
        hass=None,
        address=ADDRESS,
        lock=None,
        purpose="selftest",
        monitor_interval_minutes=monitor_interval,
    )

    async def patched_send(packet: yc_pkt.YcbtPacket) -> None:
        for reply in ring.on_write(packet):
            conn._handle_notify(_Char(), bytearray(reply.encode()))

    async def patched_connect():
        return conn

    async def patched_disconnect():
        return None

    conn.send = patched_send
    conn._async_connect = patched_connect
    conn._safe_disconnect = patched_disconnect
    return conn


def _make_client(conn) -> ycbt_api.YcbtRingApiClient:
    """A real YcbtRingApiClient whose _connection() hands back `conn`."""
    client = ycbt_api.YcbtRingApiClient(hass=None, ring_address=ADDRESS)
    client._connection = lambda purpose, lock_wait_s: conn
    return client


async def _scenario_r11m() -> None:
    """Issue #59: one 0xFC on 0x011C must not poison the whole burst."""
    ring = FakeRing(refuse={yc.SET_BLOOD_PRESSURE_MONITOR})
    conn = _make_connection(ring)
    answered, refused = await conn.async_init()

    assert refused == {yc.SET_BLOOD_PRESSURE_MONITOR}, refused
    for op in (
        yc.SETTING_TIME,
        yc.SET_MONITOR_INTERVAL,
        yc.GET_DEVICE_NAME,
        yc.GET_DEVICE_INFO,
        yc.GET_POWER_STATISTICS,
        yc.GET_NOW_STEP,
    ):
        assert op in answered, (op, answered)
    # Accepted on attempt 1: exactly one burst, and the bind retry (0x0109)
    # must not be spent on a ring that answers everything else.
    assert len(ring.writes) == len(INIT_BURST_OPS), [w.data_type for w in ring.writes]
    assert all(w.data_type != yc.SETTING_USER_BIND_ECHO for w in ring.writes), (
        "bind retry fired for a per-command refusal"
    )
    # The refusal frame is bookkeeping, never a queued reply.
    queue = conn._queues.get(yc.SET_BLOOD_PRESSURE_MONITOR)
    assert queue is None or queue.empty()

    # The number-entity write confirms via the 0x010C echo; the 0x011C
    # refusal must not fail it (issue #59's async_set_monitor_interval).
    client = _make_client(conn)
    accepted = await client.async_set_monitor_interval(45)
    assert accepted == 45
    assert client._monitor_interval == 45

    # And the config-flow probe passes for this ring.
    await client.async_probe_family()


async def _scenario_r88() -> None:
    """The owner-tested R88 shape: all-0x00 echoes, behavior unchanged."""
    ring = FakeRing()
    conn = _make_connection(ring)
    answered, refused = await conn.async_init()

    assert refused == set(), refused
    assert answered == set(INIT_BURST_OPS), answered
    assert len(ring.writes) == len(INIT_BURST_OPS)

    client = _make_client(conn)
    accepted = await client.async_set_monitor_interval(30)
    assert accepted == 30
    await client.async_probe_family()


async def _scenario_not_bound() -> None:
    """Everything refused is still a bind verdict: retry, then auth error."""
    ring = FakeRing(refuse=set(SETTING_ECHO_OPS))
    conn = _make_connection(ring)
    answered, refused = await conn.async_init()

    assert answered == set(), answered
    # The last burst's refusals: every command, plus the bind write itself.
    assert refused == set(INIT_BURST_OPS) | {yc.SETTING_USER_BIND_ECHO}, refused
    # Two bursts were spent...
    assert len(ring.writes) == 2 * len(INIT_BURST_OPS) + 1
    # ...and the second was led by the user-bind write (see 9f0d359).
    assert ring.writes[len(INIT_BURST_OPS)].data_type == yc.SETTING_USER_BIND_ECHO, (
        "bind retry not leading the recovery burst"
    )

    client = _make_client(conn)
    with pytest.raises(ColmiRingApiClientAuthenticationError) as exc:
        await client.async_probe_family()
    assert "0xFC" in str(exc.value)

    # An interval write with nothing echoing must fail, not silently pass.
    with pytest.raises(ColmiRingApiClientCommunicationError):
        await client.async_set_monitor_interval(60)


async def _scenario_no_interval_set() -> None:
    """No user-set interval: the init burst writes no monitor settings."""
    ring = FakeRing()
    conn = _make_connection(ring, monitor_interval=None)
    answered, refused = await conn.async_init()

    assert refused == set(), refused
    assert answered == set(INIT_BURST_OPS_NO_MONITORS), answered
    assert [w.data_type for w in ring.writes] == INIT_BURST_OPS_NO_MONITORS

    # The config-flow probe (a client with no interval set) agrees.
    client = _make_client(conn)
    await client.async_probe_family()


async def _scenario_silent() -> None:
    """A ring that ignores YCBT frames is the wrong-family/comm case."""
    ring = FakeRing(silent=True)
    conn = _make_connection(ring)
    answered, refused = await conn.async_init()
    assert answered == set() and refused == set()

    client = _make_client(conn)
    with pytest.raises(ColmiRingApiClientCommunicationError):
        await client.async_probe_family()


class _FastAsyncio:
    """asyncio shim: no-op sleep, clamped wait_for, everything else real."""

    async def sleep(self, _delay, **kwargs):
        await asyncio.sleep(0)

    async def wait_for(self, future, timeout=None):
        if timeout is not None:
            timeout = min(timeout, 0.25)
        return await asyncio.wait_for(future, timeout)

    def __getattr__(self, name):
        return getattr(asyncio, name)


@pytest.fixture
def fast_asyncio() -> Iterator[None]:
    """Swap ycbt_api.asyncio for the no-sleep shim; always restore it."""
    original = ycbt_api.asyncio
    ycbt_api.asyncio = _FastAsyncio()
    try:
        yield
    finally:
        ycbt_api.asyncio = original


def _run(coro_fn: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(coro_fn())


def test_no_interval_set_writes_no_monitors(fast_asyncio: None) -> None:
    _run(_scenario_no_interval_set)


def test_r11m_per_command_refusal(fast_asyncio: None) -> None:
    _run(_scenario_r11m)


def test_r88_all_echoes(fast_asyncio: None) -> None:
    _run(_scenario_r88)


def test_not_binds_then_auth_error(fast_asyncio: None) -> None:
    _run(_scenario_not_bound)


def test_silent_is_comm_error(fast_asyncio: None) -> None:
    _run(_scenario_silent)
