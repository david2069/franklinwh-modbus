# Experimental: battery dispatch through registers 17022–17027

!!! warning "Experimental"
    FranklinWH does not document these registers. Everything here was measured on **one site** (one aPower, firmware **V12R02B60D00**). Behaviour on other firmware, other sites or more than one aPower is unknown. Use it only if you are testing it, and watch the battery while you do.

## Why it exists

On V12R02B60D00 the aGate refuses every SunSpec Model 704 **charge** command (exception 3, #92). On that firmware, registers 17022–17027 are the only charge path found so far: in tests they charged at 1000 W and discharged at 5000 W, and the battery stopped at the target SoC both ways.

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

- **Watts only.** A percent command is refused, not converted.
- **Target SoC.** Charge defaults to 99 %. Discharge defaults to the active reserve plus 5 %, and is refused (E007) when the reserve can't be read.
- **Timeout.** A device timeout is always written: `duration_s`, or 600 s if you don't give one. Timeout expiry has **not** been tested on the device yet, so `duration_s` also starts the library's software timeout.
- **One backend at a time.** A 17000 command turns Model 704 control off first, and a Model 704 command turns 17000 dispatch off first.
- **Read-back.** Every written value is read back. On a mismatch or a refused write the dispatch is released and the call returns `False`.

## Not yet tested

- Timeout expiry on the device.
- Charge above 1000 W.
- Grid charge with no PV.
- More than one aPower, and other firmware.

The register map, with our names, units and evidence for each register, ships in the package: `franklinwh_modbus.register_maps.load_register_map()`. Design and progress: #157.
