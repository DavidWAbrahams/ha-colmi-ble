#!/usr/bin/env python3
"""Emit a clock-correct poll-replay ``frames:`` list for the 0xBA probe.

The debug probe pauses polling and holds the link, so a poll-triggered packet
such as the unmodeled ``0xBA`` cannot appear on its own. Replay the poll's
command frames through the probe's ``frames:`` field and watch which reply
carries ``ba ee``.

set_time and hr_log are clock-dependent, so this prints fresh ones for the
current UTC instant. Run it right before starting the probe and paste the list
straight into the service call.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent / "custom_components/colmi_ring")
)

from colmi_codec import (  # noqa: E402
    battery,
    hr,
    hr_settings,
    hrv_history,
    set_time,
    spo2,
    steps,
    stress,
    temperature,
)


def _hex(packet: bytearray) -> str:
    return " ".join(f"{b:02x}" for b in packet)


def main() -> int:
    now = datetime.now(tz=UTC)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    frames = [
        ("hr_settings", hr_settings.READ_HEART_RATE_LOG_SETTINGS_PACKET),
        ("battery", battery.BATTERY_PACKET),
        ("steps", steps.read_steps_packet(0)),
        ("set_time", set_time.set_time_packet(now)),
        ("hr_log", hr.read_heart_rate_packet(start_of_day)),
        ("hrv_pref", hrv_history.read_hrv_pref_packet()),
        ("hrv_sync", hrv_history.read_hrv_packet(0)),
        ("temp_pref", temperature.read_temp_pref_packet()),
        ("stress", stress.read_stress_packet()),
        ("spo2_pref", spo2.read_spo2_pref_packet()),
    ]
    print(f"# generated for UTC {now.isoformat()}")
    print("frames:")
    for name, packet in frames:
        print(f'  - "{_hex(packet)}"  # {name}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
