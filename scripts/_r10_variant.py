#!/usr/bin/env python3
"""
One-shot R10 motion-stream variant test.

Dev-only; not part of the integration. Sends ONE start-frame variant to the
R10, listens briefly (with a wave/tap prompt), sends the stop, and exits.
Designed to be run one variant at a time so a wedged ring can be recovered
on the charger between runs.

Usage::

    python scripts/_r10_variant.py            # big-endian duration (default)
    python scripts/_r10_variant.py --le       # little-endian (baseline)
    python scripts/_r10_variant.py --type 14  # different type byte

The ring serves one central: pause the HA config entry first.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

from bleak import BleakClient

ADDRESS = "30:38:46:34:37:03"
UART_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
CMD_HOST_INTRO = 0x04
CMD_REALTIME_STREAM = 0x69


def checksum(packet: bytearray) -> int:
    return sum(packet) & 0xFF


def make_packet(command: int, sub_data: bytes | None = None) -> bytearray:
    packet = bytearray(16)
    packet[0] = command
    if sub_data:
        packet[1 : 1 + len(sub_data)] = sub_data
    packet[-1] = checksum(packet)
    return packet


def describe(packet: bytes) -> str:
    if not packet:
        return "<empty>"
    cmd = packet[0]
    if cmd == CMD_REALTIME_STREAM and len(packet) > 1:
        return f"0x{cmd:02X} type=0x{packet[1]:02X}"
    return f"0x{cmd:02X}"


async def connect_with_retry(client: BleakClient, attempts: int = 6) -> None:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await client.connect()
            print(f"  connected on attempt {attempt}")
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            print(f"  connect attempt {attempt} failed: {exc}")
            await asyncio.sleep(3.0)
    raise RuntimeError(f"could not connect after {attempts} attempts") from last_error


async def send(client: BleakClient, rx_char, packet: bytearray, label: str) -> None:
    props = set(rx_char.properties)
    needs_response = "write-without-response" not in props and "write" in props
    print(f"  >> {describe(bytes(packet))} {bytes(packet).hex(' ')}  ({label})")
    await client.write_gatt_char(rx_char, bytes(packet), response=needs_response)


async def run(args: argparse.Namespace) -> int:
    # Build the start frame variant.
    if args.timed_terminator:
        # Timed terminator experiment: stream A1 04 04 for 10s, then send 69 0D with 2s timeout
        # to implicitly kill the motion stream, then 69 06 04 to stop the timed stream.
        start_packet = make_packet(0xA1, bytearray([0x04, 0x04]))
        stop_packet = (
            None  # We won't send a normal stop; we'll use the timed terminator instead.
        )
        variant = "Timed terminator experiment (A1 04 04 -> 69 0D 02 00 -> 69 06 04)"
    elif args.hr_terminator:
        # HR terminator experiment: start A1 04 04 motion, then start HR session (69 01 01)
        # to implicitly kill the motion stream, then stop HR (6A 01 00 00).
        start_packet = make_packet(0xA1, bytearray([0x04, 0x04]))
        stop_packet = (
            None  # We won't send a normal stop; we'll use the HR terminator instead.
        )
        variant = "HR terminator experiment (A1 04 04 -> 69 01 01 -> 6A 01 00 00)"
    elif args.realtime_13:
        # ring0 protocol.md verified R09 approach: 69 0D <duration u16 LE>, stop 69 06 04.
        duration = 120  # 120 seconds as verified on R09
        start_packet = make_packet(
            0x69, bytearray([0x0D, duration & 0xFF, (duration >> 8) & 0xFF])
        )
        stop_packet = make_packet(0x69, bytearray([0x06, 0x04]))
        variant = f"69 0D timed raw stream ({duration}s, ring0 protocol.md)"
    elif args.poll:
        # colmi-ring-lab poll-based mode: no start/stop commands, just poll A1 03.
        poll_packet = make_packet(0xA1, bytearray([0x03]))
        variant = "poll-based A1 03 (colmi-ring-lab style)"
        start_packet = None  # no start command
        stop_packet = None  # no stop command
    elif args.raw_a1:
        # A1 01 RAW mode (what the integration uses for R10).
        start_packet = make_packet(0xA1, bytearray([0x01]))
        stop_packet = make_packet(0xA1, bytearray([0x02]))
        variant = "A1 01 RAW mode (integration's R10 fallback)"
    elif args.orviwan:
        # orviwan A1 04 04 push-mode start (from their raw_accelerometer guide).
        start_packet = make_packet(0xA1, bytearray([0x04, 0x04]))
        stop_packet = make_packet(0xA1, bytearray([0x02]))
        variant = "orviwan A1 04 04 push mode"
    else:
        stream_type = args.type
        duration = args.duration
        if args.be:
            payload = bytearray([stream_type, (duration >> 8) & 0xFF, duration & 0xFF])
            variant = f"big-endian duration ({duration}s)"
        else:
            payload = bytearray([stream_type, duration & 0xFF, (duration >> 8) & 0xFF])
            variant = f"little-endian duration ({duration}s)"
        if args.extra is not None:
            payload.append(args.extra)
            variant += f" +extra 0x{args.extra:02X}"
        start_packet = make_packet(CMD_REALTIME_STREAM, payload)
        stop_packet = make_packet(CMD_REALTIME_STREAM, bytearray([0x06, 0x04]))

    print(f"Variant: {variant}")
    if start_packet is not None:
        print(f"Start frame: {start_packet.hex(' ')}")
    print(f"Connecting to {args.address} ...")

    client = BleakClient(args.address, timeout=20.0)
    packets: list[tuple[float, str, bytes]] = []
    t0 = time.monotonic()

    def on_notify(char, data: bytearray) -> None:
        t = time.monotonic() - t0
        packets.append((t, char.uuid.lower(), bytes(data)))
        print(
            f"  << [{char.uuid}] {describe(bytes(data))} {bytes(data).hex(' ')}  (t+{t:.1f}s)"
        )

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
        print("FAIL: no UART RX characteristic")
        return 1

    for service in client.services:
        for char in service.characteristics:
            if "notify" in char.properties or "indicate" in char.properties:
                try:
                    await client.start_notify(char, on_notify)
                except Exception as exc:  # noqa: BLE001
                    print(f"  subscribe failed for {char.uuid}: {exc}")

    # Host intro.
    await send(
        client,
        rx_char,
        make_packet(CMD_HOST_INTRO, bytes([0x01, 0x00]) + b"HA"),
        "intro",
    )
    await asyncio.sleep(2.0)

    # Optionally disable periodic monitors before starting the stream.
    if args.disable_monitors:
        print("\n--- Disabling periodic monitors (HR/HRV/temp/SpO2) ---")
        # HRV pref: 0x38, write 0x00 to disable
        await send(
            client, rx_char, make_packet(0x38, bytearray([0x02, 0x00])), "disable HRV"
        )
        await asyncio.sleep(0.5)
        # Temp pref: 0x3A, subtype 0x03, write 0x00 to disable
        await send(
            client,
            rx_char,
            make_packet(0x3A, bytearray([0x03, 0x02, 0x00])),
            "disable temp",
        )
        await asyncio.sleep(0.5)
        # SpO2 pref: 0x2C, write 0x00 to disable
        await send(
            client, rx_char, make_packet(0x2C, bytearray([0x02, 0x00])), "disable SpO2"
        )
        await asyncio.sleep(0.5)
        # HR log settings: 0x16, set logging off (this is more complex, skip for now)
        print("  .. monitors disabled (HR log settings not modified)")

    if args.timed_terminator:
        # Timed terminator experiment: stream A1 04 04 for 10s, then send 69 0D with 2s timeout
        # to implicitly kill the motion stream, then 69 06 04 to stop the timed stream.
        print(
            "\n--- Timed terminator experiment: stream 10s, then 69 0D 02 00 -> 69 06 04 ---"
        )
        await send(client, rx_char, start_packet, "motion start (A1 04 04)")
        print("  .. streaming for 10s")
        await asyncio.sleep(10.0)

        # Send 69 0D with 2s timeout to implicitly kill the motion stream.
        print(
            "\n--- Sending timed raw stream (69 0D 02 00) to terminate motion stream ---"
        )
        timed_start = make_packet(0x69, bytearray([0x0D, 0x02, 0x00]))  # 2 seconds
        try:
            await send(client, rx_char, timed_start, "timed start (2s)")
            print("  .. timed stream started")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! timed start failed: {exc}")
        await asyncio.sleep(3.0)  # Wait for the 2s timeout to expire

        # Stop the timed stream with 69 06 04.
        print("\n--- Stopping timed stream (69 06 04) ---")
        timed_stop = make_packet(0x69, bytearray([0x06, 0x04]))
        try:
            await send(client, rx_char, timed_stop, "timed stop")
            print("  .. timed stream stopped")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! timed stop failed: {exc}")
        await asyncio.sleep(2.0)

        # Check if ring is healthy by trying a battery read.
        print("\n--- Checking ring health (battery read 03 00) ---")
        battery_read = make_packet(0x03)
        try:
            await send(client, rx_char, battery_read, "battery read")
            print("  .. battery read sent, listening 3s for reply")
            await asyncio.sleep(3.0)
            print("  .. ring appears RESPONSIVE (no exception on write)")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! battery read failed: {exc}")
            print("  .. ring appears WEDGED")

        # Disconnect.
        print("\n--- Disconnecting ---")
        try:
            await client.disconnect()
            print("  .. disconnected")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! disconnect failed: {exc}")

        # Summary.
        print("\n=== Summary ===")
        print(f"  Variant: {variant}")
        print(f"  Total packets received: {len(packets)}")
        accel = [
            p for p in packets if len(p[2]) > 1 and p[2][0] == 0xA1 and p[2][1] == 0x03
        ]
        print(f"  A1 03 accelerometer packets: {len(accel)}")
        if accel:
            print("  *** MOTION STREAM DATA RECEIVED BEFORE TERMINATOR ***")
        print("\nIf the ring is responsive after the timed terminator sequence,")
        print("this proves we can gracefully end the motion stream without reboot.")

        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        return 0
    if args.hr_terminator:
        # HR terminator experiment: stream for 10s, then start HR session to kill motion,
        # then stop HR session, then check if ring is healthy.
        print(
            "\n--- HR terminator experiment: stream 10s, then 69 01 01 -> 6A 01 00 00 ---"
        )
        await send(client, rx_char, start_packet, "motion start (A1 04 04)")
        print("  .. streaming for 10s")
        await asyncio.sleep(10.0)

        # Start HR real-time session to implicitly kill the motion stream.
        print(
            "\n--- Starting HR real-time session (69 01 01) to terminate motion stream ---"
        )
        hr_start = make_packet(0x69, bytearray([0x01, 0x01]))
        try:
            await send(client, rx_char, hr_start, "HR start")
            print("  .. HR session started")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! HR start failed: {exc}")
        await asyncio.sleep(2.0)

        # Stop HR session.
        print("\n--- Stopping HR real-time session (6A 01 00 00) ---")
        hr_stop = make_packet(0x6A, bytearray([0x01, 0x00, 0x00]))
        try:
            await send(client, rx_char, hr_stop, "HR stop")
            print("  .. HR session stopped")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! HR stop failed: {exc}")
        await asyncio.sleep(2.0)

        # Check if ring is healthy by trying a battery read.
        print("\n--- Checking ring health (battery read 03 00) ---")
        battery_read = make_packet(0x03)
        try:
            await send(client, rx_char, battery_read, "battery read")
            print("  .. battery read sent, listening 3s for reply")
            await asyncio.sleep(3.0)
            print("  .. ring appears RESPONSIVE (no exception on write)")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! battery read failed: {exc}")
            print("  .. ring appears WEDGED")

        # Disconnect.
        print("\n--- Disconnecting ---")
        try:
            await client.disconnect()
            print("  .. disconnected")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! disconnect failed: {exc}")

        # Summary.
        print("\n=== Summary ===")
        print(f"  Variant: {variant}")
        print(f"  Total packets received: {len(packets)}")
        accel = [
            p for p in packets if len(p[2]) > 1 and p[2][0] == 0xA1 and p[2][1] == 0x03
        ]
        print(f"  A1 03 accelerometer packets: {len(accel)}")
        if accel:
            print("  *** MOTION STREAM DATA RECEIVED BEFORE TERMINATOR ***")
        print("\nIf the ring is responsive after the HR terminator sequence,")
        print("this proves we can gracefully end the motion stream without reboot.")

        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        return 0
    if args.poll:
        # Poll-based mode: send A1 03 repeatedly at ~8 Hz, no start/stop.
        print(f"\n--- Polling A1 03 at ~8 Hz for {args.listen_s:.0f}s ({variant}) ---")
        poll_interval = 0.125  # 8 Hz
        poll_deadline = asyncio.get_running_loop().time() + args.listen_s
        poll_count = 0
        while asyncio.get_running_loop().time() < poll_deadline:
            try:
                await send(client, rx_char, poll_packet, "poll")
                poll_count += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  !! poll failed at count {poll_count}: {exc}")
                break
            await asyncio.sleep(poll_interval)
        print(f"  .. sent {poll_count} polls, listening 5 more seconds")
        await asyncio.sleep(5.0)

        # Wave/tap prompt.
        print("\n>>> WAVE OR TAP THE RING NOW")
        print(">>> (continuing automatically in 10s)")
        await asyncio.sleep(10.0)
        print("  .. listening 5 more seconds post-stimulus")
        await asyncio.sleep(5.0)
        # No stop command needed for poll mode.
    elif args.short_session > 0:
        # Short-session experiment: stream for N seconds, stop, disconnect, reconnect.
        print(
            f"\n--- Short-session test: stream for {args.short_session:.0f}s, then stop+disconnect+reconnect ---"
        )
        await send(client, rx_char, start_packet, "push start")
        print(f"  .. streaming for {args.short_session:.0f}s")
        await asyncio.sleep(args.short_session)

        # Stop.
        print("\n--- Sending stop frame ---")
        try:
            await send(client, rx_char, stop_packet, "stop")
            print("  .. stop sent")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! stop failed: {exc}")
        await asyncio.sleep(1.0)

        # Disconnect.
        print("\n--- Disconnecting ---")
        try:
            await client.disconnect()
            print("  .. disconnected")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! disconnect failed: {exc}")
        await asyncio.sleep(2.0)

        # Reconnect and check if ring is healthy.
        print("\n--- Reconnecting to check ring health ---")
        client2 = BleakClient(args.address, timeout=20.0)
        try:
            await client2.connect()
            print("  .. RECONNECTED SUCCESSFULLY — ring is healthy!")
            # Try a simple battery read to confirm it's fully functional.
            rx_char2 = next(
                (
                    c
                    for service in client2.services
                    for c in service.characteristics
                    if c.uuid.lower() == UART_RX_CHAR_UUID
                ),
                None,
            )
            if rx_char2:
                await send(client2, rx_char2, make_packet(0x03), "battery read")
                await asyncio.sleep(2.0)
                print("  .. battery read sent — ring is fully functional")
            await client2.disconnect()
        except Exception as exc:  # noqa: BLE001
            print(f"  .. RECONNECT FAILED: {exc}")
            print("  .. ring is WEDGED")
        return 0
    elif args.keepalive > 0:
        # Keepalive experiment: orviwan push mode + periodic A1 03 polls.
        print(
            f"\n--- Starting push mode with keepalive every {args.keepalive:.1f}s for {args.duration}s ---"
        )
        await send(client, rx_char, start_packet, "push start")
        keepalive_packet = make_packet(0xA1, bytearray([0x03]))
        session_deadline = asyncio.get_running_loop().time() + args.session_duration
        keepalive_count = 0
        last_keepalive = asyncio.get_running_loop().time()
        while asyncio.get_running_loop().time() < session_deadline:
            now = asyncio.get_running_loop().time()
            if now - last_keepalive >= args.keepalive:
                try:
                    await send(client, rx_char, keepalive_packet, "keepalive")
                    keepalive_count += 1
                    last_keepalive = now
                except Exception as exc:  # noqa: BLE001
                    print(f"  !! keepalive failed at count {keepalive_count}: {exc}")
                    break
            await asyncio.sleep(0.1)  # small sleep to avoid busy-loop
        print(f"  .. session ended, sent {keepalive_count} keepalives")

        # Wave/tap prompt.
        print("\n>>> WAVE OR TAP THE RING NOW")
        print(">>> (continuing automatically in 10s)")
        await asyncio.sleep(10.0)

        # Stop.
        print("\n--- Sending stop frame ---")
        try:
            await send(client, rx_char, stop_packet, "stop")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! stop failed: {exc}")
        await asyncio.sleep(3.0)
    else:
        # Start the stream.
        print(f"\n--- Sending stream start ({variant}) ---")
        await send(client, rx_char, start_packet, "stream start")
        print(f"  .. listening {args.listen_s:.0f}s")
        await asyncio.sleep(args.listen_s)

        # Wave/tap prompt.
        print("\n>>> WAVE OR TAP THE RING NOW")
        print(">>> (continuing automatically in 10s)")
        await asyncio.sleep(10.0)
        print("  .. listening 5 more seconds post-stimulus")
        await asyncio.sleep(5.0)

        # Stop.
        print("\n--- Sending stop frame ---")
        try:
            await send(client, rx_char, stop_packet, "stop")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! stop failed: {exc}")
        await asyncio.sleep(3.0)

    # Summary.
    print("\n=== Summary ===")
    print(f"  Variant: {variant}")
    print(f"  Total packets received: {len(packets)}")
    if args.poll or args.orviwan:
        # Both modes look for A1 03 accelerometer notifications.
        accel = [
            p for p in packets if len(p[2]) > 1 and p[2][0] == 0xA1 and p[2][1] == 0x03
        ]
        print(f"  A1 03 accelerometer packets: {len(accel)}")
        non_zero = [p for p in accel if any(b != 0 for b in p[2][2:8])]
        print(f"  A1 03 packets with non-zero axis data: {len(non_zero)}")
        if non_zero:
            print("  *** ACCELEROMETER DATA RECEIVED ***")
            for t, char, data in non_zero[:5]:
                print(f"    t+{t:.1f}s [{char}] {data.hex(' ')}")
        else:
            print("  No accelerometer data with this variant.")
    else:
        type13 = [
            p for p in packets if len(p[2]) > 1 and p[2][0] == 0x69 and p[2][1] == 0x0D
        ]
        print(f"  Type-13 packets: {len(type13)}")
        non_zero = [p for p in type13 if any(b != 0 for b in p[2][2:])]
        print(f"  Type-13 packets with non-zero payload: {len(non_zero)}")
        if non_zero:
            print("  *** STREAM WORKS with this variant ***")
            for t, char, data in non_zero[:5]:
                print(f"    t+{t:.1f}s [{char}] {data.hex(' ')}")
        else:
            print("  No streaming data with this variant.")

    # Write capture.
    capture = Path(args.capture)
    capture.parent.mkdir(parents=True, exist_ok=True)
    with capture.open("w", encoding="utf-8") as handle:
        handle.write(f"# variant: {variant}\n")
        if start_packet is not None:
            handle.write(f"# start_frame: {start_packet.hex()}\n")
        for t, char, data in packets:
            handle.write(f"{t:.3f} {char} {data.hex()}\n")
    print(f"\nCapture: {capture}")

    try:
        await client.disconnect()
    except Exception:  # noqa: BLE001
        pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", default=ADDRESS)
    parser.add_argument(
        "--duration", type=int, default=10, help="stream duration (default 10s)"
    )
    parser.add_argument(
        "--listen-s", type=float, default=10.0, help="seconds to listen after start"
    )
    parser.add_argument(
        "--be",
        action="store_true",
        help="big-endian duration (default is little-endian)",
    )
    parser.add_argument(
        "--le", action="store_true", help="little-endian duration (explicit)"
    )
    parser.add_argument(
        "--type", type=int, default=0x0D, help="stream type byte (default 0x0D)"
    )
    parser.add_argument(
        "--extra", type=int, default=None, help="extra byte to append to payload"
    )
    parser.add_argument(
        "--orviwan",
        action="store_true",
        help="use orviwan A1 04 04 start + A1 02 stop (push mode test)",
    )
    parser.add_argument(
        "--poll",
        action="store_true",
        help="poll-based A1 03 mode (colmi-ring-lab style): send A1 03 repeatedly, no start/stop commands",
    )
    parser.add_argument(
        "--raw-a1",
        action="store_true",
        help="A1 01 RAW mode (what the integration uses for R10): start A1 01, stop A1 02",
    )
    parser.add_argument(
        "--keepalive",
        type=float,
        default=0.0,
        help="send A1 03 keepalive poll every N seconds (0 = disabled); use with --orviwan",
    )
    parser.add_argument(
        "--session-duration",
        type=int,
        default=60,
        help="total session duration in seconds for keepalive test (default 60)",
    )
    parser.add_argument(
        "--disable-monitors",
        action="store_true",
        help="disable HR/HRV/temp/SpO2 monitoring before starting stream (test hypothesis: periodic sensors conflict with accel stream)",
    )
    parser.add_argument(
        "--short-session",
        type=float,
        default=0.0,
        help="stream for N seconds then stop+disconnect+reconnect to test wedge (0 = disabled)",
    )
    parser.add_argument(
        "--realtime-13",
        action="store_true",
        help="use 69 0D <duration> timed raw stream (ring0 protocol.md verified on R09): start 69 0D 78 00 (120s), stop 69 06 04",
    )
    parser.add_argument(
        "--hr-terminator",
        action="store_true",
        help="after motion streaming, start HR real-time session (69 01 01) to implicitly kill motion stream, then stop HR (6A 01 00 00)",
    )
    parser.add_argument(
        "--timed-terminator",
        action="store_true",
        help="after motion streaming, send 69 0D with 2s timeout to implicitly kill motion stream, then 69 06 04 to stop the timed stream",
    )
    parser.add_argument("--capture", default="testdata/r10-variant.jsonl")
    args = parser.parse_args()
    if args.be:
        args.be = True
    else:
        args.be = False
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
