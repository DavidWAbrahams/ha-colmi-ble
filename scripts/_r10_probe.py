#!/usr/bin/env python3
"""
Ad hoc connectivity probe for the R10 ring (30:38:46:34:37:03).

Dev-only investigation tool; NOT part of the integration and not for
submission. Talks to the ring with plain ``bleak`` from this workstation,
outside Home Assistant, to verify direct adapter access works and to get a
first raw look at how the ring answers the standard Colmi commands.

Steps:
  1. Connect to the ring (retries a few times; BLE rings are flaky).
  2. Dump the full GATT table (services, characteristics, properties).
  3. Subscribe to every notify characteristic offered.
  4. Send the host introduction (0x04) the integration normally sends, and
     wait briefly for the zeroed 0x04 echo.
  5. Send the battery read (0x03) and listen for the reply.

Usage::

    python scripts/_r10_probe.py

Important: the ring serves a single central. Pause or disable the HA config
entry for this ring before running, and keep the ring near this machine's
Bluetooth adapter.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from bleak import BleakClient

ADDRESS = "30:38:46:34:37:03"

# The Colmi vendor UUIDs (copied from the integration for reference only;
# nothing here imports integration code).
UART_SERVICE_UUID = "6e40fff0-b5a3-f393-e0a9-e50e24dcca9e"
UART_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UART_TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
VENDOR_SERVICE_V2_UUID = "de5bf728-d711-4e47-af26-65e3012a5dc7"
VENDOR_COMMAND_CHAR_V2_UUID = "de5bf72a-d711-4e47-af26-65e3012a5dc7"
VENDOR_NOTIFY_CHAR_V2_UUID = "de5bf729-d711-4e47-af26-65e3012a5dc7"

CMD_HOST_INTRO = 0x04
CMD_BATTERY = 0x03


def make_packet(command: int, sub_data: bytes | None = None) -> bytearray:
    """16-byte Colmi frame: command in byte 0, payload after, checksum last."""
    packet = bytearray(16)
    packet[0] = command
    if sub_data:
        packet[1 : 1 + len(sub_data)] = sub_data
    packet[-1] = sum(packet) & 0xFF
    return packet


def write_needs_response(char) -> bool:
    """Mirror the integration's rule: WWR-only chars need response=False."""
    props = set(char.properties)
    if "write-without-response" in props:
        return False
    return "write" in props


async def connect_with_retry(client: BleakClient, attempts: int = 3) -> None:
    """Connect, retrying a few times; these rings refuse sometimes."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await client.connect()
            print(f"  connected on attempt {attempt}")
            return
        except Exception as exc:  # noqa: BLE001 - ad hoc probe, catch all
            last_error = exc
            print(f"  connect attempt {attempt} failed: {exc}")
            await asyncio.sleep(2.0)
    msg = f"could not connect after {attempts} attempts"
    raise RuntimeError(msg) from last_error


def dump_gatt(client: BleakClient) -> None:
    print("\nGATT table:")
    for service in client.services:
        print(f"  service {service.uuid}  [{service.description}]")
        for char in service.characteristics:
            props = ",".join(char.properties)
            print(f"    char {char.uuid}  [{props}]")
            for desc in char.descriptors:
                print(f"      desc {desc.uuid}")


async def listen_for(seconds: float, label: str, seen: list) -> None:
    """Wait ``seconds`` collecting notifications into ``seen``."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
    if seen:
        print(f"  {label}: {len(seen)} notification(s)")
        for char_uuid, data in seen:
            print(f"    << [{char_uuid}] {bytes(data).hex(' ')}")
    else:
        print(f"  {label}: no notifications")


async def run(address: str, listen_seconds: float) -> int:
    print(f"Connecting to {address} ...")
    client = BleakClient(
        address,
        disconnected_callback=lambda _c: print("  !! disconnected"),
        timeout=20.0,
    )

    seen: list[tuple[str, bytearray]] = []

    def on_notify(char, data: bytearray) -> None:
        seen.append((char.uuid.lower(), bytearray(data)))
        print(f"  << [{char.uuid}] {bytes(data).hex(' ')}")

    try:
        await connect_with_retry(client)
    except RuntimeError as exc:
        print(f"\nFAIL: {exc}")
        return 1

    try:
        info = await client.get_connected_peripheral_info()
        print(f"  connected: name={info.name!r}")
    except Exception as exc:  # noqa: BLE001
        print(f"  (peripheral info unavailable: {exc})")

    dump_gatt(client)

    # Subscribe to every notify/indicate characteristic.
    subscribed: list[str] = []
    for service in client.services:
        for char in service.characteristics:
            if "notify" in char.properties or "indicate" in char.properties:
                try:
                    await client.start_notify(char, on_notify)
                    subscribed.append(char.uuid)
                except Exception as exc:  # noqa: BLE001
                    print(f"  subscribe failed for {char.uuid}: {exc}")
    print(f"\nSubscribed: {len(subscribed)} characteristic(s)")
    if not subscribed:
        print("  !! no notify characteristics found; replies cannot arrive")

    # Host introduction, same frame the integration sends.
    intro = make_packet(CMD_HOST_INTRO, bytes([0x01, 0x00]) + b"HA")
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
        # Fall back: any write-capable characteristic in the vendor service.
        for service in client.services:
            for char in service.characteristics:
                if (
                    "write" in char.properties
                    or "write-without-response" in char.properties
                ):
                    rx_char = char
                    break
            if rx_char:
                break
    if rx_char is not None:
        print(f"Command channel: {rx_char.uuid}")

    if rx_char is None:
        print("  !! no writable characteristic found; cannot send commands")
    else:
        print(f"\nWriting intro 0x04 to {rx_char.uuid}")
        try:
            await client.write_gatt_char(
                rx_char,
                intro,
                response=write_needs_response(rx_char),
            )
            print("  intro sent")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! intro write failed: {exc}")
        await listen_for(2.0, "after intro", seen)
        seen.clear()

        # Battery read.
        battery = make_packet(CMD_BATTERY)
        print(f"\nWriting battery read 0x03 to {rx_char.uuid}")
        try:
            await client.write_gatt_char(
                rx_char,
                battery,
                response=write_needs_response(rx_char),
            )
            print("  battery command sent")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! battery write failed: {exc}")
        await listen_for(listen_seconds, "after battery read", seen)

        if seen:
            print("\nRESULT: ring answered -- direct bleak access works")
            return 0
        print("\nRESULT: connected, but the ring stayed silent on commands")
        return 2
    return 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--address",
        default=ADDRESS,
        help=f"ring MAC address (default {ADDRESS})",
    )
    parser.add_argument(
        "--listen",
        type=float,
        default=20.0,
        help="seconds to listen for replies (default 20)",
    )
    args = parser.parse_args()
    return asyncio.run(run(args.address, args.listen))


if __name__ == "__main__":
    sys.exit(main())
