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

Get a Colmi R02 or R03 if you are price sensitive, R08 if you are a Home Assistant automation user or want temperature. The R09/R10 sit in between (upgraded sensors like the R08, but no physical button).

| Model             | Base Sensors (HR, HRV, SpO2) | Skin Temp Sensor | Accelerometer | Special Feature                     | Comments                                                             |
| :---------------- | :--------------------------: | :--------------: | :------------ | :---------------------------------- | :------------------------------------------------------------------- |
| R02 / R03         |              ✅              |        ❌        | 1hz           | -                                   | -                                                                    |
| R06               |              ✅              |        ❌        | 1hz           | High water resistance for swimmers  | Bigger shell, less comfortable                                       |
| R08               |              ✅              |        ✅        | 25hz          | Touch sensor (tap & swipe gestures) | Personal favorite for Home Assistant automation.                     |
| R09               |              ✅              |        ✅        | 25hz          | Concave shape                       | I personally dislike the concave shape.                              |
| R10               |              ✅              |   ❓ (Unclear)   | 25hz?         | None (Assumed)                      | Supposedly identical to R09. Untested.                               |
| R12               |              ✅              |        ❓        | 25hz?         | Small LCD screen                    | Interesting idea, but the LCD screen isn't easily programmable AFAIK |
| Yucheng R20/88/90 |              ✅              |        ✅        | ❌            | No gestures!                        | minimal support incase you get shipped a clone                       |

Be VERY careful which listing you buy on AliExpress. Many listings are clones with poorly translated apps and no 3rd party support. Do not trust the model number alone. You want a listing that either explicitly says Colmi brand, or mentions the QRing app. (Check the user manual PDF. It will have a QR code for the app.) This integration is compatible with QRing, not JRing/RWFit clones. It MINIMALLY supports some SmartHealth clones.

# Setup

Install HACS. Add this repo to your Custom Repositories. Install "Colmi Ring" from the HACS list.

If for some reason autodiscovery doesn't work, try going to Settings -> Devices and Services -> Add Integration -> Colmi Ring

# A note on SpO2

The ring can sample SpO2 (blood oxygen) two ways. The **Monitor SpO2** switch turns on the ring's own all-day background logging, so it records a blood-oxygen value into each slot of its day whether or not Home Assistant is in range (the ring picks its own cadence, and there is no interval to set, like HRV). That history is what the SpO2 sensor graphs; the switch shows the ring's answer on the last poll, so a change made in a vendor app shows up here too. Rings whose firmware reports no blood-oxygen capability are never asked, and the switch stays greyed out instead of pretending to control a feature the device lacks.

Separately, the **Read SpO2** button triggers a single on-demand measurement. That is useful for an occasional reading, and you can automate pressing it in Home Assistant as you wish - but for an ongoing trend prefer the Monitor SpO2 switch, since a background-logging ring samples on its own schedule without repeated on-demand wakeups. Background SpO2 sampling may be a larger battery drain than heart rate, so it is opt-in like the other monitors.

# Filling in the gaps (backfill)

The ring only reports data while it is within Bluetooth range of Home Assistant. When you leave the house, the BLE connection drops and Home Assistant stops receiving data.

The ring doesn't stop measuring, though. It keeps logging heart rate and activity to internal memory. When you come home and the ring reconnects, this integration reads that stored log.

# Gestures

| Switch           | What it does                                                                                                                                                                                   | What it costs                                                                                                                                                                                               |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Wave Detection` | Asks the ring to run its own on-device hand wave detector                                                                                                                                      | Shares the Bluetooth link: heart rate, battery and steps keep updating while it is on; turns itself off after a configurable timeout (default unlimited)                                                    |
| `Motion Stream`  | Makes the ring stream raw accelerometer data continuously. The integration derives gestures from that stream (i.e. `Raised hand` - see below), and the raw values are published as sensors too | Takes the link exclusively, so health metrics freeze while it is on, and it drains the battery quickly; turns itself off after a configurable number of minutes (30 by default, restarted on every gesture) |

These are both behind switches to conserve battery power.

The stream-derived gestures are designed within the limits of the hardware: the stock R02
firmware sends one sample per second, meaning rapid movement is lost. So the gestures I implement are really _hand poses_ that you hold for seconds. They get a little crisper if
you flash the 4 Hz firmware mentioned below. How long a pose must be held is configurable in the
integration's options.

| Gesture       | Fires when                                                                                                                     |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `hand_still`  | your hand stays roughly motionless for the hold time                                                                           |
| `hand_flip`   | you hold one pose (e.g. palm up), quickly turn your hand 180°, and hold the opposite pose (palm down)                          |
| `raised_hand` | your hand stays roughly motionless _and_ raised - the `Vertical Angle` sensor above ~70° - for the hold time (4 s by default). |

Each gesture also has a matching _event entity_ (`event.<ring>_wave`, `event.<ring>_hand_still`,
`event.<ring>_hand_flip`, `event.<ring>_raised_hand`), so automations can trigger on either the
entity or the event below.

There is a `colmi_ring_gesture` event that carries the gesture, and any future ones that
we may implement:

```yaml
trigger:
  - platform: event
    event_type: colmi_ring_gesture
    event_data:
      gesture: hand_flip
action:
  - variables:
      angle_deg: "{{ trigger.event.data.angle_deg }}"
```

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
