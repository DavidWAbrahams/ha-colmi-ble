"""DEBUG logging for ``_RingConnection.pipeline_commands``.

The burst must log, at debug level, enough to distinguish a ring that
batches replies from one that answers serially: per-command send stamps,
true arrival latencies (from the ``_queue_arrived_at`` stamp, not collection
time), misses with the cap that bound them, and a summary spread.
"""

from __future__ import annotations

import asyncio
import logging
import time

from custom_components.colmi_ring import api as api_mod
from custom_components.colmi_ring.api import REPLY_TIMEOUT, _RingConnection


def _fake_conn() -> _RingConnection:
    conn = _RingConnection.__new__(_RingConnection)
    conn._address = "AA:BB:CC:DD:EE:FF"
    conn.purpose = "poll"
    conn._queues = {0x03: asyncio.Queue(), 0x01: asyncio.Queue()}
    conn._queue_arrived_at = {}
    conn._rx_count = 0
    conn.dead = asyncio.Event()
    conn._sent: list[bytes] = []

    async def _send(packet: bytearray) -> None:
        conn._sent.append(bytes(packet))

    conn._send = _send  # type: ignore[method-assign]
    return conn


async def _run_command(conn: _RingConnection, monkeypatch) -> tuple[object, float]:
    monkeypatch.setattr(api_mod, "REPLY_TIMEOUT", 5.0)
    # Reply already queued before _command waits: it must return promptly,
    # not after the timeout. (Regression test for asyncio.wait's
    # ALL_COMPLETED default against the never-firing ``dead`` waiter.)
    conn._queues[0x03].put_nowait("battery")
    start = time.monotonic()
    result = await conn._command(bytearray(16), 0x03)
    return result, time.monotonic() - start


def test_command_returns_promptly_when_reply_already_queued(monkeypatch):
    conn = _fake_conn()
    conn._rx_count = 0
    conn._last_rx_at = None
    conn._last_rx_hex = ""
    conn.linked_at = time.monotonic()
    result, elapsed = asyncio.run(_run_command(conn, monkeypatch))
    assert result == "battery"
    assert elapsed < 2.0


async def _run_pipeline(caplog) -> tuple[dict[int, str], _RingConnection, float]:
    conn = _fake_conn()
    # 0x03's reply is already queued before collection starts, stamped as
    # arriving 0.4s before the call would collect it; 0x01 lands 0.05s in.
    conn._queue_arrived_at[0x03] = time.monotonic() - 0.4
    conn._queues[0x03].put_nowait("battery")

    async def _deliver_late() -> None:
        await asyncio.sleep(0.05)
        conn._queue_arrived_at[0x01] = time.monotonic()
        conn._queues[0x01].put_nowait("caps")

    task = asyncio.create_task(_deliver_late())
    # LOGGER is getLogger(__package__) in const.py: the package logger.
    start = time.monotonic()
    with caplog.at_level(logging.DEBUG, logger="custom_components.colmi_ring"):
        results = await conn.pipeline_commands(
            [(bytearray(16), 0x03), (bytearray(16), 0x01)],
            short_reply={0x01: REPLY_TIMEOUT},
        )
    elapsed = time.monotonic() - start
    await task
    return results, conn, elapsed


def test_pipeline_logs_burst_arrivals_and_summary(caplog):
    results, conn, elapsed = asyncio.run(_run_pipeline(caplog))

    # Both replies land within 0.05s; the burst must finish promptly, not
    # after the 15s shared deadline (regression test for the asyncio.wait
    # ALL_COMPLETED default).
    assert elapsed < 2.0
    assert results == {0x03: "battery", 0x01: "caps"}
    assert len(conn._sent) == 2
    text = "\n".join(record.message for record in caplog.records)
    assert "pipeline burst" in text
    assert "pipeline 0x03 answered" in text
    assert "(already queued on collection)" in text
    assert "pipeline 0x01 answered" in text
    assert "pipeline summary" in text
    assert "2/2 answered" in text
    assert "spread" in text
