#!/usr/bin/env python3
"""
Ad hoc motion-stream probe for the R10 ring (30:38:46:34:37:03).

Dev-only investigation tool; NOT part of the integration. Its job is to
decide, with Home Assistant out of the loop, why the R10 was excluded from
the 0x69 type-13 timed raw stream after the 2026-12-10 field test saw only
~1 packet in 15 s. The probe separates the candidate failure sources:

  * the ring never accepts the 0x69 type-13 start (nothing arrives),
  * it accepts but streams a different packet shape (type != 0x0D),
  * it streams type-13 fine and the HA harness was the problem,
  * it streams but ignores the verified stop frame (session latches).

Phases (all timestamps land in a JSONL capture for offline replay):

  0. baseline   -- connect, subscribe, listen for unsolicited traffic
  1. start      -- send ``69 0D <dur>`` timed raw start, watch the wire
  1b. stimulus  -- OPTIONAL (needs you): wave/tap the ring while streaming
  2. stop       -- send the verified ``69 06 04`` stop, watch the wire
  3. control    -- repeat with the classic 0xA1 RAW start (rate comparison)

Usage::

    python scripts/_r10_stream_probe.py                 # full, interactive
    python scripts/_r10_stream_probe.py --no-stimulus   # unattended
    python scripts/_r10_stream_probe.py --skip-control  # stop after stop phase

Important: pause or disable the HA config entry for this ring first -- the
ring serves a single central, and a concurrent HA link would corrupt the
session (and is one of the failure modes this probe exists to rule out).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from bleak import BleakClient

ADDRESS = "30:38:46:34:37:03"

UART_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"

CMD_HOST_INTRO = 0x04
CMD_REALTIME_STREAM = 0x69
REALTIME_STREAM_TYPE = 0x0D
REALTIME_STOP_PAYLOAD = bytearray([0x06, 0x04])
CMD_RAW_MODE = 0xA1
RAW_POSITION_SUBTYPE = 0x03

CMD_NAMES = {
    0x03: "battery",
    0x04: "host-intro-echo",
    0x0D: "raw-position?",
    0x69: "realtime",
    0x6A: "realtime-stop-reply",
    0xA1: "raw-mode",
}


def checksum(packet: bytearray) -> int:
    return sum(packet) & 0xFF


def make_packet(command: int, sub_data: bytes | None = None) -> bytearray:
    packet = bytearray(16)
    packet[0] = command
    if sub_data:
        packet[1 : 1 + len(sub_data)] = sub_data
    packet[-1] = checksum(packet)
    return packet


def realtime_start_packet(duration_s: int) -> bytearray:
    return make_packet(
        CMD_REALTIME_STREAM,
        bytearray([REALTIME_STREAM_TYPE, duration_s & 0xFF, duration_s >> 8]),
    )


def realtime_stop_packet() -> bytearray:
    return make_packet(CMD_REALTIME_STREAM, REALTIME_STOP_PAYLOAD)


def raw_start_packet() -> bytearray:
    return make_packet(CMD_RAW_MODE, bytearray([0x01]))


@dataclass
class PacketLog:
    """Timestamped record of every notification, plus phase markers."""

    events: list[dict] = field(default_factory=list)
    phase: str = "connect"
    t0: float = field(default_factory=time.monotonic)

    def note(self, phase: str, label: str) -> None:
        self.phase = phase
        self.events.append(
            {"t": time.monotonic() - self.t0, "phase": phase, "mark": label}
        )
        print(f"  [{phase}] {label}")

    def packet(self, char: str, data: bytes) -> None:
        self.events.append(
            {
                "t": time.monotonic() - self.t0,
                "phase": self.phase,
                "char": char,
                "hex": data.hex(),
                "cmd": data[0] if data else None,
                "type": data[1] if len(data) > 1 else None,
            }
        )

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            for event in self.events:
                handle.write(json.dumps(event) + "\n")
        print(f"\nCapture written: {path} ({len(self.events)} events)")


def describe(packet: bytes) -> str:
    if not packet:
        return "<empty>"
    cmd = packet[0]
    name = CMD_NAMES.get(cmd, "?")
    if cmd == CMD_REALTIME_STREAM and len(packet) > 1:
        return f"0x{cmd:02X} type=0x{packet[1]:02X} ({name})"
    return f"0x{cmd:02X} ({name})"


def stream_stats(log: PacketLog, phase: str) -> dict:
    """Per-phase summary of what the ring emitted."""
    events = [e for e in log.events if e.get("phase") == phase and "hex" in e]
    if not events:
        return {"phase": phase, "packets": 0}
    types: dict[int, int] = {}
    for event in events:
        key = (event["cmd"], event["type"])
        types[key] = types.get(key, 0) + 1
    span = events[-1]["t"] - events[0]["t"]
    return {
        "phase": phase,
        "packets": len(events),
        "span_s": round(span, 2),
        "hz": round(len(events) / span, 2) if span > 0.5 else None,
        "cmd_type_counts": {
            f"0x{c:02X}/0x{t:02X}" if t is not None else f"0x{c:02X}": n
            for (c, t), n in sorted(types.items())
        },
    }


async def connect_with_retry(client: BleakClient, attempts: int = 6) -> None:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await client.connect()
            print(f"  connected on attempt {attempt}")
            return
        except Exception as exc:  # noqa: BLE001 - ad hoc probe, catch all
            last_error = exc
            print(f"  connect attempt {attempt} failed: {exc}")
            await asyncio.sleep(3.0)
    raise RuntimeError(f"could not connect after {attempts} attempts") from last_error


async def send(
    client: BleakClient, rx_char, packet: bytearray, log: PacketLog, label: str
) -> None:
    props = set(rx_char.properties)
    needs_response = "write-without-response" not in props and "write" in props
    print(f"  >> {describe(bytes(packet))} {bytes(packet).hex(' ')}  ({label})")
    await client.write_gatt_char(rx_char, bytes(packet), response=needs_response)


async def listen(
    client: BleakClient, seconds: float, log: PacketLog, label: str
) -> None:
    print(f"  .. listening {seconds:.0f}s ({label})")
    await asyncio.sleep(seconds)


async def reconnect(
    client: BleakClient,
    rx_char_factory,
    on_notify,
    log: PacketLog,
    attempts: int = 5,
) -> bool:
    """
    Re-establish the link after a mid-session drop, resubscribing as before.

    Returns True when the ring is back and listening again. The R10 drops
    the GATT link when the timed stream goes quiet, so the stop frame has
    to be sent on a fresh connection (the ring keeps session state).
    """
    for attempt in range(1, attempts + 1):
        try:
            await client.connect()
            print(f"  reconnected on attempt {attempt}")
        except Exception as exc:  # noqa: BLE001 - ad hoc probe, catch all
            print(f"  reconnect attempt {attempt} failed: {exc}")
            await asyncio.sleep(3.0)
            continue
        rx_char = rx_char_factory()
        if rx_char is None:
            print("  !! no UART RX char after reconnect")
            return False
        for service in client.services:
            for char in service.characteristics:
                if "notify" in char.properties or "indicate" in char.properties:
                    try:
                        await client.start_notify(char, on_notify)
                    except Exception as exc:  # noqa: BLE001
                        print(f"  resubscribe failed for {char.uuid}: {exc}")
        return True
    return False


async def run_step(
    label: str,
    coroutine_factory,
    timeout: float,
) -> bool:
    """
    Run one probe step with a hard timeout; return False if the link died.

    Every write/listen step goes through here so a mid-session BLE drop
    (which the R10 is prone to) aborts the probe gracefully instead of
    crashing several phases later with 'Not connected'.
    """
    try:
        await asyncio.wait_for(coroutine_factory(), timeout)
        return True
    except TimeoutError:
        print(f"  !! step timed out: {label}")
        return False
    except Exception as exc:  # noqa: BLE001 - ad hoc probe, catch all
        print(f"  !! step failed during '{label}': {exc}")
        return False


async def run(args: argparse.Namespace) -> int:
    log = PacketLog()
    capture_path = Path(args.capture)

    print(f"Connecting to {args.address} ...")
    client = BleakClient(args.address, timeout=20.0)
    seen: list[tuple[str, bytearray]] = []

    def on_notify(char, data: bytearray) -> None:
        seen.append((char.uuid.lower(), bytearray(data)))
        log.packet(char.uuid.lower(), bytes(data))
        print(f"  << [{char.uuid}] {describe(bytes(data))} {bytes(data).hex(' ')}")

    try:
        await connect_with_retry(client)
    except RuntimeError as exc:
        print(f"\nFAIL: {exc}")
        return 1

    rx_char = next(
        (
            c
            for service in client.services
            for c in service.characteristics
            if c.uuid.lower() == UART_RX_CHAR_UUID
        ),
        None,
    )
    if rx_char is None:
        print("FAIL: no 6e400002 UART RX characteristic; wrong ring or wrong firmware")
        return 1

    subscribed = 0
    for service in client.services:
        for char in service.characteristics:
            if "notify" in char.properties or "indicate" in char.properties:
                try:
                    await client.start_notify(char, on_notify)
                    subscribed += 1
                except Exception as exc:  # noqa: BLE001
                    print(f"  subscribe failed for {char.uuid}: {exc}")
    print(f"Subscribed: {subscribed} characteristic(s)")
    if not subscribed:
        print("FAIL: no notify characteristics; cannot observe replies")
        return 1

    disconnected = asyncio.Event()

    def on_disconnect(_client) -> None:
        print("  !! LINK DROPPED mid-session")
        disconnected.set()

    client.disconnected_callback = on_disconnect

    try:
        # Phase 0: baseline. What does the ring emit on its own?
        log.note("baseline", "listening for unsolicited traffic")
        if not await run_step(
            "baseline",
            lambda: listen(client, args.baseline_s, log, "baseline"),
            args.baseline_s + 5,
        ):
            raise RuntimeError("link dropped during baseline")

        # Host introduction, like the integration sends on connect.
        if not await run_step(
            "intro",
            lambda: send(
                client,
                rx_char,
                make_packet(CMD_HOST_INTRO, bytes([0x01, 0x00]) + b"HA"),
                log,
                "host intro",
            ),
            10.0,
        ):
            raise RuntimeError("link dropped sending intro")
        if not await run_step(
            "intro-echo", lambda: listen(client, 2.0, log, "intro echo"), 7.0
        ):
            raise RuntimeError("link dropped after intro")

        # Phase 1: timed raw stream start.
        log.note("start", f"69 0D start, duration {args.duration}s")
        if not await run_step(
            "stream-start",
            lambda: send(
                client,
                rx_char,
                realtime_start_packet(args.duration),
                log,
                "timed start",
            ),
            10.0,
        ):
            raise RuntimeError("link dropped sending stream start")
        if not await run_step(
            "stream-watch",
            lambda: listen(client, args.stream_s, log, "type-13 watch"),
            args.stream_s + 5,
        ):
            raise RuntimeError("link dropped during stream watch")

        # Phase 1b: motion stimulus (the only interactive phase).
        if not args.no_stimulus:
            log.note("stimulus", "awaiting wave/tap")
            print("\n>>> WAVE OR TAP THE RING NOW")
            print(">>> (the script continues automatically after 15 s)")
            await listen(client, 15.0, log, "stimulus watch")

        # Phase 2: stop. The R10 tends to drop the GATT link once the timed
        # stream goes quiet, so reconnect (resubscribing) before the stop if
        # the link died -- the ring keeps its session state across reconnects.
        log.note("stop", "sending verified stop frame 69 06 04")
        if not client.is_connected:
            print("  link is down; reconnecting to deliver the stop frame")
            if not await reconnect(client, lambda: rx_char, on_notify, log):
                raise RuntimeError("could not reconnect to send the stop frame")
        print(
            "\n>>> WATCH THE RING'S LEDS: do they keep blinking after the stop frame?"
        )
        if not await run_step(
            "stop",
            lambda: send(client, rx_char, realtime_stop_packet(), log, "stop"),
            10.0,
        ):
            print("  !! stop frame failed even after reconnect")
        if not await run_step(
            "stop-watch",
            lambda: listen(client, args.stop_watch_s, log, "stop watch"),
            args.stop_watch_s + 5,
        ):
            print("  (link dropped during stop watch; stats below still valid)")

        # Phase 3: control -- classic RAW mode.
        if not args.skip_control:
            log.note("control", "classic 0xA1 RAW start")
            if not client.is_connected:
                print("  link is down; reconnecting for the RAW control")
                if not await reconnect(client, lambda: rx_char, on_notify, log):
                    print("  !! skipping RAW control: could not reconnect")
            if not await run_step(
                "raw-start",
                lambda: send(client, rx_char, raw_start_packet(), log, "raw start"),
                10.0,
            ):
                print("  !! RAW control skipped: link down")
            if not await run_step(
                "raw-watch",
                lambda: listen(client, args.control_s, log, "raw watch"),
                args.control_s + 5,
            ):
                raise RuntimeError("link dropped during raw watch")
            if not await run_step(
                "raw-stop",
                lambda: send(
                    client,
                    rx_char,
                    make_packet(CMD_RAW_MODE, bytearray([0x02])),
                    log,
                    "raw stop",
                ),
                10.0,
            ):
                raise RuntimeError("link dropped sending raw stop")
            if not await run_step(
                "raw-stop-watch",
                lambda: listen(client, 3.0, log, "raw stop watch"),
                8.0,
            ):
                raise RuntimeError("link dropped during raw stop watch")

        # Summaries.
        print("\n=== Phase summaries ===")
        for phase in ("baseline", "start", "stimulus", "stop", "control"):
            stats = stream_stats(log, phase)
            print(f"  {stats}")

        verdict = "inconclusive"
        start_events = [
            e for e in log.events if e.get("phase") == "start" and "hex" in e
        ]
        type13 = [e for e in start_events if e["cmd"] == 0x69 and e["type"] == 0x0D]
        if not start_events:
            verdict = "ring emitted NOTHING after the 69 0D start (firmware does not stream type-13)"
        elif not type13:
            verdict = "ring streamed packets but NOT type 0x0D -- new shape to decode"
        else:
            verdict = (
                f"ring streamed {len(type13)} type-13 packets -- "
                "check stop-watch stats and HA-harness hypothesis next"
            )
        print(f"\nVerdict: {verdict}")
        return 0
    finally:
        log.write(capture_path)
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", default=ADDRESS)
    parser.add_argument(
        "--duration", type=int, default=60, help="stream duration in the start frame"
    )
    parser.add_argument(
        "--stream-s", type=float, default=30.0, help="seconds to watch after start"
    )
    parser.add_argument(
        "--stop-watch-s", type=float, default=15.0, help="seconds to watch after stop"
    )
    parser.add_argument(
        "--control-s",
        type=float,
        default=20.0,
        help="seconds to watch the 0xA1 control",
    )
    parser.add_argument(
        "--baseline-s", type=float, default=10.0, help="seconds of baseline listening"
    )
    parser.add_argument(
        "--no-stimulus",
        action="store_true",
        help="skip the wave/tap phase (unattended)",
    )
    parser.add_argument(
        "--skip-control", action="store_true", help="skip the 0xA1 control phase"
    )
    parser.add_argument(
        "--capture",
        default="testdata/r10-stream-probe.jsonl",
        help="JSONL capture path",
    )
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
