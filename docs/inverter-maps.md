# Inverter register maps

An inverter map tells the [Barnex](https://barnex.io) controller which Modbus
registers hold grid, PV, load and battery readings on a given inverter. One
JSON file per inverter family; adding a brand is a new file, not a firmware
release.

Files live in [`maps/`](../maps) and are listed in [`index.json`](../index.json)
(see [index format](#indexjson)).

## Safety boundary

**An inverter map only reads telemetry.** It cannot change load thresholds,
import limits or breaker protection, and the firmware never sends a Modbus
write (function codes 6 and 16) from a map. Entries marked `"access": "write"`
are parsed and kept so the file round-trips, but never sent to the inverter.
A wrong map can make the controller read garbage, which the
[fail-safe](#fail-safe) catches, but it cannot switch anything on.

That is why inverter maps are not signed and charger maps with commands are
(see [charger-maps.md](charger-maps.md#signing)).

## Example

```json
{
  "brand": "growatt",
  "model": "SPH-6000",
  "protocol_version": "RTU_II",
  "created_at": "2026-08-04T12:00:00Z",
  "transport": { "type": "tcp", "port": 502, "slave_id": 1, "byte_order": "big_endian" },
  "register_map": [
    { "name": "pv_power",    "address": 3007, "function_code": 4, "data_type": "uint32", "scale": 0.1, "unit": "W", "access": "read" },
    { "name": "battery_soc", "address": 3171, "function_code": 4, "data_type": "uint16", "scale": 1,   "unit": "%", "access": "read" }
  ]
}
```

## Top-level fields

| field | required | notes |
|---|---|---|
| `brand` | yes | up to 19 characters, shown in the UI |
| `model` | yes | up to 27 characters |
| `protocol_version` | no | free text, up to 19 characters, e.g. `RTU_II` |
| `created_at` | no | ISO 8601 author timestamp; must parse if present |
| `checksum` | no | content hash, see [Checksum](#checksum) |
| `phases` | no | `1` or `3`. A Deye whose device-type register (holding 0) says three-phase is only polled through a map that declares `"phases": 3`; the firmware ships the two Deye three-phase maps built in and applies them by device type |
| `transport` | yes | see below |
| `register_map` | yes | 1 to 48 entries, at least one readable |

## `transport`

| field | default | notes |
|---|---|---|
| `type` (alias `modbus_type`) | `tcp` | `tcp` or `rtu` |
| `port` (alias `default_port`) | `502` | TCP only, 1–65535. A port the installer saved during discovery wins |
| `slave_id` | `1` | 1–247 |
| `byte_order` | `big_endian` | `big_endian` (ABCD), `little_endian` (DCBA), `big_endian_word_swap` (CDAB), `little_endian_word_swap` (BADC) |
| `baud` | `9600` | RTU only, 1200–921600 |
| `serial_config` | `8N1` | RTU only: `8N1`, `8N2`, `8E1`, `8O1`, `7E1` |
| `merge_gap` | `24` | 0–48. How many unused registers the reader may read to merge two entries into one request. Raise it only for inverters that tolerate reading holes (Deye three-phase maps use 40) |
| `min_gap_ms` | `150` | 0–2000. Pause before every request after the first one in a poll. Solis loggers need 350 (their protocol asks for more than 300 ms between queries) |
| `timeout_ms` | `1000` | 500–5000. How long one plain Modbus TCP request waits for its reply. The Solis S2-WL-ST stick needs 3000: it answers data reads in more than a second. Readers that predate this field reject a map that sets it (checksum mismatch) |
| `alive_register` | none | 0–65535. Read first in every poll (one register, function code `alive_fc`). A read of `0` means the logger serves a blank register image after a reboot, so the whole poll is skipped and held values stay as they were |
| `alive_fc` | `4` | `3` or `4`, function code for `alive_register` |

## `register_map` entries

| field | required | notes |
|---|---|---|
| `name` | yes | unique, up to 39 characters. A [canonical name](#canonical-names) feeds the control logic |
| `address` | yes | 0–65535, **0-based wire address** |
| `function_code` | yes | 3 or 4 for readable entries (6/16 are kept but never sent) |
| `data_type` | yes | `uint16`/`u16`, `int16`/`i16`/`s16`, `uint32`/`u32`, `int32`/`i32`/`s32`, `float`/`float32`/`f32` (IEEE-754, two registers) |
| `scale` | no (1) | non-zero finite multiplier, applied before `scale_register` |
| `unit` | no | `W`/`kW`, `Wh`/`kWh`/`MWh`, `V`/`mV`/`kV`, `Hz`, `%`; converted to the canonical unit |
| `access` | no (`read`) | `read`, `write`, `read_write` |
| `byte_order` | no | per-entry override of the transport default (32-bit types) |
| `slave_id` | no | per-entry override, for several devices on one RS485 bus |
| `min_refresh_s` | no (0) | 0–3600, see [Slow registers](#slow-registers) |
| `bit` | no | 0–15, 16-bit types only, not with `scale_register`. The value becomes that single bit (0/1) |
| `scale_register` | no | address of a SunSpec-style scale factor, see [Dynamic scale factor](#dynamic-scale-factor) |
| `sign_register` | no | address of a direction word that gives the value its sign, see [Sign and validity from another register](#sign-and-validity-from-another-register). Not with `bit` |
| `sign_negative_when` | no (1) | raw direction value that makes the value negative; must differ from `sign_positive_when` |
| `sign_positive_when` | no (0) | raw direction value that keeps the value positive. Any other raw value (including `0xFFFF`) means no data |
| `valid_register` | no | address of a validity word, see the same section |
| `valid_min` | no (1) | raw minimum of `valid_register`; below it, or at `0xFFFF`, the value is not used |

### Canonical names

Entries with these names drive the controller exactly like its built-in Deye
reader does:

`grid_power` (W, **+import / −export**) · `pv_power` · `pv1_power` ·
`pv2_power` · `load_power` · `backup_load_power` (backup/EPS port, W; added to
`load_power`) · `battery_power` (W, **+charging / −discharging**) ·
`battery_soc` (%) · `grid_voltage` · `load_voltage` · `grid_frequency` ·
`today_pv_energy` · `total_pv_energy` · `today_import_energy` ·
`today_export_energy` · `total_import_energy` · `total_export_energy` ·
`today_load_energy` · `total_load_energy` · `today_battery_charge_energy` ·
`today_battery_discharge_energy` · `total_battery_charge_energy` ·
`total_battery_discharge_energy` · `grid_relay` (1 = on grid) ·
`grid_fault` (1 = **not** on grid, inverted polarity)

Per-phase names, for three-phase maps (`"phases": 3`): `grid_power_l1` ·
`grid_power_l2` · `grid_power_l3` (W, **+import / −export**, like
`grid_power`) · `grid_voltage_l2` · `grid_voltage_l3` (L1 is `grid_voltage`) ·
`ct_int_current_l1..l3` · `ct_ext_current_l1..l3` (A, signed) ·
`inverter_power_l1..l3` (W). With all three phase powers and all three
voltages the controller protects each phase of the main breaker separately.
Without them it only sees the net sum of the phases, so export on one phase
can hide an overload on another. The currents are optional; without them the
phase current is P / U.

Per-string and temperature names (shown to the user, never used for control):

- `pv1_voltage` … `pv6_voltage` — PV string input voltage, V (`mV`/`kV`
  converted), 0–1500 V.
- `pv1_current` … `pv6_current` — PV string input current, A (`mA`
  converted), 0–100 A.
- `inverter_temp` — the inverter temperature to show, °C (no unit
  conversion; use `scale` so the value is already in °C).
- `inverter_temp_dc` — DC-side (or transformer) temperature, °C.
- `inverter_temp_ac` — AC-side (or heatsink) temperature, °C.
- `battery_voltage` — battery bank voltage as the inverter reports it, V
  (`mV`/`kV` converted), above 0 and up to 1000 V; 0 means "not reported".
- `battery_temp` — battery temperature, °C, −40…90 °C.
- `generator_power` — power from the generator port, W, zero or positive. It is
  read only while `grid_power` fails its `valid_register` check (the grid meter
  shows no voltage). From 50 W up the device treats the site as off grid, running
  on a generator, and keeps the rest of the readings.
- `today_generator_energy` — generator energy today, kWh.

A value outside these ranges (inverter temperatures: −40…150 °C) is treated as no data.
Firmware that predates a name ignores that entry.

Aliases: `grid_active_power`, `meter_power`, `pv_total_power`, `solar_power`,
`consumption_power`, `soc`, `grid_freq`, `grid_connected`, `grid_failure`.

- `pv_power` is computed from `pv1_power + pv2_power` when only the strings
  are listed.
- If both `grid_relay`/`grid_connected` and `grid_fault` are present, the
  first two win.
- Other names are read and validated but not used yet, so a richer map does
  not break on older firmware.

### Sign convention (mandatory)

`grid_power`: positive = importing, negative = exporting.
`battery_power`: positive = charging, negative = discharging.
If the inverter's register uses the opposite polarity, flip it with a negative
`scale` (e.g. `-1` or `-0.1`). Write the source's original convention in the
index `notes`.

### Sign and validity from another register

Some inverters (Solis) publish a magnitude in one register and put the sign in
a separate 0/1 direction register, or publish a value that only means something
while a status register is above a threshold.

- `sign_register`: the value becomes `|decoded|`, negated when the raw
  direction word equals `sign_negative_when`, kept positive when it equals
  `sign_positive_when`. Any other word means "no data" and the field is not
  updated for that poll.
- `valid_register` + `valid_min`: the value is used only when the raw word is
  not `0xFFFF` and is at least `valid_min` (raw units). For `grid_power` a
  failed gate marks the grid reading invalid instead of reporting 0 W.

The referenced register must fit with the entry in one 64-register request
(together with `scale_register`, if any), and may not lie inside the entry's own
address range. Example: Solis `battery_power` at 33149 with
`"sign_register": 33135` (0 = charging, 1 = discharging).

## Slow registers

`min_refresh_s` means "do not re-read this entry until N seconds have passed
since the last good read; keep the last value until then". It is wall-clock
time, not a poll count. Use it for energy counters (`300` is typical) so the
fast power/SOC registers fit into one request every poll. A held value is
never replaced with zero.

## Dynamic scale factor

SunSpec devices (SolarEdge, Fronius "int+SF", SMA SunSpec) store a raw integer
plus a separate int16 scale-factor register: `value = raw × 10^sf`. Point the
value entry at it:

```json
{ "name": "pv_power", "address": 40100, "function_code": 3,
  "data_type": "int16", "scale_register": 40095, "unit": "W", "access": "read" }
```

`value = raw × scale × 10^sf × unit factor`. Several entries may share one
`scale_register`.

The value and its scale factor are always read in the same request, so they
must be within **64 registers** of each other. A map that breaks this is
rejected when loaded (and by `tools/update_index.py`).

### "Not implemented" sentinels

These raw values mean "no data"; the entry keeps its previous value instead
of publishing a fake zero:

| type | sentinel |
|---|---|
| `uint16` | `0xFFFF` |
| `int16` | `0x8000` |
| `uint32` | `0xFFFFFFFF` |
| `int32` | `0x80000000` |
| `float32` | NaN / Inf |
| scale factor | `0x8000` |

## Checksum

Optional. A SHA-256 over the *meaning* of the register table, so
re-indenting or reordering keys does not break it:

```
sha256( "name:address:function_code:data_type:scale;" per entry, in file order,
        + "b<bit>;" right after an entry that has "bit",
        + "s<addr>,<neg>,<pos>;" for "sign_register", "v<addr>,<min>;" for
          "valid_register", then once at the end "g<ms>;" when
          transport.min_gap_ms is not 150, "t<ms>;" when
          transport.timeout_ms is not 1000 and "a<fc>@<addr>;" when
          transport.alive_register is set )
```

`scale` is formatted as `%.6f`; `data_type` uses the canonical spelling
(`uint16`, `int16`, `uint32`, `int32`, `float`). A prefix of 8+ hex characters
is accepted.

```bash
python3 tools/inverter_map_checksum.py maps/your_map.json          # print
python3 tools/inverter_map_checksum.py --write maps/your_map.json  # write into file
```

This is separate from the index `sha256`, which hashes the exact file bytes.

## `index.json`

```json
{
  "schema_version": 1,
  "updated_at": "2026-09-22T13:00:00Z",
  "maps": [
    {
      "vendor": "Deye",
      "file": "maps/deye_hybrid_native_equivalent.json",
      "label": "Deye Hybrid — native-equivalent (matches built-in reader)",
      "status": "verified",
      "source": ["https://github.com/<owner>/<repo>/blob/<commit-sha>/<path>"],
      "models": ["SUN-*K-SG0*LP1"],
      "notes": "caveats, required inverter settings, known gaps",
      "sha256": "<sha256 of the file bytes>"
    }
  ]
}
```

| field | notes |
|---|---|
| `vendor` | matched case-insensitively against the vendor the controller detects over Modbus. Several entries may share a vendor; the installer then picks one |
| `file` | path from the repo root |
| `label` | shown as-is in the picker |
| `status` | `verified` (checked on real hardware) or `unverified` (badged in the UI) |
| `source` | upstream register tables, each **pinned to a commit SHA** |
| `models` | optional list of models the map covers |
| `match` | optional list of patterns for the model name the controller reads from the inverter (`*` = any run of characters, case-insensitive, whole name). Needed when several entries share a `vendor`: the entry whose pattern matches is applied without asking |
| `notes` | optional; keep short, the device downloads the whole index |
| `sha256` | lowercase hex SHA-256 of the file bytes; `tools/update_index.py` fills it in |
| `protocol_version` | copy of the map file's `protocol_version`, so a device can match its installed map to this entry; generated by `tools/update_index.py`, never hand-edited, unique across entries |

Unknown keys are ignored, so new informational fields do not need a firmware
update.

## How the controller uses a map

1. **Auto-fetch.** When an installer saves an inverter with a detected vendor
   and no map is active, the controller downloads `index.json`, matches
   `vendor`, downloads the file, checks it against the index `sha256` and
   applies it. If several maps match the vendor, the one whose `match`
   pattern fits the detected model is applied; when none or more than one
   fits, the installer picks. If no map matches the vendor, it offers the
   whole catalogue.
2. **Manual.** A map can also be uploaded locally from the installer page or
   pushed from the Barnex cloud. Same validation, same error messages.
3. **Validation errors** name the field and the reason, e.g.
   `register_map[3].scale: must be a non-zero finite number`. A rejected map
   never replaces the running one.

### Fail-safe

- The previous map is kept. Five failed polls in a row after a new map
  arrives roll back to it automatically (at most once per boot, and never
  across brands).
- A map restored from flash at boot is never rolled back automatically, so a
  Wi-Fi outage does not change configuration.
- Configuration errors (bad JSON, bad field) and read errors (timeout, CRC,
  Modbus exception) are counted separately: one is a file problem, the other
  is wiring or network.

## Vendor notes

### SunSpec in general

- Look for the `"SunS"` marker (`0x53756e53`) at base **40000**, and also try
  **0** and **50000**.
- Models form a chain: `(model_id, length)` header, data, next header, ending
  with `0xFFFF`. "Model 103" has no fixed address; it depends on what comes
  before it.
- Maps here use **fixed addresses** (no chain walking on the device), so
  state the base address the map assumes in the index `notes`.
- **0- vs 1-based:** SunSpec documents registers 1-based ("40001" is the first
  holding register); `address` here is the 0-based wire address. This
  off-by-one is the most common SunSpec bug.

### SolarEdge

- Inverter telemetry: SunSpec models 101/102/103 (int+SF).
- The meter (model 203) is on its **own unit id** (1, 2 or 3); use
  `slave_id` to target it.
- Battery and detailed meter data are in the proprietary range from
  `0xE100` (57600): plain `float32`, no scale factor. Source those addresses
  from a document that covers them; do not extrapolate.

### Fronius

- The installer chooses "SunSpec Model Type" in the inverter: **int+SF**
  (models 101/103/160/124) or **float** (111/113). A map for one setting
  misreads the other, so ship both variants and name the required setting in
  `notes`.
- The Smart Meter is a separate device, usually **unit id 240**.

### SMA

- Prefer the **native** profile: unit id 3, registers 30xxx, fixed scale,
  `int32`/`uint32`. Its "not available" values match the sentinels above.
- Fall back to SunSpec int+SF (unit id 126) only when the native profile is
  not documented for that model.

### FoxESS

- Modbus TCP on **port 502, unit id 247**, holding registers (function
  code 3). The H3-Pro and H3-Smart share one register layout (39xxx/38xxx);
  the older H3-x.x-E (31xxx) is a different layout and has no map here.
- Port 502 on the inverter's own network connection is open only when its
  communication module runs a Modbus TCP server (WL-H3-G2 / Smart logger).
  Older H3-Pro units answer only on RS485. Probe first:
  `nc -zv <inverter-ip> 502`. If it is closed, put an RS485-to-Ethernet
  gateway in Modbus TCP mode on the EMS RS485 pins (17 = A, 18 = B of the
  20-pin COM connector); the same map then works through the gateway's IP.
- 32-bit values are high word first (`big_endian`). Some community sources
  list the two addresses low word first; the map uses the lower address.
- H3-Pro energy counters changed scale at Manager firmware 1.22 (0.1 → 0.01
  kWh). The map targets 1.22 and newer.
- The off-grid flag is bit 0 of 39065 on the H3-Pro and of 39066 on the
  H3-Smart; that is the only difference between the two maps apart from the
  number of PV strings.
- Per-phase meter power is 38816 / 38818 / 38820 (R / S / T, int32, 0.1 W,
  positive = feed-in, so the maps use `scale -0.1`); grid voltage is
  39123..39125. The maps do not list `inverter_power_l1..l3`
  (39248 / 39250 / 39252): reading them would merge a request across
  39239..39247, which no source documents.
- The model name is ASCII in holding 30000..30007; the index `match`
  patterns are compared with it.

### Solis

- `solis_hybrid_tcp.json` reads S6-EH1P and RHI-1P hybrids through the S2-WL-ST
  Wi-Fi stick: Modbus TCP, port 502, unit id 1. The stick is polled by one
  client at a time. The S3-WIFI-ST stick has no local access. The older
  `solis_hybrid.json` is the RS485 (RTU) variant.
- The protocol asks for more than 300 ms between queries, so the map sets
  `min_gap_ms` 350. After a reboot the stick can serve zeros for minutes;
  `alive_register` 35000 (inverter type, never 0 on a live unit) skips those
  polls.
- `battery_power` (33149) is a magnitude; 33135 gives the direction (0 =
  charging, 1 = discharging).
- `grid_power` (33263) comes from the external meter or CT and is only valid
  with one installed; `valid_register` 33251 (meter voltage) gates it.
- On the S6, 33147 is the grid-side load only. The backup-port load is 33148
  (`backup_load_power`) and the controller adds the two.

## Related

- [Charger maps](charger-maps.md)
- [Contributing](../README.md#contributing)
- Supported hardware: [barnex.io/en/compatibility](https://barnex.io/en/compatibility)
