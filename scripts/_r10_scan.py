#!/usr/bin/env python3
"""
Short BLE scan to check whether the R10 (30:38:46:34:37:03) is advertising.

Dev-only; pairs with _r10_stream_probe.py. Use when a connect fails with
"Unreachable" to tell apart "ring not advertising at all" from "advertising
but connection refused".
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from bleak import BleakScanner

TARGET = "30:38:46:34:37:03"


async def scan(seconds: float, target: str) -> int:
    print(f"Scanning {seconds:.0f}s for {target} (and any 0x69-family rings)...")
    found: dict[str, object] = {}

    def on_ad(device, adv) -> None:
        addr = device.address.upper()
        found[addr] = adv
        name = adv.local_name or "?"
        rssi = adv.rssi
        print(f"  {addr}  name={name!r}  rssi={rssi}")

    scanner = BleakScanner(detection_callback=on_ad)
    await scanner.start()
    await asyncio.sleep(seconds)
    await scanner.stop()

    print(f"\n{len(found)} device(s) seen")
    if target.upper() in found:
        adv = found[target.upper()]
        print(f"TARGET PRESENT: name={adv.local_name!r} rssi={adv.rssi}")
        return 0
    print("TARGET ABSENT: not advertising during the scan window")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=15.0)
    parser.add_argument("--address", default=TARGET)
    args = parser.parse_args()
    return asyncio.run(scan(args.seconds, args.address))


if __name__ == "__main__":
    sys.exit(main())
