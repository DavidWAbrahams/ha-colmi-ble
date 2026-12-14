# What?

Integrate the Colmi line of smart rings with Home Assistant.
Colmi rings (like the R02, R03, R06, R08, R09, R10, R12) can be found for under $20 on AliExpress.
These can be distiguished because they use QRing as their phone app.
It will read heart rate, blood oxygen levels, steps, and a few other derived metrics.
It also supports gestures!

There is also partial support for some clones that are sold interchangeably on AliExpress, i.e. the Yucheng (YCBT) R20, R88, and R99 which use "Smarthealth" app. I've been burned by sellers mislabeling their product and wanted something to work for you in that case. They do not include gesture support.

# How?

Home Assistant will periodically pull data from your ring via Bluetooth Low Energy. When you leave the house, metrics are stored on the ring and Home Assistant processes them automatically upon your return home.

# Requirements

Your home assistant device must have the ability to make active Bluetooth Low Energy (BLE) connections. The bluetooth adapter in a raspberry pi or some PC motherboards will satisfy this. It will also work with ESPHome bluetooth proxies if they are configured something like this:

```
esp32_ble_tracker:
  scan_parameters:
    active: true

bluetooth_proxy:
  active: true
```

# Ring buying advice

Get a Colmi R02 or R03 if you are price sensitive, or R08 if you are a Home Assistant automation user or want temperature.

| Model             | Base Sensors (HR, HRV, SpO2) | Skin Temp Sensor | Accelerometer | Special Feature                     | Comments                                                             |
| :---------------- | :--------------------------: | :--------------: | :------------ | :---------------------------------- | :------------------------------------------------------------------- |
| R02 / R03         |              ✅              |        ❌        | 1hz           | -                                   | -                                                                    |
| R06               |              ✅              |        ❌        | 1hz           | High water resistance for swimmers  | Bigger shell, less comfortable                                       |
| R08               |              ✅              |        ✅        | 25hz          | Touch sensor (tap & swipe gestures) | Personal favorite for Home Assistant automation.                     |
| R09               |              ✅              |        ✅        | 25hz          | Concave shape                       | I personally dislike the concave shape.                              |
| R10               |              ✅              |        ✅        | ❌ freezes     | None (Assumed)                      | Supposedly identical to R09. Untested.                               |
| R12               |              ✅              |        ✅        | ❌ freezes     | Small LCD screen                    | Interesting idea, but the LCD screen isn't easily programmable AFAIK |
| Yucheng R20/88/90 |              ✅              |        ✅        | ❌            | No gestures!                        | minimal support incase you get shipped a clone                       |

Be VERY careful which listing you buy on AliExpress. Many listings are clones with poorly translated apps and no 3rd party support. Do not trust the model number alone. You want a listing that either explicitly says Colmi brand, or mentions the QRing app. (Check the user manual PDF. It will have a QR code for the app.) This integration is compatible with QRing, not JRing/RWFit clones. It MINIMALLY supports some SmartHealth clones.

# Setup

Install HACS. Add this repo to your Custom Repositories. Install "Colmi Ring" from the HACS list.

If for some reason autodiscovery doesn't work, try going to Settings -> Devices and Services -> Add Integration -> Colmi Ring

# Filling in the gaps (backfill)

The ring only reports data while it is within Bluetooth range of Home Assistant. When you leave the house, the BLE connection drops and Home Assistant stops receiving data.

The ring doesn't stop measuring, though. It keeps logging heart rate and activity to internal memory. When you come home and the ring reconnects, this integration reads that stored log.

# Gestures

| Switch           | What it does                                                                                                                                                                                   | What it costs                                                                                                                                                                                               |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Wave Detection` | Asks the ring to run its own on-device hand wave detector                                                                                                                                      | Small power draw. Turns itself off after a configurable timeout (default unlimited)                                                    |
| `Motion Stream`  | Makes the ring stream raw accelerometer data continuously. The integration derives gestures from that stream (i.e. `Raised hand` - see below), and the raw values are published as sensors too | Draws heavy power and disables other sensors; turns itself off after a configurable number of minutes (30 by default, restarted on every gesture) |

These are both behind switches to conserve battery power.

The stream-derived gestures are designed within the limits of the hardware: the stock R02
firmware sends one sample per second, meaning rapid movement is lost. So the gestures I implement are really _hand poses_ that you hold for seconds. They get a little crisper if
you flash the 4 Hz firmware mentioned below or have a ring with the newer realtek chipset (R08, R09, R10, ?). How long a pose must be held is configurable in the
integration's options.

| Gesture       | Fires when                                                                                                                     |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `hand_still`  | your hand stays roughly motionless for the hold time                                                                           |
| `hand_flip`   | you hold one pose (e.g. palm up), quickly turn your hand 180°, and hold the opposite pose (palm down)                          |
| `raised_hand` | your hand stays roughly motionless _and_ raised - the `Vertical Angle` sensor above ~70° - for the hold time (4 s by default). |
| `hand_chop`   | hold arm vertical (raised), rapidly lower it to horizontal, and hold.                                                          |

Each gesture also has a matching _event entity_ (`event.<ring>_wave`, `event.<ring>_hand_still`,
`event.<ring>_hand_flip`, `event.<ring>_raised_hand`, `event.<ring>_hand_chop`), which is how
automations trigger on gestures. The event type equals the gesture key:

```yaml
trigger:
  - platform: event
    event_type: hand_flip
    target:
      entity_id: event.<ring>_hand_flip
action:
  - variables:
      angle_deg: "{{ trigger.event.data.angle_deg }}"
```

The R08 touch surface works the same way, with one exception: the `Tap` entity follows the
Home Assistant button standard, so it fires `single_press` and `multi_press` (the latter
carrying a `press_count` attribute) and works with the unified **Button pressed** trigger and
its Number of presses option. The swipe entities fire `swipe_up` / `swipe_down`.

# Migrating to 0.4.0

Version 0.4.0 adopted Home Assistant's standard button event types and **removed the old
`colmi_ring_touch` and `colmi_ring_gesture` bus events**. Automations that still reference
them will not error, but they will silently stop triggering. After updating, the integration
raises a repair issue (Settings → Devices & Services → Repairs) naming any affected
automations.

Migrate each trigger to the matching event entity:

| Old trigger                                                       | New trigger                                                     |
| ----------------------------------------------------------------- | --------------------------------------------------------------- |
| `event_type: colmi_ring_touch` + `gesture: tap`                   | Tap entity: `single_press` / `multi_press` (or Button pressed)  |
| `event_type: colmi_ring_touch` + `gesture: swipe_up` / `swipe_down` | `swipe_up` / `swipe_down` on the swipe entity                 |
| `event_type: colmi_ring_gesture` + `gesture: <key>`               | `<key>` on the gesture entity (`wave`, `hand_still`, ...)       |

Also note the event-data field `tap_count` is now `press_count`.

## Raw accelerometer data

While the `Motion Stream` switch is on, the ring's accelerometer readings are also published as
four sensors, all in units of `g` and in the ring's own axis frame:

| Sensor                         | Value                          |
| ------------------------------ | ------------------------------ |
| `sensor.<ring>_acceleration_x` | X axis, as the ring reports it |
| `sensor.<ring>_acceleration_y` | Y axis, as the ring reports it |
| `sensor.<ring>_acceleration_z` | Z axis, as the ring reports it |
| `sensor.<ring>_acceleration`   | `sqrt(x^2 + y^2 + z^2)`        |

On my R02 ring, the axis are like this:
z: the axis through the finger hole
Y: in the plane of the ring, roughly through the charging port
x: in the plane of the ring, roughly through the red LED

In the stock firmware, these messages are sent once per second. You can easily flash a modified firmware
from your browser that increases an R02 to 4 messages per second. See [R02_3.00.06_FasterRawValuesMOD.bin](https://github.com/atc1441/ATC_RF03_Ring/blob/main/R02_3.00.06_FasterRawValuesMOD.bin) which can be flashed using [ATC RF03 Ring OTA Flasher](https://atc1441.github.io/ATC_RF03_Writer.html). Then you may adjust this integration's "motion_sensor_update_s" setting to a lower value, like 0.25s, understanding that it will create a lot of data in your Home Assistant database.

## Vertical angle

`sensor.<ring>_vertical_angle` is a derived motion sensor: how far the finger is deflected from the horizontal plane. It reads between 0° and 90°:

- **0** when the ring is held horizontally (the finger is parallel to the floor),
- **90** when the ring is held vertically (the finger is perpendicular to the floor). Up or down both read positive 90°; we don't know which orientation you put the ring on you finger.

In practice the reading never quite reaches either limit: sensor noise bounds most readings between 2° and 88°. If you want the sensors to actually use the full 0-90° scale,
there are two configuration options to manually adjust the endpoints.

# Omitted sensors

Some of these rings emit dubious metrics like blood pressure, blood sugar, ECG, etc. On a $20 optical ring there is no hardware sensor for them. They are probably correlational nonsense, so I don't expose them.

# Related projects

If you find that the accuracy or frequency of these sensors is not good enough for you, consider using my [Sensor Fusion integration](https://github.com/DavidWAbrahams/hass-sensor-fusion) to combine readings from multiple cheap rings. Wear 4 rings to get updates 4x as frequently, with less bias.
