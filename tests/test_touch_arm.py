"""Echo-matching for the touch enable: the armed-but-silent guard, plus the
defensive touchWake sent after a confirmed arm.

The touch switch confirms its ``3B 02`` enable by waiting for the ring's echo.
Accepting *any* touch-control frame as that echo lets a late echo of the
previous disable/wake on the same connection masquerade as confirmation, so
the switch reports "armed" for an enable the ring never took (HA issue: touch
mode silently not enabling while the switch stays on). The matcher must accept
only an echo of the exact config frame that was sent.
"""

import asyncio

from custom_components.colmi_ring import api as api_mod
from custom_components.colmi_ring.api import (
    ColmiRingApiClientCommunicationError,
    _RingConnection,
)
from custom_components.colmi_ring.colmi_codec import r08


def _frame(sub: int, app_type: int, tail: int) -> bytearray:
    return r08.make_packet(
        r08.CMD_TOUCH_CONTROL,
        bytearray([r08.SUB_TOUCH, sub, app_type & 0xFF, tail & 0xFF]),
    )


def test_echo_of_the_sent_enable_matches() -> None:
    """The config frame we sent, echoed verbatim, confirms the enable."""
    app_type, sleep_minutes = r08.TOUCH_APP_TYPE_MEDIA, 15
    sent = r08.touch_config_packet(app_type, sleep_minutes)
    assert r08.touch_enable_echo_matches(sent, app_type, sleep_minutes)


def test_echo_of_a_disable_does_not_match() -> None:
    """A (late) echo of the previous 3B 02 01 off frame is not an enable ack."""
    off = r08.touch_off_packet()
    assert not r08.touch_enable_echo_matches(
        off, r08.TOUCH_APP_TYPE_MEDIA, r08.DEFAULT_TOUCH_SLEEP_MINUTES
    )


def test_echo_of_a_wake_does_not_match() -> None:
    """A wake frame on the same command/sub pair is not an enable ack either."""
    wake = r08.touch_wake_packet(r08.TOUCH_APP_TYPE_MEDIA)
    assert not r08.touch_enable_echo_matches(
        wake, r08.TOUCH_APP_TYPE_MEDIA, r08.DEFAULT_TOUCH_SLEEP_MINUTES
    )


def test_echo_with_different_values_does_not_match() -> None:
    """A config frame whose appType/sleep bytes differ is not *our* enable."""
    other = _frame(
        r08.SUB_TOUCH_CONFIG,
        r08.TOUCH_APP_TYPE_MEDIA,
        r08.DEFAULT_TOUCH_SLEEP_MINUTES + 1,
    )
    assert not r08.touch_enable_echo_matches(
        other, r08.TOUCH_APP_TYPE_MEDIA, r08.DEFAULT_TOUCH_SLEEP_MINUTES
    )


def test_short_or_foreign_frames_do_not_match() -> None:
    """Truncated frames and other command bytes are rejected, not crashed on."""
    assert not r08.touch_enable_echo_matches(
        bytearray([r08.CMD_TOUCH_CONTROL, r08.SUB_TOUCH]), 0, 0
    )
    foreign = bytearray(_frame(r08.SUB_TOUCH_CONFIG, 0, 0))
    foreign[0] = 0x99
    assert not r08.touch_enable_echo_matches(foreign, 0, 0)


def _arm_conn(*, wake_fails: bool = False) -> _RingConnection:
    """A connection stub whose sends echo config frames back to listeners."""
    conn = _RingConnection.__new__(_RingConnection)
    conn._address = "AA:BB:CC:DD:EE:FF"
    conn._sent: list[bytes] = []
    conn._listeners: dict[int, list] = {}

    def add_listener(cmd: int, listener) -> None:  # noqa: ANN001, ANN202
        conn._listeners.setdefault(cmd, []).append(listener)

    def remove_listener(cmd: int, listener) -> None:  # noqa: ANN001, ANN202
        conn._listeners.get(cmd, []).remove(listener)

    async def _send(packet: bytearray) -> None:
        conn._sent.append(bytes(packet))
        if packet[2] == r08.SUB_TOUCH_WAKE and wake_fails:
            raise ColmiRingApiClientCommunicationError("wake write refused")
        if packet[2] == r08.SUB_TOUCH_CONFIG:
            for listener in list(conn._listeners.get(r08.CMD_TOUCH_CONTROL, [])):
                listener(bytearray(packet))

    conn.add_listener = add_listener  # type: ignore[method-assign]
    conn.remove_listener = remove_listener  # type: ignore[method-assign]
    conn._send = _send  # type: ignore[method-assign]
    return conn


async def _arm(conn: _RingConnection, monkeypatch) -> str:
    monkeypatch.setattr(api_mod, "TOUCH_ECHO_TIMEOUT_S", 1.0)
    return await conn.set_touch_control(True, app_type=1, sleep_minutes=15)


def test_enable_sends_touch_wake_after_confirmed_arm(monkeypatch) -> None:
    """A confirmed arm is followed by the defensive 3B 02 02 wake frame."""
    conn = _arm_conn()
    assert asyncio.run(_arm(conn, monkeypatch)) == "armed"
    assert conn._sent == [
        bytes(r08.touch_config_packet(1, 15)),
        bytes(r08.touch_wake_packet(1)),
    ]


def test_enable_still_arms_when_the_wake_write_fails(monkeypatch) -> None:
    """The wake frame is defensive: its failure never demotes a confirmed arm."""
    conn = _arm_conn(wake_fails=True)
    assert asyncio.run(_arm(conn, monkeypatch)) == "armed"
    # The wake write was attempted (recorded) and then refused; the arm stands.
    assert conn._sent == [
        bytes(r08.touch_config_packet(1, 15)),
        bytes(r08.touch_wake_packet(1)),
    ]
