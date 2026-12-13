# Firmware Quirks Record

`src/franklinwh_modbus/firmware_quirks.json` records how each aGate model and firmware (M1 `Md` and `Vr`) behaves over Modbus, across firmware and library releases ([#91](https://github.com/david2069/franklinwh-modbus/issues/91)). It ships with the package. Nothing is fetched at runtime.

## Layout

- **Behaviours** are keyed by a stable id (for example `m704_wset_sign`). An id is never reused or renamed.
- Each behaviour has:
  - `point`: the register or point, with raw type and scale where they matter;
  - `description`;
  - `our_assessment`, with its `basis`;
  - `vendor_position`;
  - `library_handling`, keyed by repo. Each repo adds its own text by PR to this repo.
  - Behaviours that a read can tell apart also have `detectable_by_read`.
  - Extension register behaviours (`ext_…`) have `mapped`: `true` when [FranklinWH Extension Registers](FRANKLINWH_MODBUS_EXTENSIONS.md) gives the register a meaning backed by a measurement or the PICS SPAN tab; `false` when the meaning is a candidate or unknown. Every register 15000–15043 has its own entry (#132), so an emulator can reproduce the raw values per firmware.
- Each behaviour lists **observations**, one per model and firmware. Each observation gives the value, `status`, `date`, `site_count` and full `refs`. A firmware change adds an observation; old ones stay.
- **Model** (#194): an observation's `model` is the M1 `Md` it was measured on. An observation without one was made on the file's `default_model`, "aGate X" (the `Md` measured on V10R01B04D00 and V12R02B60D00). `Mn` is not part of the key: it changed between V10 ("FranklinWH Technologies Co., Ltd") and V12 ("FranklinWH").

## Rules

- **Status.** The status is one of `documented`, `measured`, `reported`, `inferred` or `speculation`. Code and emulator profiles act only on `documented` or `measured`.
- **Unknown firmware or model.** It is unknown, not "no quirks": `quirks_for()` returns `None`.
- **Public facts only.** Every observation cites a public issue (`david2069/<repo>#N`) or a doc in this repo. Nothing comes from `private/` or `tests/results/`, and no site identifiers are included.
- **Updates.** Changes come only by PR to this repo, after the measurement is on a public issue. A message relayed between sessions is not a source.
- **No writability claims.** FranklinWH has not documented any extension register as writable. The file records only what writes did.

## Use

```python
from franklinwh_modbus.firmware_quirks import quirks_for

q = quirks_for("V12R02B60D00", actionable_only=True)
q["m704_wset_sign"][0]["value"]     # 'positive = discharge'
# each behaviour maps to a list: every observation for that firmware
quirks_for("V99R00B00D00")          # None: unknown firmware
quirks_for("V12R02B60D00", model="aGate X")   # only observations made on that model
```

### Which charge path does the record support?

`charge_paths(firmware, model=None)` (#194) reports, for each way to charge the battery, what the record says. It reports and never decides: the client picks the path.

```python
from franklinwh_modbus.firmware_quirks import charge_paths

c = charge_paths("V12R02B65D00", "aGate X")
c["m704"]["available"]       # False: a negative WSet is refused with exception 3 (measured)
c["17000"]["tested"]         # True: the 17022-17027 dispatch was measured on this firmware
charge_paths("V10R01B04D00")["m704"]["available"]   # None: no observation, untested
```

- `m704`: charging through SunSpec Model 704, a negative `WSet` (behaviour `m704_wset_negative_refused`). `available` is `False` when the record says the aGate refuses it, `True` when it was accepted, and `None` when this firmware has no `measured` or `documented` observation. `None` means untested, not unsupported. The observation's value, status, date and refs come with it.
- `17000`: `dispatch_support()`, the battery dispatch through registers 17022–17027, which FranklinWH does not document.

On a connected controller, `ctrl.charge_paths()` and `ctrl.dispatch_support()` use the scanned M1 `Vr` and `Md`.

The controller doesn't act on this file itself.
