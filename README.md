


# Bird Monitoring Station (Raspberry Pi + 1× BMP280 + Camera)

# Team members

Belal Salem\
Yashodha Rajagalgoda\
MD Ahsanul Habib Rahat\
Johnathan Tatipaka\
Prince 

## 1. Wiring (1× BMP280 over I2C)

| BMP280 Pin | Raspberry Pi GPIO Pin | Notes |
|---|---|---|
| `VCC` | Pin 1 (`3.3V`) | Never use 5V |
| `GND` | Pin 6 (`GND`) | Ground |
| `SDA` | Pin 3 (`GPIO 2 / SDA1`) | I2C data |
| `SCL` | Pin 5 (`GPIO 3 / SCL1`) | I2C clock |
| `CSB` *(6-pin boards)* | Pin 1 (`3.3V`) | Pull HIGH to enable I2C mode |
| `SDO` *(6-pin boards)* | Pin 6 (`GND`) or `3.3V` | `GND` = `0x76`, `3.3V` = `0x77` |

Verify I2C & camera on the Pi:
```bash
/usr/sbin/i2cdetect -y 1          # should show 76 or 77
rpicam-hello --list-cameras       # should list your CSI camera
```

> **Note:** BMP280 measures **temperature (`t_in`) and pressure (`pressure_hpa`) only** — no humidity. `rh_in`, `t_out`, and `rh_out` are stored as `NULL` so the schema stays 100% compatible with `report.py`.

---

## 2. State Machine Table

| From | Condition | To |
|---|---|---|
| `IDLE` | climate interval elapsed (30 s) | `CLIMATE` |
| `IDLE` | frame interval elapsed | `ACQUIRE` |
| `CLIMATE` | values stored | `IDLE` |
| `ACQUIRE` | image ok | `GATE` |
| `GATE` | motion or visit active | `CLASSIFY` |
| `GATE` | no motion (and no visit active) | `IDLE` |
| `CLASSIFY` | score computed | `DECIDE` |
| `DECIDE` | visit ended (`N` consecutive non-bird frames) | `STORE` |
| `DECIDE` | visit ongoing or no bird | `IDLE` |
| `STORE` | row written | `IDLE` |
| *any* | exception / sensor or storage error | `ERROR` |
| `ERROR` | retry time elapsed | `IDLE` |

* If the BMP280 fails during a visit, the error is logged to `errors`, the station transitions `ERROR → IDLE`, preserves the active visit, and keeps running.
* Every stage (`acquire`, `gate`, `classify`, `climate`, `store`) is timed in ms and aggregated every minute into `numbers`.

---

## 3. Database Schema (`data/station.db`)

| Table | One row per | Main columns |
|---|---|---|
| `runs` | program start | `id`, `started_at`, `mode`, `model_file`, `code_version`, `settings` |
| `visits` | visit | `id`, `run_id`, `start`, `end`, `frames`, `best_score`, `species`, `t_in`, `rh_in`, `t_out`, `rh_out`, `image`, `checked` |
| `climate` | 30 s | `id`, `run_id`, `timestamp`, `t_in`, `rh_in`, `t_out`, `rh_out`, `pressure_hpa` |
| `numbers` | minute | `frames`, `motion`, `classified`, `visits`, `errors`, avg/max ms per stage, `cpu_pct`, `soc_temp_c`, `throttled`, `free_mb` |
| `errors` | error | `id`, `run_id`, `time`, `state`, `message` |

---

## 4. Running on the Raspberry Pi

### Simulated Lab 1 run (before hardware is plugged in)
```bash
python3 station.py --mode simulated --sim-sensor --sim-camera --duration 15 --frame-interval 0.5 --climate-interval 5 --numbers-interval 10
```

### Real hardware + simulated classifier (Lab 1 default)
```bash
python3 station.py --mode simulated
```

### Real hardware + Edge Impulse `.eim` model
```bash
python3 station.py --mode real --model ~/model.eim
```

### Checking results & exporting CSVs
```bash
python3 report.py
python3 report.py --visits 10
python3 report.py --errors 10
sqlite3 -header -column data/station.db "SELECT * FROM visits ORDER BY id DESC LIMIT 5"
python3 report.py --export results
```

### Running tests
```bash
python3 -m unittest discover -s tests -v
```

### Capturing `no_bird` / `bird` images for Edge Impulse
```bash
python3 capture_dataset.py --label no_bird --run run1 --count 50 --interval 0.8
python3 capture_dataset.py --label no_bird --run run2 --count 50 --interval 0.8
python3 capture_dataset.py --label no_bird --run run3 --count 50 --interval 0.8
```
