# Solar Monitor

**Wi-Fi solar panel monitoring system: ESP32-S3 firmware + Raspberry Pi dashboard**

Built in the **Bard College Physics Lab, Summer 2026 (July–August)**, with Kornelis Poort.
I designed and built the ESP32 breadboard circuit from scratch and wrote the firmware.

<p align="center">
  <img src="images/breadboard.jpg" width="60%" alt="ESP32-S3 and ADS1015 breadboard circuit">
</p>

Solar Monitor measures the voltage of up to four solar panels with an ESP32 and
sends the readings over Wi-Fi to a Raspberry Pi (or any computer), which shows
them on a live web dashboard and records them to CSV files. It can also read an
SPN1 sunshine sensor, so panel output can be compared with the available sunlight.

```text
Solar panels -> voltage dividers -> ADS1015 ADC -> ESP32-S3 --Wi-Fi--> Python app -> dashboard
                                                                           ^      -> CSV files
                                            SPN1 sensor --USB serial------'
```

## Features

- Four panel inputs, with 16 samples averaged per reading
- Detection of invalid or saturated (too high) inputs
- Readings over TCP, a web page, JSON, and the USB Serial Monitor
- Web dashboard with start and stop controls
- Averaged CSV recording, one file per device per day
- Optional Google Drive or other cloud backup through `rclone`
- Optional read-only API for downloading the CSV files

## Repository layout

| Folder | Contents |
|---|---|
| `firmware/solar-node/` | ESP32 firmware (PlatformIO project) |
| `raspi/` | Python app: dashboard, device drivers, CSV recording, backup, data API |
| `scripts/` | Setup, health check, config update, and backup helpers |
| `tests/` | Automated tests for the Python app |
| `hardware/` | Place for circuit (ECAD) and enclosure (MCAD) design files |
| `docs/` | Deployment and hardware file notes |
| `data/` | Recorded data; its contents are not uploaded to GitHub |

## Hardware

- Adafruit Feather ESP32-S3 (No PSRAM)
- Adafruit ADS1015 ADC, connected by I2C / STEMMA QT at address `0x48`
- One voltage divider per panel: R1 = 100 kΩ, R2 = 10 kΩ
- Raspberry Pi or other computer on the same network
- Optional: SPN1 sensor with a USB serial adapter

Each panel's divider output goes to one ADS1015 input, `A0` to `A3`:

```text
Panel + ---[ R1 100k ]---+---[ R2 10k ]--- GND --- Panel -
                         |
                     ADS1015 input
```

The firmware converts the measured voltage back to the panel voltage:

```text
panel voltage = ADC voltage x (R1 + R2) / R2 = ADC voltage x 11
```

Inputs of 2.00 V or more at the ADC, about **22 V at the panel**, are reported as
saturated. Check your panel's open-circuit voltage before connecting it. If you
use other resistors, update `PANEL_R1_OHMS` and `PANEL_R2_OHMS` in
`firmware/solar-node/src/main.cpp`.

## Voltage-divider design

A solar panel's voltage is far higher than the ADS1015 can safely read, so each
panel goes through a voltage divider first:

```text
V_adc = V_panel x R2 / (R1 + R2)
```

To choose the resistors, I worked through:

1. **Worst-case voltage:** use the panel's open-circuit voltage (Voc), the highest
   it can produce, not its normal operating voltage.
2. **ADC limit:** keep V_adc under the 2.0 V saturation limit, with a safety margin.
3. **Divider ratio:** pick R1 and R2 so that Voc x R2 / (R1 + R2) stays under that limit.
4. **Input impedance:** the ADS1015 input (about 6 MΩ) sits in parallel with R2.
   Keeping R2 small (10 kΩ) makes that error tiny (about 0.2%).

**Example, HeliaSol 436-2000-CFF panel** (Voc = 56.1 V, Vmpp = 43.1 V):

| Divider | Ratio | ADC voltage at Voc | Safe? |
|---|---|---|---|
| 100k / 10k (current) | 1/11 | 5.10 V | No, saturates above ~22 V |
| 330k / 10k | 1/34 | 1.65 V | Yes, with a ~18% margin |

So the current 100k/10k divider suits smaller panels, and a larger R1 (such as
330 kΩ) is needed before connecting a HeliaSol module.

## 1. Set up the ESP32

Install [PlatformIO](https://platformio.org/), then copy the example settings:

```bash
cp firmware/solar-node/src/secrets.example.h firmware/solar-node/src/secrets.h
```

Edit `secrets.h` with your node's ID, its name, and your Wi-Fi details. For an open
network, set `WIFI_HAS_PASSWORD` to `0`.

> **Never commit `secrets.h`.** It holds your Wi-Fi password, and Git already
> ignores it.

Build, upload, and open the Serial Monitor:

```bash
cd firmware/solar-node
pio run
pio run --target upload
pio device monitor
```

The Serial Monitor prints the board's IP address once it joins the Wi-Fi.

### Talk to the node

| Where | How |
|---|---|
| Web browser | `http://NODE_IP/` for text, `http://NODE_IP/json` for JSON |
| TCP port 1234 | `PING`, `INFO`, `STATUS`, `HEADER`, `READ`, `START`, `STOP` |
| USB Serial Monitor (115200 baud) | `PING`, `INFO`, `READ` |

`START` streams one reading per second until `STOP`. For example:

```bash
printf 'READ\n' | nc NODE_IP 1234
```

## 2. Run the dashboard

From the top folder of the repository:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp raspi/config/app_config.example.json raspi/config/app_config.json
```

Edit `raspi/config/app_config.json`:

- Replace `REPLACE_WITH_ESP32_IP` with the board's IP address.
- Make `uid` match `NODE_UID` in `secrets.h`; the app rejects a mismatch.
- Set the SPN1 serial `port`, or remove the `spn1` entry if you don't have one.

Then start the app:

```bash
uvicorn raspi.main:app --host 0.0.0.0 --port 8000 --app-dir .
```

Open <http://127.0.0.1:8000> and press Start. `app_config.json` is ignored by Git,
so your addresses and tokens stay private.

## Recorded data

While a run is active, each device with `recording` enabled writes one averaged
row per interval (10 seconds in the example config) to:

```text
data/sensor_data/<uid>/YYYY-MM-DD.csv
```

| Device | Columns after the timestamps and sample count |
|---|---|
| Solar node | `panel_voltage_1_v` to `panel_voltage_4_v`, `voltage_ok`, `rssi_dbm` |
| SPN1 | `total_w_m2`, `diffuse_w_m2`, `sun` |

Panels 1 to 4 are ADC inputs `A0` to `A3`. `voltage_ok` is 1 only when all four
panel readings are valid. Timestamps and daily files use UTC. Missing values are left blank.

## Backup and data API

Both are optional and set up in `app_config.json`:

- **Backup:** set the `rclone` remote under `backup`, then preview the timer files
  with `./scripts/install_backup_timer.py --config raspi/config/app_config.json --dry-run`.
  Run it with `sudo` and without `--dry-run` to install them, then enable the timer:

  ```bash
  sudo systemctl daemon-reload
  sudo systemctl enable --now solar-monitor-backup.timer
  ```

- **Data API:** set a private `data_api.token`. An empty token keeps the API off.

See [docs/deployment.md](docs/deployment.md) for API examples and for updating the
config after a `git pull`.

## Tests

```bash
pip install httpx
python -m unittest tests/test_*.py
```

## Skills shown

- **Embedded C++:** ESP32-S3 firmware with the Arduino framework and PlatformIO
- **Circuit design:** voltage dividers, ADC limits, input impedance and safety margins
- **Sensors and I2C:** reading the ADS1015 ADC and averaging samples to reduce noise
- **Networking:** Wi-Fi, a TCP command protocol, HTTP and JSON
- **Data acquisition:** validation, timestamps and CSV logging

## Next steps

- Run the monitoring server full-time to collect long-term panel data
- I–V and P–V curve characterization with a programmable electronic load,
  to find each panel's maximum power point (planned)

## Credits

| Who | Contribution |
|---|---|
| **Mohamed Farah Mohamed** | Built the ESP32 breadboard circuit and wrote the firmware (`firmware/`) |
| **Kornelis Poort** | Wrote the Raspberry Pi app, device drivers, and data recording (`raspi/`) |

Bard College Physics Lab, Summer 2026.
