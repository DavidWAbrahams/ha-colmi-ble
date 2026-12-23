"""Echo-matching for the touch enable: the armed-but-silent guard.

The touch switch confirms its ``3B 02`` enable by waiting for the ring's echo.
Accepting *any* touch-control frame as that echo lets a late echo of the
previous disable/wake on the same connection masquerade as confirmation, so
the switch reports "armed" for an enable the ring never took (HA issue: touch
mode silently not enabling while the switch stays on). The matcher must accept
only an echo of the exact config frame that was sent.
"""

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
