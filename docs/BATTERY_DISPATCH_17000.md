# Battery dispatch through registers 17022–17027

!!! warning "Undocumented by FranklinWH"
    FranklinWH does not document these registers. Charge and discharge work on firmware **V12R02B60D00** and **V12R02B65D00**, tested on one site (one aPower). Not tested: other firmware, more than one aPower.

!!! danger "Turn off Smart Energy Dispatch first"
    FranklinWH's **Smart Energy Dispatch** ("Energy Optimiser" in the app) is not reported as a mode over Modbus: 15507 reads Self-Consumption. Its reserve is visible (16001), and the library applies it, but nothing tells the library that FranklinWH's own dispatch plan is running. Check the mode in the app before dispatching: if it's on, a 17000 command overrides FranklinWH's plan (#164). Also check the app's grid-charge setting: one 17000 grid charge on V12R02B65D00 ran with grid charging set to "not allowed" and ended in an aGate reboot, cause not established. A retest on 2026-12-04, with grid charging allowed, ran charge (1000 and 3000 W) and discharge (2000 W) with no reboot.

## Why it exists

On V12R02B60D00 and V12R02B65D00 the aGate refuses SunSpec Model 704 **charge** commands (exception 3, #92; one test write on V12R02B65D00). On those firmware versions, registers 17022–17027 are the only charge path found so far. On V12R02B60D00 they charged at 1000–5000 W (from the grid too, with no PV) and discharged at 5000 W, and the battery stopped at the target SoC every time. On V12R02B65D00 (2026-12-04) they charged at 1000 and 3000 W and discharged at 2000 W, each within a few W of the setpoint.

## How to use it

It is off unless you ask for it. The default backend stays Model 704.

```python
from franklinwh_modbus import FranklinWHController, BatteryCommand

ctrl = FranklinWHController(ip_address="192.0.2.110")
ctrl.connect()

# Charge at 1000 W until 95 % SoC, for at most 30 minutes
ok, msg = ctrl.send_command(BatteryCommand(power_watts=1000),
                            backend='17000', target_soc=95, duration_s=1800)

print(ctrl.read_battery_dispatch_status())

# Stop: 0 W releases the dispatch (reset_control_state() does too)
ctrl.send_command(BatteryCommand(power_watts=0), backend='17000')
```

In the TUI (`--monitor`), press <kbd>b</kbd> to send <kbd>c</kbd>/<kbd>d</kbd>/<kbd>s</kbd> through the dispatch and <kbd>x</kbd> to watch it (#188). `--non-sunspec` reads it back with the battery metrics.

From the command line (one-shot: the CLI sends the command and exits; the aGate stops charging or discharging at the target, and clears the dispatch only at the device timeout):

```bash
franklinwh-modbus -i 192.0.2.110 --backend 17000 --charge 1000 --target-soc 95 --duration 1800
franklinwh-modbus -i 192.0.2.110 --backend 17000 --discharge 2000 --target-soc 40 --duration 1800
franklinwh-modbus -i 192.0.2.110 --dispatch-status        # add --json for scripts
franklinwh-modbus -i 192.0.2.110 --stop                   # release now
```

Add `--dry-run` to see the register values without writing. `--target-soc` left out uses the defaults below. `--vmode`, `--loop`, `--revert`, `--target-soc-auto` and the SoC-limit flags can't be combined with `--backend 17000`.

- **Watts only.** A percent command is refused, not converted.
- **Target SoC.** Charge defaults to 99 %. Discharge defaults to the active reserve plus 5 %, and is refused (E007) when the reserve can't be read. The target must be above the current SoC for a charge (E005) and below it for a discharge (E003); if the SoC can't be read the command is refused (E008). At the target the battery stops and stays in standby until you release.
- **At the target SoC.** The battery stops charging, but the dispatch stays on: 17022 stays 1, 15016 stays 6, and the battery is held idle (about −30 W) until the device timeout. Only then does the aGate clear 17022 and resume its operating mode (V12R02B65D00, one run, 2026-12-14, [DC bridge #1223](https://github.com/david2069/franklinwh-direct-connect-bridge/issues/1223)). The library does not release at the target. To hand the battery back at the target, release it yourself (0 W or `reset_control_state()`) or keep `duration_s` short. `dispatch_source()` reports `'17000'` while it is held.
- **Timeout.** A device timeout is always written: `duration_s`, or 600 s if you don't give one. When it expires the aGate stops the dispatch. `duration_s` also starts the library's software timeout, as a second stop.
- **Release.** 0 W or `reset_control_state()` puts all six registers back at rest, also after a device timeout (which clears only the enable).
- **One backend at a time.** A 17000 command turns Model 704 control off first, and a Model 704 command turns 17000 dispatch off first.
- **Read-back.** Every written value is read back. On a mismatch or a refused write the dispatch is released and the call returns `False`.

While a dispatch is on, the FranklinWH app shows the aGate in **VPP Mode**.

## Not yet tested

- Discharge with the checks added in #159.
- More than one aPower, and other firmware.

**Which firmware.** `firmware_quirks.json` has one observation per tested firmware under the behaviour `disp_battery_dispatch`. Firmware without an observation is untested, not unsupported:

```python
from franklinwh_modbus.firmware_quirks import quirks_for

q = quirks_for(firmware, actionable_only=True)   # firmware = M1 Vr, e.g. 'V12R02B65D00'
tested = bool(q and q.get('disp_battery_dispatch'))
```

The register map, with our names, units and evidence for each register, ships in the package: `franklinwh_modbus.register_maps.load_register_map()`. Design and progress: #157.
