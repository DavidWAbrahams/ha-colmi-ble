"""
Event platform for colmi_ring: the detected gestures.

Each gesture is one event entity, triggered on by its own event type::

    trigger:
      - platform: event
        event_type: colmi_ring_gesture
        event_data:
          gesture: wave

Five motion gestures are offered. The wave is reported by the ring's own
detector while the Wave Detection switch holds the link; the event data's
``source`` field says so via ``ring``. The stillness, flip, raised-hand and
chop gestures are derived here from the RAW accelerometer stream while the
Motion Stream switch is on (``source`` = ``stream``): all are pose gestures,
held for seconds rather than flicked, so they survive the stock firmware's
one-sample-per-second rate.

The entities are created whenever the motion manager exists: a user who only
ever turns on Wave Detection still needs something to trigger on, and vice
versa.

Tap and the two swipes are a separate, R08-only set (see the Touch Control
switch and ``TouchManager``): a different sensor, a different firmware path.
The tap entity follows the Home Assistant button standard - BUTTON device
class, ``SINGLE_PRESS``/``MULTI_PRESS`` event types and the ``press_count``
attribute - so the unified "Button pressed" trigger works on it; the swipes
stay gesture-named events, since a swipe is not a press. The swipe directions
are measured, not guessed: the mapping lives in ``r08.USAGE_GESTURES``,
settled by a labelled on-device test.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.event import (
    ATTR_PRESS_COUNT,
    ButtonEventType,
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.core import callback

from .colmi_codec.r08 import (
    GESTURE_SWIPE_DOWN,
    GESTURE_SWIPE_UP,
    GESTURE_TAP,
    TouchEvent,
)
from .const import (
    CONF_DEVICE_FAMILY,
    FAMILY_COLMI,
    FAMILY_YCBT,
    LOGGER,
)
from .entity import ColmiRingEntity
from .gestures import (
    GESTURE_CHOP,
    GESTURE_FLIP,
    GESTURE_RAISED_HAND,
    GESTURE_STILL,
    GESTURE_WAVE,
    GestureEvent,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import ColmiRingDataUpdateCoordinator
    from .data import ColmiRingConfigEntry

# The gesture key is both the entity's unique-id suffix and the ``gesture`` value
# in the event data, so automations can rely on either.
ENTITY_DESCRIPTIONS = (
    EventEntityDescription(
        key=GESTURE_WAVE,
        name="Wave",
        # mdi:hand-waving postdates the Material Design Icons set this HA
        # version ships, so it renders as no icon at all; mdi:motion-sensor
        # reads as a walking person, so use the same hand as the "Raised
        # hand" event below, which is known to render.
        icon="mdi:hand-back-right",
    ),
    EventEntityDescription(
        key=GESTURE_STILL,
        name="Hand still",
        icon="mdi:hand-back-right-outline",
    ),
    EventEntityDescription(
        key=GESTURE_FLIP,
        name="Hand flip",
        icon="mdi:rotate-3d-variant",
    ),
    EventEntityDescription(
        key=GESTURE_RAISED_HAND,
        name="Raised hand",
        icon="mdi:hand-back-right",
    ),
    EventEntityDescription(
        key=GESTURE_CHOP,
        name="Hand chop",
        icon="mdi:content-cut",
    ),
)

# Touch gestures, for the ring's capacitive surface rather than its
# accelerometer. The tap reports presses, so its entity carries the standard
# button event types (``SINGLE_PRESS`` and ``MULTI_PRESS`` with its
# ``press_count`` attribute) and the BUTTON device class, which is what the
# unified "Button pressed" trigger and the Number of presses option key off.
# The swipes stay gesture-named events: a swipe is not a press, and no
# standard type describes one. The icons here are all old enough to be in the
# Material Design Icons set this HA version ships (unlike the mdi:hand-waving
# note above).
TOUCH_ENTITY_DESCRIPTIONS = (
    EventEntityDescription(
        key=GESTURE_TAP,
        name="Tap",
        icon="mdi:gesture-tap",
    ),
    EventEntityDescription(
        key=GESTURE_SWIPE_UP,
        name="Swipe Up",
        icon="mdi:gesture-swipe-up",
    ),
    EventEntityDescription(
        key=GESTURE_SWIPE_DOWN,
        name="Swipe Down",
        icon="mdi:gesture-swipe-down",
    ),
)

# Standard button event types for the tap entity. SINGLE_PRESS first: Home
# Assistant expects MULTI_PRESS to follow it, and the trigger prefers the
# gesture types over the physical ones when counting.
_TAP_EVENT_TYPES = [
    ButtonEventType.SINGLE_PRESS,
    ButtonEventType.MULTI_PRESS,
]


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 Unused function argument: `hass`
    entry: ColmiRingConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """
    Set up the gesture event entities.

    The entities exist for any Colmi setup: the wave has a second, independent
    source, and the listeners they register are harmless while nothing
    publishes to them. The Yucheng family is gated out entirely: its firmware
    has neither the RAW stream nor the on-device wave detector, so a gesture
    entity could never fire (and the Wave Detection switch behind it is never
    created).
    """
    if entry.data.get(CONF_DEVICE_FAMILY, FAMILY_COLMI) == FAMILY_YCBT:
        return
    coordinator: ColmiRingDataUpdateCoordinator = entry.runtime_data.coordinator
    async_add_entities(
        ColmiRingGestureEvent(
            coordinator=coordinator,
            entity_description=entity_description,
        )
        for entity_description in ENTITY_DESCRIPTIONS
    )
    # Touch is gated on the manager, which __init__ only builds for a model
    # whose advertisement name says it has the surface. Creating these for an
    # R07 would offer three triggers that can never fire.
    if entry.runtime_data.touch is not None:
        async_add_entities(
            ColmiRingTouchEvent(
                coordinator=coordinator,
                entity_description=entity_description,
            )
            for entity_description in TOUCH_ENTITY_DESCRIPTIONS
        )


class ColmiRingGestureEvent(ColmiRingEntity, EventEntity):
    """
    Fires when this gesture is reported by the ring.

    The entity's own event is named after the gesture, so it can be used as a
    per-gesture automation trigger. There is no standard event type for
    accelerometer poses, so the gesture key is both the unique-id suffix and
    the event type - the accepted pattern where the standard has nothing to
    offer.
    """

    _attr_has_entity_name = True
    # Not DIAGNOSTIC: these exist to be triggered on.

    def __init__(
        self,
        coordinator: ColmiRingDataUpdateCoordinator,
        entity_description: EventEntityDescription,
    ) -> None:
        """Initialize the event entity."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self._gesture = entity_description.key
        self._attr_event_types = [entity_description.key]
        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_gesture_{entity_description.key}"
        )
        self._unsubscribe: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Start listening for gestures once the entity is registered."""
        await super().async_added_to_hass()
        motion = self._motion_manager()
        if motion is None:  # pragma: no cover - setup order guard
            LOGGER.debug(
                "Colmi ring gesture entity %s has no motion manager", self._gesture
            )
            return
        self._unsubscribe = motion.add_event_listener(self._on_gesture)
        self.async_on_remove(self._unsubscribe)

    @callback
    def _on_gesture(self, event: GestureEvent) -> None:
        """Fire if this was our gesture."""
        if event.gesture != self._gesture:
            return
        self._trigger_event(self._gesture, event.as_event_data())
        # Event entities are otherwise stateless; this refreshes the
        # "last triggered" timestamp shown in the UI.
        self.async_write_ha_state()


class ColmiRingTouchEvent(ColmiRingEntity, EventEntity):
    """
    Fires when the ring's touch surface reports this gesture.

    Mirrors :class:`ColmiRingGestureEvent` with one difference in the matching:
    a touch report is a bitmap, so one report can legitimately carry more than
    one gesture, and every entity whose bit is set fires.

    The tap entity speaks the standard button vocabulary: it carries the
    BUTTON device class and the ``SINGLE_PRESS``/``MULTI_PRESS`` event types,
    so the unified "Button pressed" trigger (including its Number of presses
    option) works on it. The ring cannot count presses itself - it reports
    every press as its own HID report - so the counting is done by
    ``TouchManager``'s chain, and the chain's length rides out as the standard
    ``press_count`` attribute. The swipes keep their gesture-named event
    types: a swipe is not a press, and no standard type describes one.
    """

    _attr_has_entity_name = True
    # Not DIAGNOSTIC: these exist to be triggered on.

    def __init__(
        self,
        coordinator: ColmiRingDataUpdateCoordinator,
        entity_description: EventEntityDescription,
    ) -> None:
        """Initialize the event entity."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self._gesture = entity_description.key
        if self._gesture == GESTURE_TAP:
            # Button-standard entity: the trigger UI counts presses here.
            # SINGLE_PRESS must be listed for MULTI_PRESS to be valid.
            self._attr_device_class = EventDeviceClass.BUTTON
            self._attr_event_types = list(_TAP_EVENT_TYPES)
        else:
            self._attr_event_types = [self._gesture]
        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_touch_{entity_description.key}"
        )
        self._unsubscribe: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Start listening for touches once the entity is registered."""
        await super().async_added_to_hass()
        touch = self._touch_manager()
        if touch is None:  # pragma: no cover - setup order guard
            LOGGER.debug(
                "Colmi ring touch entity %s has no touch manager", self._gesture
            )
            return
        self._unsubscribe = touch.add_event_listener(self._on_touch)
        self.async_on_remove(self._unsubscribe)

    @callback
    def _on_touch(self, event: TouchEvent) -> None:
        """Fire if this report set our gesture's bit."""
        if self._gesture not in event.gestures:
            return
        data = event.as_event_data()
        if self._gesture == GESTURE_TAP:
            # One press is the standard single press; two or more are a multi
            # press, whose count is the standard ATTR_PRESS_COUNT attribute.
            if event.press_count > 1:
                data[ATTR_PRESS_COUNT] = event.press_count
                self._trigger_event(ButtonEventType.MULTI_PRESS, data)
            else:
                self._trigger_event(ButtonEventType.SINGLE_PRESS, data)
        else:
            self._trigger_event(self._gesture, data)
        # Refresh the "last triggered" timestamp shown in the UI.
        self.async_write_ha_state()
