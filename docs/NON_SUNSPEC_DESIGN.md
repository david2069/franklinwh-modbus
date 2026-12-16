# Non-SunSpec view in the CLI and TUI: design

Status: **released in 0.19.0.** G0 and G1 (gateway emulator, 2026-12-13) passed; G2 (aGate) not run yet. Refs #188, #193.

"Non-SunSpec" means the FranklinWH registers outside the SunSpec models: 15000–15043, 15500–15513, 16000–16002 and 17000–17099. FranklinWH does not document any of them. Everything here comes from measurement on one site with one aPower (V12R02B60D00 and V12R02B65D00). Every screen and every JSON document that shows these values says so.

This design covers:

1. the library calls (the API every UI uses)
2. the read and write order behind each user action
3. the CLI and TUI screens, mapped to those calls
4. how the bridges map their own UI onto the same calls
5. the screen captures that document it

---

## 1. Library API

The CLI, the TUI and the bridges all use these calls. None of them reads or writes the registers directly.

| Call | New? | Reads | Writes |
|---|---|---|---|
| `read_non_sunspec(include_other=False, include_unknown=False)` | new | M1 `Vr`; blocks listed in §2.1 | none |
| `dispatch_support(firmware=None)` | new | none (data only) | none |
| `non_sunspec_points()` | new | none (data only): every point of EXTENSION_REGISTRY and the 17000 map | none |
| `read_battery_dispatch_status()` | 0.16.0 | 17010–17014, 17022–17027 | none |
| `dispatch_source()` | 0.20.0 (#197) | M704 `WSetEna`, `WSetMod`, `WSet`, `WSetPct`; 17022–17027; 15016 | none |
| `send_command(cmd, backend='17000', target_soc=, duration_s=)` | 0.16.0 | 17022–17027 read-back; M704 `WSetEna` | 17022–17027; M704 `WSetEna = 0` |
| `send_command(BatteryCommand(0), backend='17000')` | 0.16.0 | 17022–17027 | release (§2.4) |
| `reset_control_state()` | 0.16.0 | M704, 17022–17027 | releases whichever backend is on |

`dispatch_source()` (#197) says which path is forcing the battery. During a 17000 dispatch M704 reads `WSetEna`, `WSetMod`, `WSet`, `WSetPct` = 0, 0, 0, 0 (one site, V12R02B65D00, 2026-12-14), so a check on M704 alone misses it. After the device timeout only 17022 returns to 0, so the 17000 path is keyed on 17022. If a path that reads off couldn't be read (V10 refuses the 17000 block), `kind` is `'unknown'`, never `None`. The library names no cause: 15016 is returned raw with its inferred status (6 = "Dispatch (inferred)"), and calling a dispatch VPP or another controller is the client's decision.

### 1.1 `read_non_sunspec()`

```python
{
  "documented_by_franklinwh": False,
  "note": "FranklinWH does not document these registers; values come from measurement on one site.",
  "firmware": "V12R02B65D00",          # M1 Vr, or None if not read
  "battery": [Point, ...],             # §1.2, always
  "dispatch": {...},                   # read_battery_dispatch_status() fields + "support" (§1.3)
  "other": [Point, ...],               # only with include_other=True
  "errors": {"17000": "exception 2"},  # one entry per block that failed; the other blocks still return
}
```

Each `Point` looks like this:

```python
{"addr": 17013, "name": "StorSoC", "label": "State of charge", "value": 55.3, "raw": 553,
 "units": "%", "status": "CONFIRMED", "symbol": None, "source": "17000"}
```

- `name` and `status` come from `EXTENSION_REGISTRY` (`measured` / `inferred` / `unknown`) or `registers/franklinwh_17000.json` (`TESTED` / `CONFIRMED` / `CONSISTENT` / `GUESS` / `UNKNOWN` / `ZERO`). They are passed through unchanged, so neither vocabulary is translated into the other.
- `symbol` is the enum text where the map has one (for example 17014 `DISCHARGING`).
- `source` is `extension` (EXTENSION_REGISTRY) or `17000` (the JSON map).

### 1.2 The `battery` group

| Key | Register | Label | Status today |
|---|---|---|---|
| aPower count | 15021 | aPower count | inferred |
| | 17001 | Storage unit count | GUESS |
| SoC | 15035 | State of charge (0.1 %) | measured |
| SoH | 15036 | State of health | inferred |
| Power | 17010 | Battery power (+ = discharging) | CONFIRMED |
| DC voltage | 17012 | Battery DC voltage | CONSISTENT |
| AC voltage | 17011 | aPower AC voltage | CONSISTENT |
| State | 17014 | Battery state | CONFIRMED |
| Operating status | 15016 | Operating status (6 = dispatch) | inferred |
| Energy rating | 17044 | Energy rating | CONSISTENT |
| Ratings | 15018 / 15019 | Max charge / discharge rating | measured |
| Reserve | 17065 / 16001 | Active reserve | CONSISTENT / measured |

Where two registers carry the same quantity, both are shown, side by side, without picking a winner.

### 1.3 Firmware support: report, don't gate

`dispatch_support(fw)` reports facts and makes no decision:

```python
{"tested": True,                 # fw has a disp_battery_dispatch observation in firmware_quirks.json
 "floor": "V12R02B60D00",        # lowest firmware in those observations
 "at_or_above_floor": True,      # V, R, B, D compared numerically in that order; None if fw unknown
 "observation": "charge and discharge applied"}
```

The owner's rule (recorded in david2069/franklinwh-direct-connect-bridge#1167, 2026-12-11) is that dispatch is offered on the floor firmware and every newer one. Each client applies that rule itself: the library only reports (owner, 2026-10-15). This library's own CLI and TUI apply the same rule, so that every UI behaves the same way.

---

## 2. Orchestration

Each call below is one TCP connection (#180). The CLI and TUI are Modbus clients like any other: before a live run, the one-client-per-aGate roll call applies.

### 2.1 Read: `--non-sunspec` and each TUI refresh while the panel is open

1. Read M1 `Vr` once per connection (firmware).
2. Read each block with `read_register_ranges()`, one block at a time, so a block the firmware refuses doesn't hide the others:
   - `extension` 15013–15021, 15035–15036 (battery); all of 15000–15043 when `include_other` is set
   - `155xx` 15500–15513 (`include_other` only)
   - `160xx` 16000–16002
   - `17000` 17000–17065, read in one request (battery, dispatch and other share this block)
3. Decode with `codec.decode()`, using the map's `type` and `sf`. Pad entries are never shown; `unknown`, `UNKNOWN` and `ZERO` points appear in `other` only with `include_unknown`.
4. Fill `dispatch` from the same 17000 read (no second read) and add `dispatch_support(Vr)`.

That comes to 3–4 requests with the defaults and 5–6 with `include_other`.

### 2.2 TUI refresh cycle

| TUI state | Reads per tick |
|---|---|
| Today (unchanged) | battery, grid, solar, control, native mode, nameplate |
| Non-SunSpec panel open (`x`) | + `read_non_sunspec()` |
| Panel closed, path = Non-SunSpec | + `read_battery_dispatch_status()`, so the header can show whether dispatch is active |
| Panel closed, backend = SunSpec | nothing extra |

### 2.3 Dispatch start (`c`, `d`, `m`, `M`, `+`, `-` with backend = 17000)

This is the library's existing order (docs/BATTERY_DISPATCH_17000.md). The UI adds nothing to it:

1. If M704 `WSetEna = 1`, write `WSetEna = 0` (one backend at a time).
2. FC16: 17025–17026 = timeout (`--duration`, default 600 s).
3. 17027 = target SoC × 10.
4. 17024 = watts.
5. 17023 = mode (1 charge, 2 discharge).
6. 17022 = 1.
7. Read back 17022–17027. If any value differs, release (§2.4) and return False with the mismatch.

`+` and `-` resend the whole sequence with ±100 W, keeping the target SoC and restarting the timeout. If the result reaches 0 W, they release instead.

### 2.4 Release (`s` or `r` with backend = 17000, or 0 W)

17022 = 0 first, then 17023 = 0, 17024 = 0, 17025–17026 = 0xFFFFFFFF, 17027 = 200 (the at-rest values).

### 2.5 Switching backend (`b`)

- `b` writes nothing. It only changes which backend the next command uses.
- `b` is refused while a command is active on either backend, with the message "Release first (r)". That way no write ever happens as a side effect of pressing `b`.
- `b` is refused when `at_or_above_floor` isn't True, and the panel says why ("17000 dispatch: firmware below V12R02B60D00" or "firmware not read yet").

### 2.6 Failure handling

| Failure | What the user sees |
|---|---|
| A block read fails | That block's rows show `—` and the panel footer gives the block and the error. The other blocks still show. |
| A dispatch write is refused | The console shows the library's message and the exception code. The library has already released. |
| Read-back mismatch | The console shows expected vs read values. The library has already released. |
| Device timeout expires | The aGate clears 17022 only and keeps the other values (#159). The panel shows `Enabled: no`, with the stale values marked "left from last dispatch". |

---

## 3. Screens

The values below are examples. The address is the documentation IP 192.0.2.110.

### 3.1 CLI: `--non-sunspec`

```
$ franklinwh-modbus -i 192.0.2.110 --non-sunspec      # or --ns
Non-SunSpec registers (FranklinWH does not document these; measured on one site)
Firmware V12R02B65D00

Battery
  aPower count           1          15021 inferred   17001 GUESS
  State of charge        55.3 %     15035 measured
  State of health        100.0 %    15036 inferred
  Battery power          -998 W     17010 CONFIRMED  (+ = discharging)
  DC voltage             52.4 V     17012 CONSISTENT
  AC voltage             240.1 V    17011 CONSISTENT
  Battery state          CHARGING   17014 CONFIRMED
  Operating status       Dispatch   15016 inferred
  Energy rating          13600 Wh   17044 CONSISTENT
  Max charge/discharge   5000/5000 W  15018/15019 measured
  Active reserve         20 %       17065 CONSISTENT  16001 measured

Battery dispatch (17022-17027)
  Firmware               tested (floor V12R02B60D00)
  Enabled                yes
  Mode / power           Charge, 1000 W
  Target SoC             95 %
  Timeout                1800 s
```

- `--detail` adds an **Other** section listing every remaining point, with unknown and zero points included.
- `--json` prints the §1.1 document and nothing else.
- Exit code 0 when every block was read, and 1 when any block failed (the JSON still prints).

Dispatch control stays as it is: `--backend 17000 --charge W --target-soc N --duration S`.

### 3.2 TUI: `--monitor`

The header's right side shows the control path and who has control (`SunSpec · Local`, `Non-SunSpec · Dispatch ACTIVE (r)`), and `x` swaps the right column (Solar and Lifetime) for the Non-SunSpec panel:

```
┌ 13-Dec-26 09:30 | FranklinWH Monitor - 192.0.2.110:502 | Refresh: 5s | [LIVE]   Non-SunSpec · Dispatch ACTIVE (r) ┐
│ Power flow ...                          │ Non-SunSpec (not documented by FranklinWH)       │
│ SoC bar ...                             │ Battery   1 aPower · 55.3 % · SoH 100 %          │
│ DC power ...                            │           -998 W CHARGING · 52.4 V DC            │
│ AC power ...                            │           reserve 20 % · status Dispatch         │
│                                         │ Dispatch  ENABLED · Charge 1000 W → 95 %         │
│                                         │           timeout 1800 s · firmware tested       │
│ Console: Command Sent (17000): charge 1000 W to 95 %                                        │
└ [c]=charge [d]=discharge [s]=standby(0W) [r]=release [q]=quit [b]=path [g]=target SoC [x]=non-SunSpec ┘
```

| Key | Path = SunSpec | Path = Non-SunSpec (17000) |
|---|---|---|
| `c` / `d` | M704, as today | dispatch: prompt for W, then §2.3 |
| `m` / `M` | M704 at the rated max | dispatch at the rated max (15018 / 15019) |
| `s` | M704 0 W | release (§2.4) |
| `+` / `-` | M704 ±100 W | dispatch ±100 W (§2.3) |
| `r` | `reset_control_state()` | `reset_control_state()` |
| `g` | not used | prompt for the target SoC (default 100 % charge, library default for discharge) |
| `b` | switch to 17000 (§2.5) | switch to SunSpec (§2.5) |
| `x` | toggle the panel | toggle the panel |

On firmware below the floor, or before the firmware has been read, the 17000 column is unavailable: `b` is refused with the reason, and the panel shows Battery only.

---

## 3a. Switch and key map

`--non-sunspec` is a read-only report; it bypasses nothing. The control path is chosen only by `--backend`: `sunspec` (the default, Model 704) or `17000` (the Non-SunSpec battery dispatch). In the TUI, `b` plays the same role. Paths: **SunSpec** = SunSpec models only; **Non-SunSpec** = registers 15000–17099 only; **Both** = some of each.

### CLI

| Switch | Path | Reads | Writes |
|---|---|---|---|
| `--non-sunspec`, `--ns` (new) | Non-SunSpec | 15013–15021, 15035–15036, 16000–16002, 17000–17065; every other point with `--detail` | none |
| `--dispatch-status` | Non-SunSpec | 17010–17014, 17022–17027 | none |
| `--status` | Both | M701, M704, M713, M714, M715, M502; 15500, 15507–15509, 16001 | none |
| `--healthcheck` | Both | M704, M701, M713, M714; 15507–15509, 16001 | none |
| `--check-alarms` | SunSpec | M701, M713, M714, M502 | none |
| `--charge`, `--discharge`, `--standby`, `--max-charge`, `--max-discharge` | SunSpec (default `--backend sunspec`) | M704, M714 | M704 WSet / WSetPct / WSetEna; releases 17000 dispatch first if it is on |
| the same with `--backend 17000` | Non-SunSpec | 17022–17027 read-back; M704 WSetEna | M704 WSetEna = 0 if on; 17022–17027 |
| `--target-soc` | 17000: 17027 | — | part of the dispatch write |
| `--duration` | 17000: device timeout 17025–17026; SunSpec: software timer | — | part of the dispatch write (17000 only) |
| `--stop` | Both | M704, 17022–17027 | releases M704 and, if on, 17000 dispatch |
| `--clear-alarms` | SunSpec | — | M715 AlarmReset (1094) |
| `--vmode`, `--loop`, `--revert`, `--target-soc-auto` | SunSpec | as `--charge` | M704; refused with `--backend 17000` |
| `--mode`, `--self-reserve`, `--tou-reserve`, `--test-extension-write` | Non-SunSpec | 15507–15509 read-back | 15507–15509; accepted but not applied on tested firmware (unchanged) |
| `--monitor` | see TUI | | |

### TUI

| Key or event | Path | Reads | Writes |
|---|---|---|---|
| Every refresh | Both | as `--status` | none |
| Every refresh, panel open (`x`) | adds Non-SunSpec | as `--non-sunspec` | none |
| Every refresh, panel closed, path Non-SunSpec | adds Non-SunSpec | 17010–17014, 17022–17027 | none |
| `c` `d` `s` `m` `M` `+` `-`, path SunSpec | SunSpec | M704, M714 | M704 |
| the same keys, path Non-SunSpec | Non-SunSpec | 17022–17027 read-back | 17022–17027 (M704 WSetEna = 0 if on) |
| `r` | Both | M704, 17022–17027 | releases whichever is on |
| `b` | — | — | none: picks the path for the next command |
| `g` | — | — | none: sets the target SoC for the next 17000 command |
| `x` | — | — | none: shows or hides the panel |
| `o` `v` `t` (existing, disabled since 0.9.6, #73) | Non-SunSpec | 15507–15509 | 15507–15509 (unchanged) |

---

## 4. Bridges

Each bridge designs its own HTTP endpoints and UI. This table only says which library call backs each part of their UI, so every UI shows the same data.

| Bridge UI (as recorded in that repo) | Library call |
|---|---|
| DC bridge, Control › Modbus › **Extensions** section (#1167): shown or hidden | `dispatch_support(Vr)["at_or_above_floor"]` |
| DC bridge, same section: Charge / Discharge / Standby | `send_command(..., backend='17000', target_soc=, duration_s=)` |
| DC bridge, same section: status | `read_battery_dispatch_status()` or `read_non_sunspec()["dispatch"]` |
| Any bridge: Force shown for either path (M704 or 17000) | `dispatch_source()["kind"]`: `'sunspec'`, `'17000'`, `'both'`, `None` or `'unknown'` |
| Any bridge: battery metrics or count card, Explorer | `read_non_sunspec()["battery"]` (and `["other"]` for Explorer) |

`dispatch_support()` and `read_non_sunspec()` are new, so a bridge needs the release that includes them (0.19.0). `dispatch_source()` needs 0.20.0. Everything else is in 0.16.0 and later.

---

## 5. Screen captures

Captures go in `docs/images/non-sunspec/`. They are made from the gateway emulator (G1), except where a capture needs real hardware. Each one uses the documentation IP and shows no serial numbers or site data.

| File | Shows | Source |
|---|---|---|
| `cli-non-sunspec.png` | §3.1 default output | G1 ✓ |
| `cli-non-sunspec-detail.png` | `--detail`, with the Other section | G1 ✓ |
| `tui-panel-idle.png` | Panel open, SunSpec path, no dispatch | G1 ✓ |
| `tui-backend-17000.png` | Header showing `Non-SunSpec` after `b` | G1 ✓ |
| `tui-dispatch-charge.png` | Charge 1000 W → 95 %, battery responding | G2 ✓ (the emulator stores writes the aGate would drop; see #1167) |
| `tui-backend-refused.png` | `b` refused on firmware below the floor | G1 ✓ (V10 profile) |
| `tui-release.png` | After `r`: Enabled no, at-rest values | G2 ✓ |

✓ = captured: the gateway emulator from its `main` (e4164f3), with franklinwh-modbus 0.19.0 from PyPI. The serial in the TUI header is the emulator's made-up one.

G2 ✓ = captured on the reference aGate (V12R02B65D00) on 2026-12-16, with franklinwh-modbus 0.20.1 from PyPI: a 17000 charge of 1000 W to 95 % for about 70 s, then `r`. The battery read −1000 W within 11 s. The serial is masked and the IP is not shown; the power and SoC values are the site's own at the time.

![--ns](images/non-sunspec/cli-non-sunspec.png)

![--ns --detail](images/non-sunspec/cli-non-sunspec-detail.png)

![TUI panel](images/non-sunspec/tui-panel-idle.png)

![TUI 17000 path](images/non-sunspec/tui-backend-17000.png)

![TUI b refused on V10](images/non-sunspec/tui-backend-refused.png)

![TUI 17000 charge on the aGate](images/non-sunspec/tui-dispatch-charge.png)

![TUI after r on the aGate](images/non-sunspec/tui-release.png)

Logs from each capture run are saved in `tests/results/`.

---

## 6. Tests and gates

- **G0:** unit tests. Decoding every map type, one failed block not hiding the others, `dispatch_support()` firmware ordering, the CLI text and JSON output, and every TUI key in both backends, including `b` being refused while a command is active.
- **G1:** gateway emulator, V12 and V10 profiles, every capture marked G1.
- **G2:** reference aGate, after a roll call and the owner's go. Charge, discharge, `+`/`-`, release, timeout expiry, and the G2 captures.

## 7. Out of scope

- No change to the dispatch write order or the release values (0.16.0 behaviour).
- No new write to any 15000, 15500 or 16000 register.
- docs/TUI_MONITOR_GUIDE.md says the TUI uses Textual, but it uses Rich. That gets fixed separately.
- A one-switch alternative (`--ns` with a command routes it through 17000, plus a `FRANKLINWH_NS` environment default) was discussed on 2026-12-13 and set aside; this design keeps `--backend`. `--ns` is only the short form of `--non-sunspec`.
