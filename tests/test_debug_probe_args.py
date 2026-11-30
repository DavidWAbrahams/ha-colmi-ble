"""Accepted shapes for the ``colmi_ring.debug_packet_probe`` arguments.

Converted from ``scripts/_probe_args_check.py``. ``debug_packet_probe`` takes
list-of-string fields, but what the handler actually receives depends on how the
call was authored: a YAML list arrives as a list, a form built from an object
selector arrives as a mapping, a pasted JSON array arrives as a string. Every
shape must land on the same parsed result, so nobody has to guess the accepted
syntax at 1am. The ``homeassistant`` import chain is stubbed by ``conftest.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.colmi_ring import debug_probe

REPO_ROOT = Path(__file__).resolve().parents[1]

FRAME = "3B 02 00 01 02 00 00 00 00 00 00 00 00 00 00 40"
EXPECTED_FRAME = ["3b 02 00 01 02 00 00 00 00 00 00 00 00 00 00 40"]

BASE_UUID = "00002a4c-0000-1000-8000-00805f9b34fb"
REPORT_UUID = "00002a4d-0000-1000-8000-00805f9b34fb"


def frames_of(value: object) -> list[str]:
    return [bytes(packet).hex(" ") for packet in debug_probe._parse_frames(value)]


def writes_of(value: object) -> list[str]:
    return [
        f"{uuid}={bytes(payload).hex(' ')}"
        for uuid, payload in debug_probe._parse_writes(value)
    ]


def rejects(func, value: object) -> bool:
    """True when ``func(value)`` rejects the input instead of guessing."""
    try:
        func(value)
    except (TypeError, ValueError):
        return True
    return False


@pytest.mark.parametrize(
    ("label", "value", "expected"),
    [
        ("omitted (None)", None, []),
        ("YAML list", [FRAME], EXPECTED_FRAME),
        ("selector mapping", {"0": FRAME}, EXPECTED_FRAME),
        ("JSON string", f'["{FRAME}"]', EXPECTED_FRAME),
        ("bare hex string", FRAME, EXPECTED_FRAME),
        ("newline separated", f"{FRAME}\n\n{FRAME}", EXPECTED_FRAME * 2),
        (
            "colons tolerated",
            ["3B:02:00:01:02:00:00:00:00:00:00:00:00:00:00:40"],
            EXPECTED_FRAME,
        ),
    ],
    ids=lambda v: str(v)[:24],
)
def test_frames_field_shapes(label: str, value: object, expected: list[str]) -> None:
    assert frames_of(value) == expected


@pytest.mark.parametrize(
    "value",
    [["zz"], ["AA" * 32]],
    ids=["bad hex", "over-long frame"],
)
def test_frames_reject_bad_input(value: list[str]) -> None:
    assert rejects(debug_probe._parse_frames, value)


@pytest.mark.parametrize(
    ("label", "value", "expected"),
    [
        ("omitted (None)", None, []),
        ("YAML list", ["2a4c = 01"], [f"{BASE_UUID}=01"]),
        ("selector mapping", {"0": "2a4c = 01"}, [f"{BASE_UUID}=01"]),
        ("JSON string", '["2a4c = 01"]', [f"{BASE_UUID}=01"]),
        ("full 128-bit UUID", [f"{BASE_UUID} = 01"], [f"{BASE_UUID}=01"]),
        ("multi-byte payload", ["2a4d = 01 02"], [f"{REPORT_UUID}=01 02"]),
    ],
    ids=lambda v: str(v)[:24],
)
def test_writes_field_shapes(label: str, value: object, expected: list[str]) -> None:
    assert writes_of(value) == expected


@pytest.mark.parametrize(
    "value",
    [["2a4c 01"], ["2a4c ="], ["2a4c = zz"], 42],
    ids=["missing '='", "empty bytes", "non-hex", "wrong type"],
)
def test_writes_reject_bad_input(value: object) -> None:
    assert rejects(debug_probe._parse_writes, value)


@pytest.mark.parametrize("field", ["frames", "writes"])
def test_services_yaml_keeps_list_fields_selector_free(field: str) -> None:
    """The list fields must stay free-text; object selectors break the parsing."""
    services = (
        REPO_ROOT / "custom_components" / "colmi_ring" / "services.yaml"
    ).read_text(encoding="utf-8")
    next_field = {"frames": "\n    writes:", "writes": "\n    subscribe_all:"}
    block = services.split(f"\n    {field}:")[1].split(next_field[field])[0]
    assert "selector:" not in block
    assert "description" in block and "example" in block
