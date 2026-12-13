#!/usr/bin/env python3
"""
FranklinWH Modbus Battery Manager - CLI

Command-line interface for controlling FranklinWH aGate battery systems.
Installed as the ``franklinwh-modbus`` command; ``tools/franklinwh_cli.py``
runs the same code from a source checkout (#166).

Examples:
    # Show system status
    franklinwh-modbus -i 192.0.2.110 --status

    # Status as JSON only (for scripts)
    franklinwh-modbus -i 192.0.2.110 --status --json --no-banner

    # Switch NATIVE hardware mode (Register 15507)
    franklinwh-modbus -i 192.0.2.110 --mode self-consumption

    # Run VIRTUAL software mode (emulated orchestration)
    franklinwh-modbus -i 192.0.2.110 --vmode self_consumption --target-soc 90
"""

import argparse
import json
import logging
import signal
import sys
import os
import time

from franklinwh_modbus import (
    __version__,
    FranklinWHController,
    VirtualModeController,
    VirtualMode,
    TOUSchedule,
    BatteryCommand,
    ControlMode,
)

logger = logging.getLogger(__name__)

# Native mode mapping for CLI arguments (maps to Register 15507 values 1-3)
NATIVE_MODE_MAP = {
    'backup': 1,
    'self-consumption': 2,
    'tou': 3,
}

def native_mode_type(value):
    """Normalize native mode input with aliases and case-insensitivity."""
    val = value.lower().replace('_', '-').strip()
    mapping = {
        'backup': 'backup',
        'emergency-backup': 'backup',
        'emergency_backup': 'backup',
        'self': 'self-consumption',
        'sc': 'self-consumption',
        'self-consumption': 'self-consumption',
        'self_consumption': 'self-consumption',
        'tou': 'tou',
        'time-of-use': 'tou',
        'time_of_use': 'tou',
    }
    
    normalized = mapping.get(val, val)
    if normalized not in NATIVE_MODE_MAP:
        raise argparse.ArgumentTypeError(
            f"Invalid native mode: '{value}'. Choices: {', '.join(NATIVE_MODE_MAP.keys())}"
        )
    return normalized

def virtual_mode_type(value):
    """Normalize virtual mode input with aliases and case-insensitivity."""
    from franklinwh_modbus.types import VirtualMode
    
    val = value.lower().replace('-', '_').strip()
    mapping = {
        'self': 'self_consumption',
        'sc': 'self_consumption',
        'self_consumption': 'self_consumption',
        'self-consumption': 'self_consumption',
        'backup': 'emergency_backup',
        'emergency-backup': 'emergency_backup',
        'emergency_backup': 'emergency_backup',
        'tou': 'time_of_use',
        'time-of-use': 'time_of_use',
        'time_of_use': 'time_of_use',
        'grid_zero': 'grid_zero',
        'grid-zero': 'grid_zero',
        'peak_shave': 'peak_shave',
        'peak-shave': 'peak_shave',
        'manual': 'manual',
    }
    
    normalized = mapping.get(val, val)
    # Validate against enum
    try:
        VirtualMode(normalized)
        return normalized
    except ValueError:
        valid = [m.value for m in VirtualMode]
        raise argparse.ArgumentTypeError(
            f"Invalid virtual mode: '{value}'. Choices: {', '.join(valid)}"
        )


def create_parser():
    """Create argument parser."""
    parser = argparse.ArgumentParser(
        description='FranklinWH aGate Battery Controller',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s -i 192.0.2.110 --status
  
  # Native hardware mode (Register 15507; does not work on tested firmware)
  %(prog)s -i 192.0.2.110 --mode backup
  
  # Virtual software mode (Orchestrated control loop)
  %(prog)s -i 192.0.2.110 --vmode self_consumption --target-soc 90
  
  # Explicit action flags (Direct register control)
  %(prog)s -i 192.0.2.110 --charge 3000 --duration 3600
  %(prog)s -i 192.0.2.110 --discharge 3000 --duration 3600
  %(prog)s -i 192.0.2.110 --standby
  
  # Use maximum rated power (from M702 nameplate)
  %(prog)s -i 192.0.2.110 --max-charge --duration 3600
  %(prog)s -i 192.0.2.110 --max-discharge --duration 3600
  
  # Battery dispatch through registers 17022-17027 (FranklinWH does not document them;
  # the only charge path on V12 firmware, where Model 704 refuses charge)
  %(prog)s -i 192.0.2.110 --backend 17000 --charge 1000 --target-soc 95 --duration 1800
  %(prog)s -i 192.0.2.110 --backend 17000 --discharge 2000 --target-soc 40 --duration 1800
  %(prog)s -i 192.0.2.110 --dispatch-status
  %(prog)s -i 192.0.2.110 --stop

  # Software timeout (auto-reverts to cloud control)
  %(prog)s -i 192.0.2.110 --charge 3000 --revert 3600
  
  # Legacy --power with sign (Software orchestrated)
  %(prog)s -i 192.0.2.110 --vmode manual --power 3000 --duration 3600   # Charge
  %(prog)s -i 192.0.2.110 --vmode manual --power -3000 --duration 3600  # Discharge

  # Sequencing (Multi-step register control / Polling / Verification)
  # Execute sequence steps from a JSON file:
  %(prog)s -i 192.0.2.110 --sequence-file examples/sequencer/basic_charge_release.json

  # Execute in-line read sequence (Note single quotes wrapping the double-quoted JSON):
  %(prog)s -i 192.0.2.110 --sequence '{"reads": ["714.DCW", "701.W"]}'

  # Execute in-line direct write sequence (automatically wrapped as a single step):
  %(prog)s -i 192.0.2.110 --sequence '{"704.WSetEna": 1, "704.WSetPct": 30}'

  # WARNING: Custom setpoints override standard cloud control. Always release when done!
  # Release remote control (stop VPP mode) and return to normal automatic cloud control:
  %(prog)s -i 192.0.2.110 --stop
  %(prog)s -i 192.0.2.110 --sequence '{"704.WSetEna": 0, "704.WSetPct": 0}'
        """
    )
    
    # Connection
    parser.add_argument('-V', '--version', action='version',
                        version=f'%(prog)s {__version__}')
    parser.add_argument('-i', '--ip', required=True, help='aGate IP address')
    parser.add_argument('-p', '--port', type=int, default=502, help='Modbus port (default: 502)')
    parser.add_argument('-u', '--unit', type=int, default=2, help='Modbus unit ID (default: 2)')
    parser.add_argument('-b', '--base-address', type=int, default=40000, help='Base Modbus address (default: 40000)')
    parser.add_argument('-t', '--timeout', type=float, default=10.0, help='Connection timeout')
    
    # Control modes
    parser.add_argument('--mode', type=native_mode_type,
                       help='Request a NATIVE operating mode via register 15507. '
                            'Does not work on tested firmware (write accepted, not applied). '
                            'Aliases: backup, self, sc, tou, etc.')
    parser.add_argument('--vmode', type=virtual_mode_type,
                       help='Run VIRTUAL software operating mode (Emulated orchestration). '
                            'Aliases: self, sc, backup, tou, etc.')
    
    # Power control (mutually exclusive)
    power_group = parser.add_mutually_exclusive_group()
    power_group.add_argument('--power', type=float, 
                            help='Manual power in watts (+charge, -discharge). Legacy, use --charge/--discharge.')
    power_group.add_argument('--charge', type=float, metavar='WATTS',
                            help='Charge battery at specified watts (import from grid)')
    power_group.add_argument('--discharge', type=float, metavar='WATTS',
                            help='Discharge battery at specified watts (export to grid)')
    power_group.add_argument('--max-charge', action='store_true',
                            help='Charge at maximum rated power (from M702 nameplate)')
    power_group.add_argument('--max-discharge', action='store_true',
                            help='Discharge at maximum rated power (from M702 nameplate)')
    power_group.add_argument('--standby', action='store_true',
                            help='Set battery to standby (0W)')
    
    parser.add_argument('--backend', choices=('sunspec', '17000'), default='sunspec',
                        help="Control path for --charge/--discharge/--standby. 'sunspec' (default): "
                             "Model 704. '17000': battery dispatch through registers 17022-17027, "
                             "which FranklinWH does not document; one-shot, the aGate stops at "
                             "--target-soc or after --duration (default 600 s). Tested on "
                             "V12R02B60D00 and V12R02B65D00, one site (#157)")
    parser.add_argument('--target-soc', type=float, default=100, help='Target SoC (default: 100)')
    parser.add_argument('--reserve', type=int, default=20, help='Reserve percentage (default: 20)')
    parser.add_argument('--self-reserve', type=int,
                        help='Set native Self-Consumption reserve SOC percentage (Register 15508). Does not work on tested firmware (writes accepted, not applied).')
    parser.add_argument('--tou-reserve', type=int,
                        help='Set native TOU reserve SOC percentage (Register 15509). Does not work on tested firmware (writes accepted, not applied).')
    parser.add_argument('--threshold', type=int, default=2000, help='Peak shave threshold (default: 2000)')
    parser.add_argument('--schedule-file', help='TOU schedule JSON file')
    
    # SoC limits
    parser.add_argument('--max-charge-soc', type=int, default=100, 
                       help='Max charge SoC - will EXIT when reached during charging')
    parser.add_argument('--min-discharge-soc', type=int, 
                       help='Min discharge SoC - will EXIT when reached during discharging (auto-read if not set)')
    parser.add_argument('--soc-ramp-window', type=int, default=10, help='SoC ramping window')
    parser.add_argument('--force', action='store_true', help='Force override SoC limits')
    parser.add_argument('--off-grid-permitted', action='store_true', help='Allow operation when grid is disconnected')
    parser.add_argument('--assume-clean-state', action='store_true', 
                       help='Skip startup conflict detection (use with caution)')
    
    # Operation
    parser.add_argument('--duration', type=int, help='Run duration in seconds')
    parser.add_argument('--revert', type=int, metavar='SECONDS',
                       help='Auto-revert to cloud control after N seconds (software timer — hardware WSetRvrtTms does not work on FranklinWH)')
    parser.add_argument('--target-soc-auto', type=float, metavar='PCT',
                       help='Target SoC %% - auto-stop when reached (for charge/discharge)')
    parser.add_argument('--loop', action='store_true',
                       help='Monitor SoC continuously and auto-stop at target (use with --target-soc)')
    parser.add_argument('--reset-on-start', action='store_true', help='Reset control state on start')
    parser.add_argument('--dry-run', action='store_true', help='Simulate without sending commands')
    
    # Info
    parser.add_argument('--status', action='store_true', help='Show system status (includes timer state)')
    parser.add_argument('--dispatch-status', action='store_true',
                        help='Show the 17000 battery dispatch block (17022-17027) and battery state')
    parser.add_argument('--non-sunspec', '--ns', dest='non_sunspec', action='store_true',
                        help='Show the FranklinWH registers outside SunSpec (15000-15043, 15500-15513, '
                             '16000-16002, 17000-17099): battery metrics and count, and the 17000 '
                             'battery dispatch. FranklinWH does not document them. Read-only. --detail '
                             'adds every other point; --json prints the read_non_sunspec() document (#188)')
    parser.add_argument('--healthcheck', action='store_true', help='Run health check')
    parser.add_argument('--check-alarms', action='store_true', help='Check and display detailed alarm status')
    parser.add_argument('--monitor', action='store_true', help='Launch interactive terminal dashboard')
    parser.add_argument('--json', action='store_true',
                        help='With --status, --healthcheck or --check-alarms: print one JSON document '
                             'to stdout and nothing else (logs go to stderr)')
    parser.add_argument('--no-banner', action='store_true',
                        help='Do not log the licence/disclaimer notice for this run')
    parser.add_argument('--stop', action='store_true', help='Stop control and exit')
    parser.add_argument('--clear-alarms', action='store_true', help='Clear/reset alarms (write to AlarmReset)')
    parser.add_argument('--test-extension-write', action='store_true', help='Write test values to 15507-15509 and report the result. '
                            'Does not work on tested firmware (writes accepted, not applied).')
    parser.add_argument('--check-span', action='store_true',
                       help='Scan the local network for SPAN panels and show any extension '
                            'write test result. Extension writes do not work on tested firmware.')
    
    # Schedule validation
    parser.add_argument('--show-schedule', metavar='FILE', help='Display schedule file')
    parser.add_argument('--validate-schedule', metavar='FILE', help='Validate schedule file')
    
    parser.add_argument('-v', '--verbose', action='store_true', help='Verbose logging')
    parser.add_argument('-q', '--quiet', action='store_true', help='Suppress non-error output (useful with --monitor)')
    parser.add_argument('--detail', action='store_true', help='Show detailed status output (default: compact summary)')
    parser.add_argument('--theme', choices=['dark', 'green', 'amber', 'white', 'paper'], 
                       default='dark', help='Color theme for monitor (default: dark)')
    
    # Sequencing
    seq_group = parser.add_argument_group('Sequencing')
    seq_group.add_argument('--sequence', help='In-line JSON sequence string or single step dict')
    seq_group.add_argument('--sequence-file', help='JSON sequence file')
    seq_group.add_argument('--brief', action='store_true', help='Minimal sequencer output')
    
    return parser


def print_status_summary(ctrl: FranklinWHController):
    """Print compact system status — nutshell view."""
    bat = ctrl.read_battery_status()
    grid = ctrl.read_grid_status()
    solar = ctrl.read_solar_status()
    ctl = ctrl.read_control_status()
    native = ctrl.read_native_mode()
    
    soc = bat.get('soc', 0)
    grid_power = grid.get('grid_power_w', 0)
    conn_state = grid.get('connection_state', 'Unknown')
    is_off_grid = conn_state == 'Disconnected'
    
    # Solar
    solar_ac = solar.get('ac_power_w', 0)
    solar_ext = solar.get('extension', {})
    solar_total = solar_ext.get('total_solar', 0) if solar_ext else 0
    solar_power = solar_ac if solar_ac > 0 else solar_total
    
    # Battery DC power from M714
    battery_dc = solar.get('battery_dc_power_w', solar.get('dc_power_w', 0))
    
    # Home load (prefer extension register 16000)
    home_load_ext = solar_ext.get('home_load_ext', 0) if solar_ext else 0
    if home_load_ext > 0:
        home_load = home_load_ext
    else:
        home_load = solar_power + battery_dc + grid_power
    
    # Derive battery state from DC power (Standard SunSpec: Negative=Charge, Positive=Discharge)
    if battery_dc > 50:
        bat_state = f"↑ Discharging {abs(battery_dc):.0f}W"
    elif battery_dc < -50:
        bat_state = f"↓ Charging {abs(battery_dc):.0f}W"
    else:
        bat_state = "Idle"
    
    # SunSpec LocRemCtl (M715) — raw register value
    loc_rem = ctl.get('loc_rem_ctl_name', 'N/A')
    
    # Mode (Native hardware mode from Register 15507)
    native_mode = native.get('mode_name', 'Unknown') if native else 'Unknown'
    reserve = native.get('self_reserve_pct', 0) if native else 0
    
    # Derived control — our interpretation: Local or Remote
    wset_ena = ctl.get('wset_enabled', 0)
    wset_pct = ctl.get('wset_pct', 0)
    if wset_ena == 1:
        derived_ctl = f"Remote (Modbus WSetPct={wset_pct}%)"
    else:
        derived_ctl = f"Local (aGate Native: {native_mode})"
    
    # Grid mode (Grid Following / Grid Forming)
    grid_mode = grid.get('grid_mode', '')
    # Clean up verbose defaults
    if grid_mode == 'Grid Following (default)':
        grid_mode = 'Grid Following'
    
    # Grid state with power (Standard SunSpec: Positive=Import, Negative=Export)
    if is_off_grid:
        grid_state = "⚠ OFF-GRID (Grid Forming)"
    elif grid_power > 50:
        grid_state = f"← {abs(grid_power):.0f}W Importing"
    elif grid_power < -50:
        grid_state = f"→ {abs(grid_power):.0f}W Exporting"
    else:
        grid_state = f"~0W ({grid_mode})" if grid_mode else "~0W"
    
    # Available energy
    avail_kwh = bat.get('wh_available', 0) / 1000
    rated_kwh = bat.get('wh_rating', 0) / 1000
    
    print(f"""\n  ⚡ FranklinWH aGate | SoC: {soc:.0f}% | {native_mode} | Reserve: {reserve}%
  ──────────────────────────────────────────────────────
    Solar:   {abs(solar_power):>5.0f}W {'Producing' if solar_power > 50 else 'Idle':12s}  Battery: {bat_state}
    Home:    {abs(home_load):>5.0f}W {'Consuming' if abs(home_load) > 50 else 'Idle':12s}  Grid:    {grid_state}
  ──────────────────────────────────────────────────────
    LocRemCtl: {loc_rem:14s}  Available: {avail_kwh:.1f}/{rated_kwh:.1f} kWh
    Control:   {derived_ctl}""")
    print()


def print_status(ctrl: FranklinWHController):
    """Print system status with dashboard-style layout."""
    print("\n" + "=" * 60)
    print("  FRANKLINWH SYSTEM STATUS")
    print("=" * 60)
    
    # Read all data first
    nameplate = ctrl.read_nameplate()
    bat = ctrl.read_battery_status()
    grid = ctrl.read_grid_status()
    solar = ctrl.read_solar_status()
    ctl = ctrl.read_control_status()
    native = ctrl.read_native_mode()
    alarms = ctrl.read_alarms()
    
    soc = bat.get('soc', 0)
    soh = bat.get('soh', 0)
    
    # Power values
    grid_power = grid.get('grid_power_w', 0)
    conn_state = grid.get('connection_state', 'Unknown')
    is_off_grid = conn_state == 'Disconnected'
    
    # Solar power - try multiple sources (Model 502 AC, extension total, fallback)
    # Priority: 1) Model 502 AC power, 2) Extension total_solar, 3) 0
    solar_ac = solar.get('ac_power_w', 0)  # Model 502 - actual solar AC output
    solar_ext = solar.get('extension', {})
    solar_total = solar_ext.get('total_solar', 0) if solar_ext else 0
    # Use best available solar value
    solar_power = solar_ac if solar_ac > 0 else solar_total
    
    # Battery DC power from Model 714
    battery_dc = solar.get('battery_dc_power_w', solar.get('dc_power_w', 0))
    
    # Calculate home load using power balance equation:
    # Home Consumption = Solar Production + Battery Discharge + Grid Import
    # 
    # Sign conventions:
    # - battery_dc: positive = discharge (supplies home), negative = charge
    # - grid_power: positive = import (supplies home), negative = export
    # - solar_power: always positive when generating
    home_load_calc = solar_power + battery_dc + grid_power
    
    # Prefer high-res home load from extension register 16000 (~1W precision)
    # Falls back to power-balance calculation if unavailable
    home_load_ext = solar_ext.get('home_load_ext', 0) if solar_ext else 0
    if home_load_ext > 0:
        home_load = home_load_ext
        home_load_source = 'Ext.16000'
    else:
        home_load = home_load_calc
        home_load_source = 'calc'
    
    # ═══════════════════════════════════════════════════════
    # POWER FLOW SUMMARY (like dashboard)
    # ═══════════════════════════════════════════════════════
    print(f"\n  ⚡ POWER FLOW SUMMARY")
    print("  " + "─" * 54)
    
    # Show arrows based on direction
    # Home always consumes (just show magnitude), other sources show direction
    solar_arrow = "→" if solar_power > 50 else " "
    battery_arrow = "↓" if battery_dc < -50 else ("↑" if battery_dc > 50 else " ")
    grid_arrow = "←" if grid_power > 50 else ("→" if grid_power < -50 else " ")
    
    # Home load status (always consuming if magnitude > 50W)
    home_active = abs(home_load) > 50
    
    print(f"      Solar: {solar_arrow} {abs(solar_power):>5.0f}W  {'Producing' if solar_power > 50 else 'Idle'}  (M502.OutPw)")
    print(f"       Home: ← {abs(home_load):>5.0f}W  {'Consuming' if home_active else 'Idle'}  ({home_load_source})")
    
    if battery_dc < 0:
        print(f"     Battery: {battery_arrow} {abs(battery_dc):>5.0f}W  Charging  (M714.DCW)")
    elif battery_dc > 0:
        print(f"     Battery: {battery_arrow} {abs(battery_dc):>5.0f}W  Discharging  (M714.DCW)")
    else:
        print(f"     Battery:     {abs(battery_dc):>5.0f}W  Idle  (M714.DCW)")
    
    if is_off_grid:
        print(f"       Grid:   ✕     0W  OFF-GRID  (M701.ConnSt)")
    elif grid_power > 0:
        print(f"       Grid: {grid_arrow} {abs(grid_power):>5.0f}W  Importing  (M701.W)")
    elif grid_power < 0:
        print(f"       Grid: {grid_arrow} {abs(grid_power):>5.0f}W  Exporting  (M701.W)")
    else:
        grid_mode_label = grid.get('grid_mode', 'Unknown')
        if grid_mode_label == 'Grid Following (default)':
            grid_mode_label = 'Grid Following'
        print(f"       Grid:     {abs(grid_power):>5.0f}W  ~0W ({grid_mode_label})  (M701.W)")
    
    # ═══════════════════════════════════════════════════════
    # BATTERY POWER (DC side)
    # ═══════════════════════════════════════════════════════
    print(f"\n  🔋 BATTERY POWER (DC)")
    print("  " + "─" * 54)
    print(f"    State of Charge:  {soc:.1f}%  (M713.SoC)")
    print(f"    State of Health:  {soh:.1f}%  (M713.SoH)")
    print(f"    DC Power:         {abs(battery_dc):.0f}W  {'Charging' if battery_dc < 0 else ('Discharging' if battery_dc > 0 else 'Idle')}  (M714.DCW)")
    print(f"    Available:        {bat.get('wh_available', 0)/1000:.1f} / {bat.get('wh_rating', 0)/1000:.1f} kWh  (M713.WHAvail/WHRtg)")
    
    # Show control source with LocRemCtl and derived
    wset_ena = ctl.get('wset_enabled', 0)
    loc_rem = ctl.get('loc_rem_ctl_name', 'N/A')
    if wset_ena == 1:
        wset = ctl.get('wset_watts', 0)
        wset_pct = ctl.get('wset_pct', 0)
        print(f"    Modbus Control:   ACTIVE (WSet={wset:.0f}W)")
        print(f"    LocRemCtl:        {loc_rem}  (M715)")
        print(f"    Derived Control:  Remote (Modbus WSetPct={wset_pct}%)")
    elif battery_dc != 0:
        mode_name = native.get('mode_name', 'Unknown') if native else 'Unknown'
        print(f"    Control Source:   aGate ({mode_name})")
        print(f"    LocRemCtl:        {loc_rem}  (M715)")
        print(f"    Derived Control:  Local (aGate Native: {mode_name})")
    else:
        print(f"    Control Source:   Idle (no active control)")
        print(f"    LocRemCtl:        {loc_rem}  (M715)")
        print(f"    Derived Control:  Local (aGate idle)")
    
    # Software command timeout
    timer = ctrl.get_command_timer_status()
    if timer.get('active'):
        print(f"    ⏱️  Timeout:       Active ({timer.get('interval_s', 0):.0f}s interval)")
    elif wset_ena == 1:
        print(f"    ⏱️  Timeout:       ⚠️  None (command persists until manual stop)")
    
    # ═══════════════════════════════════════════════════════
    # AC POWER (like dashboard card)
    # ═══════════════════════════════════════════════════════
    print(f"\n  ⚡ AC POWER")
    print("  " + "─" * 54)
    print(f"    Architecture:     AC-Coupled (aGate X)")
    print(f"    Solar Inputs:     2x 63A AC circuits (+ remote via aPbox/aHub)")
    print(f"    AC Type:          {grid.get('ac_type', 'Unknown')}  (derived from M701.LNV)")
    print(f"    Voltage:          {grid.get('voltage_v', 0):.1f}V  (M701.LNV)")
    print(f"    Frequency:        {grid.get('frequency_hz', 0):.2f}Hz  (M701.Hz)")
    
    # Calculate current from power and voltage (I = P/V)
    voltage = grid.get('voltage_v', 240)
    if voltage > 0:
        current = abs(grid_power) / voltage
        print(f"    Current:          {current:.1f}A  (M701.A)")
    
    # Power factor if available
    pf = grid.get('power_factor', 0)
    if pf:
        print(f"    Power Factor:     {pf:.2f}  (M701.PF)")
    
    # Apparent power (VA)
    va = grid.get('grid_va', 0)
    if va:
        print(f"    Apparent Power:   {va:.0f}VA  (M701.VA)")
    
    # Reactive power (VAR)
    var = grid.get('grid_var', 0)
    if var:
        print(f"    Reactive Power:   {var:.0f}VAR  (M701.Var)")
    
    print(f"    Grid Power:       {grid_power:.0f}W  ({'OFF-GRID' if is_off_grid else ('Importing' if grid_power > 0 else ('Exporting' if grid_power < 0 else '~0W'))})  (M701.W)")
    print(f"    Connection:       {conn_state}{' ⚡ OFF-GRID' if is_off_grid else ''}  (M701.ConnSt)")
    print(f"    Grid Mode:        {grid.get('grid_mode', 'Unknown')}  (M701.DERMode)")
    print(f"    Inverter State:   {grid.get('inverter_state', 'Unknown')}  (M701.InvSt)")
    
    # ═══════════════════════════════════════════════════════
    # DEVICE INFO
    # ═══════════════════════════════════════════════════════
    if nameplate:
        print(f"\n  📟 DEVICE")
        print("  " + "─" * 54)
        
        def clean_value(val):
            if not val:
                return None
            val = str(val).strip()
            for prefix in ['Mn:', 'Md:', 'SN:', 'Vr:', 'Opt:']:
                if val.startswith(prefix):
                    val = val[len(prefix):].strip()
            return val
        
        mfg = clean_value(nameplate.get('manufacturer'))
        model = clean_value(nameplate.get('model'))
        serial = clean_value(nameplate.get('serial'))
        version = clean_value(nameplate.get('version'))
        
        if mfg:
            print(f"    Manufacturer:     {mfg}  (M1.Mn)")
        if model:
            print(f"    Model:            {model}  (M1.Md)")
        if serial:
            print(f"    Serial:           {serial}  (M1.SN)")
        if version:
            print(f"    Firmware:         {version}  (M1.Vr)")
    
    # ═══════════════════════════════════════════════════════
    # AGATE MODE
    # ═══════════════════════════════════════════════════════
    if native:
        print(f"\n  🎛️  AGATE MODE")
        print("  " + "─" * 54)
        print(f"    OnGridMode:       {native.get('mode_name', 'Unknown')}  (Ext.15507)")
        print(f"    Self Reserve:     {native.get('self_reserve_pct', 0)}%  (Ext.15508)")
        print(f"    TOU Reserve:      {native.get('tou_reserve_pct', 0)}%  (Ext.15509)")
    
    # ═══════════════════════════════════════════════════════
    # ALARMS
    # ═══════════════════════════════════════════════════════
    print(f"\n  🚨 ALARMS")
    print("  " + "─" * 54)
    has_alarms = False
    if alarms.get('system_alrm', 0):
        print(f"    ⚠️  System Alarm:  0x{alarms['system_alrm']:08X}  (M701.Alrm)")
        has_alarms = True
    if alarms.get('dc_port_alrm', 0):
        print(f"    ⚠️  DC Port Alarm:  0x{alarms['dc_port_alrm']:08X}")
        has_alarms = True
    if alarms.get('battery_sta', 0) == ctrl.M713_STA_ERROR:
        print(f"    ⚠️  Battery Status: ERROR  (M713.Sta)")
        has_alarms = True
    elif alarms.get('battery_sta', 0) == ctrl.M713_STA_WARNING:
        print(f"    ⚠️  Battery Status: WARNING  (M713.Sta)")
        has_alarms = True
    if not has_alarms:
        print(f"    ✓ No alarms active")
    
    # ═══════════════════════════════════════════════════════
    # LIFETIME ENERGY
    # ═══════════════════════════════════════════════════════
    grid_exp_wh = grid.get('grid_export_wh', 0)
    grid_imp_wh = grid.get('grid_import_wh', 0)
    if grid_exp_wh or grid_imp_wh:
        print(f"\n  📊 LIFETIME ENERGY")
        print("  " + "─" * 54)
        print(f"    Grid Export:       {grid_exp_wh/1e3:.1f} kWh  (M701.TotWhInj)")
        print(f"    Grid Import:       {grid_imp_wh/1e3:.1f} kWh  (M701.TotWhAbs)")
    
    # Extension register write status is shown only in --healthcheck
    
    print("\n" + "=" * 60)


def print_health(health):
    """Print health check results."""
    print("\n" + "=" * 60)
    print(f"  HEALTH CHECK: {health.message}")
    print("=" * 60)
    
    # Nameplate info if available
    details = health.details
    nameplate = details.get('nameplate', {})
    if nameplate:
        print("\n  DEVICE:")
        # Clean up values - strip register prefixes
        def clean_value(val):
            if not val:
                return None
            val = str(val).strip()
            for prefix in ['Mn:', 'Md:', 'SN:', 'Vr:', 'Opt:']:
                if val.startswith(prefix):
                    val = val[len(prefix):].strip()
            return val
        
        mfg = clean_value(nameplate.get('manufacturer'))
        model = clean_value(nameplate.get('model'))
        serial = clean_value(nameplate.get('serial'))
        version = clean_value(nameplate.get('version'))
        
        if mfg:
            print(f"    Manufacturer: {mfg}")
        if model:
            print(f"    Model:        {model}")
        if serial:
            print(f"    Serial:       {serial}")
        if version:
            print(f"    Firmware:     {version}")
    
    print("\n  Checks:")
    for key, value in details.items():
        if key == 'nameplate':  # Skip nameplate, already shown
            continue
        # Special handling for zombie_state - False is actually GOOD
        if key == 'zombie_state':
            if value:
                print(f"    🚨 {key}: ZOMBIE STATE DETECTED")
            else:
                print(f"    ✓ {key}: OK (not in zombie state)")
        # Skip extension_write_results dict - handled separately
        elif key == 'extension_write_test':
            continue
        elif key == 'extension_writable':
            if value:
                print(f"    ✓ {key}: {', '.join(value)}")
            else:
                print(f"    ℹ {key}: None")
        elif key == 'extension_readonly':
            if value:
                print(f"    ℹ {key}: {', '.join(value)}")
        elif isinstance(value, bool):
            status = "✓" if value else "✗"
            print(f"    {status} {key}: {'OK' if value else 'FAIL'}")
        else:
            print(f"    {key}: {value}")
    
    # Active alarms
    active = details.get('alarms', [])
    if active:
        print(f"\n  ⚠️  ACTIVE ALARMS:")
        for alarm in active:
            print(f"    • {alarm}")
    
    print("\n  Recommendations:")
    for rec in health.recommendations:
        print(f"    • {rec}")
    
    print("\n" + "=" * 60)


def print_startup_summary(state: dict, requested_mode: str = None, args=None):
    """Print clear startup state summary with ETA calculation."""
    print("\n" + "=" * 60)
    print("  CURRENT SYSTEM STATE")
    print("=" * 60)
    
    current = state
    soc = current.get('soc', 0)
    
    # Build SOC summary line with ETA
    soc_line = f"    SoC: {soc:.1f}%"
    if args and hasattr(args, 'target_soc') and args.target_soc:
        target = args.target_soc
        soc_line += f" | Target: {target:.1f}%"
        if soc < target:
            # Rough ETA: ~1.6 min per % at 5kW (adjusts based on actual power)
            eta_min = int((target - soc) * 1.6)
            soc_line += f" | ETA: +{eta_min}min"
        elif soc == target:
            soc_line += " | AT TARGET"
        else:
            soc_line += " | ABOVE TARGET"
    
    print(f"\n  Battery:")
    print(soc_line)
    print(f"    Activity:      {current.get('battery_activity', 'Unknown')}")
    
    # Display energy flow context (from band-aid fix)
    energy = current.get('energy_context', {})
    if energy and any(v != 0 for v in energy.values()):
        print(f"\n  Energy Flow:")
        solar = energy.get('solar_w', 0)
        load = energy.get('home_load_w', 0)
        battery = energy.get('battery_dc_w', 0)
        grid = energy.get('grid_w', 0)
        
        print(f"    Solar:         {solar:.0f}W")
        print(f"    Home Load:     {load:.0f}W")
        batt_str = f"{abs(battery):.0f}W"
        if battery > 50:
            batt_str += " → Discharging"
        elif battery < -50:
            batt_str += " ← Charging"
        else:
            batt_str += " (Idle)"
        print(f"    Battery:       {batt_str}")
        grid_str = f"{abs(grid):.0f}W"
        if grid > 100:
            grid_str += " ← Importing"
        elif grid < -100:
            grid_str += " → Exporting"
        else:
            grid_str += " (Balanced)"
        print(f"    Grid:          {grid_str}")
    
    print(f"\n  Grid:")
    grid_connected = current.get('grid_connected', False)
    print(f"    Status:        {'✓ Connected' if grid_connected else '✗ Disconnected/Unsafe'}")
    print(f"    Power:         {current.get('grid_power', 0):.0f}W")
    print(f"    Voltage:       {current.get('grid_voltage', 0):.1f}V")
    
    print(f"\n  Control:")
    print(f"    WSetEna:       {current.get('wset_ena', 0)}")
    print(f"    Setpoint:      {current.get('setpoint_w', 0):.0f}W")
    print(f"    Battery DC:    {current.get('measured_dc_w', 0):.0f}W (measured, + = discharge)")
    
    if current.get('ongrid_mode'):
        print(f"\n  aGate Mode:")
        print(f"    OnGridMode:    {current.get('ongrid_mode')}")
    
    # Display reserve information if available
    reserve_info = current.get('effective_reserve')
    if reserve_info:
        print(f"\n  Reserve Settings:")
        print(f"    Level:         {reserve_info.get('level')}% ({reserve_info.get('source')})")
        print(f"    Min Operational: {reserve_info.get('min_operational')}%")
    elif current.get('self_reserve_pct') is not None:
        print(f"\n  Reserve Settings:")
        print(f"    Self-Consumption: {current.get('self_reserve_pct')}%")
        print(f"    Time-of-Use:      {current.get('tou_reserve_pct')}%")
    
    # Display alarms if any
    alarms = current.get('alarms', {})
    active = alarms.get('active', [])
    if active:
        print(f"\n  🚨 ACTIVE ALARMS:")
        for alarm in active:
            print(f"    • {alarm}")
    
    # Display conflicts and info messages
    conflicts = current.get('conflicts', [])
    
    # Separate conflicts from info messages
    true_conflicts = [c for c in conflicts if not c.startswith('INFO:')]
    info_messages = [c.replace('INFO: ', '') for c in conflicts if c.startswith('INFO:')]
    
    if info_messages:
        print(f"\n  ℹ️  SYSTEM STATUS:")
        for msg in info_messages:
            print(f"    • {msg}")
    
    if true_conflicts:
        print(f"\n  🚨 CONFLICTS:")
        for conflict in true_conflicts:
            print(f"    • {conflict}")
    
    if requested_mode:
        print(f"\n  Requested Mode: {requested_mode}")
        if true_conflicts:
            print(f"  Status:         ✗ CONFLICTS - use --reset-on-start to override")
        elif info_messages:
            print(f"  Status:         ✓ Can proceed (informational)")
        else:
            print(f"  Status:         ✓ Can proceed")
    
    print("=" * 60)


def _print_json(doc) -> None:
    """Print one JSON document to stdout (values that aren't JSON become strings)."""
    print(json.dumps(doc, indent=2, default=str))


def print_dispatch_status(data: dict) -> None:
    """Print read_battery_dispatch_status() (registers 17010-17027, #157)."""
    timeout = 'none' if data['timeout_s'] is None else f"{data['timeout_s']}s"
    print("17000 battery dispatch (registers FranklinWH does not document)")
    print(f"  Enabled:      {'yes' if data['enabled'] else 'no'}")
    print(f"  Mode:         {data['mode_name']}")
    print(f"  Power:        {data['power_w']} W")
    print(f"  Target SoC:   {data['target_soc_pct']:g}%")
    print(f"  Timeout:      {timeout}")
    print(f"  Battery:      {data['battery_power_w']} W (positive = discharging), "
          f"SoC {data['battery_soc_pct']:g}%, {data['battery_state_name']}")


def _ns_value(p: dict) -> str:
    """One Non-SunSpec point's value for display: symbol, value with units, or a dash."""
    if p['value'] is None:
        return '\u2014'
    if p['symbol']:
        return p['symbol']
    v = f"{p['value']:g}" if isinstance(p['value'], float) else str(p['value'])
    return f"{v} {p['units']}" if p['units'] else v


def print_non_sunspec(data: dict) -> None:
    """Print read_non_sunspec() (#188): battery, dispatch, and other points with --detail."""
    print("Non-SunSpec registers (FranklinWH does not document these; measured on one site)")
    print(f"Firmware {data['firmware'] or 'not read'}")
    print()
    print("Battery")
    for p in data['battery']:
        print(f"  {p['label']:<32} {_ns_value(p):<20} {p['addr']} {p['status']}")
    print()
    print("Battery dispatch (17022-17027)")
    d = data['dispatch']
    s = d.get('support') or data.get('dispatch_support')
    if s:
        if s['tested']:
            fw = f"tested (floor {s['floor']})"
        elif s['at_or_above_floor']:
            fw = f"not tested; newer than the floor {s['floor']}"
        elif s['at_or_above_floor'] is False:
            fw = f"below the floor {s['floor']}"
        else:
            fw = f"unknown (floor {s['floor']})"
        print(f"  {'Firmware':<32} {fw}")
    if not d:
        print("  \u2014 (17000 block not read)")
    else:
        timeout = 'none' if d['timeout_s'] is None else f"{d['timeout_s']} s"
        print(f"  {'Enabled':<32} {'yes' if d['enabled'] else 'no'}")
        print(f"  {'Mode / power':<32} {d['mode_name']}, {d['power_w']} W")
        print(f"  {'Target SoC':<32} {d['target_soc_pct']:g} %")
        print(f"  {'Timeout':<32} {timeout}")
    if 'other' in data:
        print()
        print("Other")
        for p in data['other']:
            print(f"  {p['label']:<32} {_ns_value(p):<20} {p['addr']} {p['status']}")
    for block, err in data['errors'].items():
        print(f"\u2717 Block {block} not read: {err}")


def status_data(ctrl: FranklinWHController) -> dict:
    """The data behind --status, as one dict (the same reads as the text view)."""
    return {
        'nameplate': ctrl.read_nameplate(),
        'battery': ctrl.read_battery_status(),
        'grid': ctrl.read_grid_status(),
        'solar': ctrl.read_solar_status(),
        'control': ctrl.read_control_status(),
        'native_mode': ctrl.read_native_mode(),
        'command_timer': ctrl.get_command_timer_status(),
    }


def main(argv=None):
    """Main entry point (the ``franklinwh-modbus`` command)."""
    # Logs (and the disclaimer notice) go to stderr; stdout is for output.
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        stream=sys.stderr,
    )
    parser = create_parser()
    args = parser.parse_args(argv)
    if args.json and not (args.status or args.healthcheck or args.check_alarms or args.dispatch_status
                          or args.non_sunspec):
        parser.error('--json works with --status, --healthcheck, --check-alarms, --dispatch-status '
                     'or --non-sunspec')
    if args.backend == '17000':
        # One-shot: the aGate itself stops at the target SoC or the device
        # timeout, so the software loops and timers don't apply
        clash = [flag for flag, used in (
            ('--vmode', args.vmode), ('--mode', args.mode), ('--loop', args.loop),
            ('--revert', args.revert), ('--target-soc-auto', args.target_soc_auto is not None),
            ('--max-charge-soc', args.max_charge_soc != 100),
            ('--min-discharge-soc', args.min_discharge_soc is not None)) if used]
        if clash:
            parser.error(f"--backend 17000 can't be used with {', '.join(clash)}")
    raw_argv = sys.argv[1:] if argv is None else argv
    target_soc_given = any(a == '--target-soc' or a.startswith('--target-soc=') for a in raw_argv)
    if args.no_banner:
        FranklinWHController._disclaimer_logged = True
    one_shot_exit = False  # Track if we're exiting after a one-shot command (don't reset)
    needs_cleanup = False   # Only set True when entering continuous mode that needs cleanup on exit
    
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    
    # Normalize explicit action flags to power value
    # Priority: --charge, --discharge, --standby, then --power
    if args.charge is not None:
        args.power = abs(args.charge)  # Positive = charge
        logger.debug(f"--charge {args.charge}W → power={args.power}W")
    elif args.discharge is not None:
        args.power = -abs(args.discharge)  # Negative = discharge
        logger.debug(f"--discharge {args.discharge}W → power={args.power}W")
    elif args.standby:
        args.power = 0
        logger.debug("--standby → power=0W")
    
    # Schedule file operations (no hardware needed)
    if args.show_schedule:
        try:
            schedule = TOUSchedule.from_file(args.show_schedule)
            print(f"\nSchedule: {schedule.get_schedule_name()}")
            print("=" * 60)
            import json
            print(json.dumps(schedule.to_dict(), indent=2))
            print(f"\nCurrent: {schedule.get_current_period()}")
            print(f"Strategy: {schedule.get_strategy()}")
            sys.exit(0)
        except Exception as e:
            print(f"Error: {e}")
            sys.exit(1)
    
    if args.validate_schedule:
        try:
            schedule = TOUSchedule.from_file(args.validate_schedule)
            print(f"✓ Valid: {schedule.get_schedule_name()}")
            sys.exit(0)
        except Exception as e:
            print(f"✗ Invalid: {e}")
            sys.exit(1)
    
    # Connect to hardware
    ctrl = FranklinWHController(
        ip_address=args.ip,
        port=args.port,
        unit_id=args.unit,
        timeout=args.timeout,
        base_address=args.base_address,
    )
    
    if not ctrl.connect():
        if args.json:
            _print_json({'ok': False, 'error': f'could not connect to {args.ip}:{args.port}'})
        sys.exit(1)
    
    # --revert is passed to send_command(duration_s=) at command time
    # (no need for a separate CLI-level timer)
    
    # Handle max-charge/max-discharge flags (convert to power values)
    if args.max_charge:
        args.power = ctrl.RATED_MAX_CHARGE_W
        print(f"Using max charge rate: {args.power}W (from M702 nameplate)")
    elif args.max_discharge:
        args.power = -ctrl.RATED_MAX_DISCHARGE_W
        print(f"Using max discharge rate: {abs(args.power)}W (from M702 nameplate)")
    
    # Handle sequencing before battery control logic
    if args.sequence or args.sequence_file:
        import json
        from franklinwh_modbus.sequencer import SunSpecSequencer
        
        sequence = []
        if args.sequence_file:
            try:
                with open(args.sequence_file, 'r') as f:
                    sequence = json.load(f)
            except Exception as e:
                logger.error(f"Failed to load sequence file: {e}")
                sys.exit(1)
        else:
            try:
                data = json.loads(args.sequence)
                if isinstance(data, list):
                    sequence = data
                elif isinstance(data, dict):
                    if "steps" in data:
                        sequence = data  # {"steps": [...], "cleanup": [...]}
                    elif "writes" in data or "reads" in data:
                        sequence = [data]
                    else:
                        # Treat as single step
                        sequence = [{"name": "Single Step", "writes": data}]
            except json.JSONDecodeError as e:
                logger.error(f"Invalid JSON in --sequence: {e}")
                sys.exit(1)
        
        if args.brief:
            logging.getLogger("franklinwh_modbus.sequencer").setLevel(logging.WARNING)
            
        sequencer = SunSpecSequencer(ctrl.dev, base_address=args.base_address, write_trace=ctrl.write_trace)
        sequencer.verbose = args.verbose
        
        try:
            success = sequencer.run_sequence(sequence, dry_run=args.dry_run)
            sys.exit(0 if success else 1)
        except Exception as e:
            logger.error(f"Sequence execution failed: {e}")
            sys.exit(1)

    try:
        # Health check
        if args.healthcheck:
            health = ctrl.healthcheck()
            if args.json:
                _print_json({'ok': health.healthy, 'healthy': health.healthy,
                             'message': health.message,
                             'recommendations': health.recommendations,
                             'details': health.details or {},
                             'zombie_state': health.zombie_state})
            else:
                print_health(health)
            sys.exit(0 if health.healthy else 1)
        
        # SPAN panel check (local network scan)
        if args.check_span:
            print("\n" + "=" * 60)
            print("  SPAN PANEL CHECK (Local Network)")
            print("=" * 60)
            import urllib.request
            import json as _json
            import ipaddress
            import socket
            import concurrent.futures
            
            agate_ip = args.ip
            print(f"  aGate IP: {agate_ip}")
            
            # Read nameplate for context
            nameplate = ctrl.read_nameplate()
            if nameplate.get('serial'):
                print(f"  aGate SN: {nameplate['serial']}")
            
            # Determine subnet to scan (same /24 as aGate)
            network = ipaddress.IPv4Network(f"{agate_ip}/24", strict=False)
            print(f"  Scanning: {network} for SPAN panels (port 80)...")
            
            def _probe_span_ip(ip_str):
                """Quick probe: is this IP a SPAN panel?"""
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(0.5)
                    result = sock.connect_ex((ip_str, 80))
                    sock.close()
                    if result != 0:
                        return None
                    # Port 80 open — check for SPAN API
                    url = f"http://{ip_str}/api/v1/status"
                    req = urllib.request.Request(url)
                    req.add_header('User-Agent', 'franklinwh-modbus/1.0')
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        data = _json.loads(resp.read().decode())
                        if isinstance(data, dict):
                            # SPAN panels return fields like 'panel', 'system', 'circuits'
                            if any(k in data for k in ['panel', 'circuits', 'feeders', 'grid', 'system']):
                                model = 'SPAN Panel'
                                firmware = None
                                if 'panel' in data and isinstance(data['panel'], dict):
                                    model = data['panel'].get('model', model)
                                    firmware = data['panel'].get('firmwareVersion')
                                elif 'system' in data and isinstance(data['system'], dict):
                                    model = data['system'].get('model', model)
                                    firmware = data['system'].get('firmwareVersion')
                                return {'ip': ip_str, 'model': model, 'firmware': firmware, 'data': data}
                except Exception:
                    pass
                return None
            
            # Parallel scan the /24 subnet (skip network/broadcast/aGate)
            span_found = []
            ips_to_scan = [str(ip) for ip in network.hosts() if str(ip) != agate_ip]
            with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
                futures = {pool.submit(_probe_span_ip, ip): ip for ip in ips_to_scan}
                for future in concurrent.futures.as_completed(futures):
                    result = future.result()
                    if result:
                        span_found.append(result)
            
            # Report results
            print()
            if span_found:
                for span in span_found:
                    print(f"  ✅ SPAN PANEL FOUND: {span['ip']}")
                    print(f"     Model:    {span['model']}")
                    if span.get('firmware'):
                        print(f"     Firmware: {span['firmware']}")
                print()
                print(f"  → SPAN panel on same subnet as aGate ({agate_ip})")
                # Presence of a panel says nothing about writability — only the
                # write test does. Report that and nothing more.
                ext_writable = ctrl._extension_writable
                if ext_writable is True:
                    print(f"  → Extension write test: ✅ WRITES APPLIED")
                elif ext_writable is False:
                    print(f"  → Extension write test: ❌ writes accepted but NOT applied")
                else:
                    print(f"  → Extension write test: ⚠️  Not yet tested")
            else:
                print(f"  — No SPAN panels found on {network}")
                print(f"  → This does not determine whether extension registers")
                print(f"    accept writes; only the write test does.")
            sys.exit(0)
        
        # Check alarms (detailed display)
        if args.check_alarms and args.json:
            alarms = ctrl.read_alarms()
            active = ctrl.active_alarms(alarms) if alarms else []
            _print_json({'ok': bool(alarms), 'alarms': alarms, 'active': active})
            sys.exit(1 if active or not alarms else 0)

        if args.check_alarms:
            print("\n" + "=" * 70)
            print("  ALARM STATUS CHECK")
            print("=" * 70)
            
            alarms = ctrl.read_alarms()
            decoded = alarms.get('decoded', {})
            
            # System alarms
            print(f"\n  System Alarms (Model 701): 0x{alarms['system_alrm']:08X}")
            sys_alarms = decoded.get('system', [])
            if sys_alarms:
                for alarm in sys_alarms:
                    print(f"    ⚠️  {alarm}")
            else:
                print(f"    ✓ None active")
            
            # DC Port alarms
            print(f"\n  DC Port Alarms (Model 714): 0x{alarms['dc_port_alrm']:08X}")
            dc_alarms = decoded.get('dc_port', [])
            if dc_alarms:
                for alarm in dc_alarms:
                    print(f"    ⚠️  {alarm}")
            else:
                print(f"    ✓ None active")
            
            # Solar events
            print(f"\n  Solar Events (Model 502): 0x{alarms.get('solar_evt', 0):08X}")
            solar = decoded.get('solar', [])
            if solar:
                for event in solar:
                    print(f"    ⚠️  {event}")
            else:
                print(f"    ✓ None active")
            
            # Battery status
            print(f"\n  Battery Status: {decoded.get('battery_status', 'UNKNOWN')}")
            if decoded.get('vendor_info'):
                print(f"  Vendor Alarm Info: {decoded['vendor_info']}")
            
            # The CLI's own rule: exit 1 if any alarm is active
            active = ctrl.active_alarms(alarms)
            if active:
                print(f"\n  🚨 ACTIVE ALARMS: {', '.join(active)}")
            else:
                print(f"\n  ✓ No active alarms")
            
            print("=" * 70)
            sys.exit(1 if active else 0)
        
        # Stop control
        if args.stop:
            if ctrl.reset_control_state():
                print("✓ Control released")
                sys.exit(0)
            else:
                print("✗ Failed to release control")
                sys.exit(1)
        
        # Clear alarms
        if args.clear_alarms:
            success, msg = ctrl.clear_alarms()
            if success:
                print(f"✓ {msg}")
                sys.exit(0)
            else:
                print(f"✗ Failed: {msg}")
                sys.exit(1)
        
        # Show status
        if args.status and args.json:
            data = status_data(ctrl)
            ok = bool(data['battery']) and bool(data['grid'])
            _print_json({'ok': ok, **data})
            sys.exit(0 if ok else 1)

        if args.dispatch_status:
            data = ctrl.read_battery_dispatch_status()
            if args.json:
                _print_json({'ok': bool(data), **data})
            elif data:
                print_dispatch_status(data)
            else:
                print("✗ Could not read registers 17010-17027")
            sys.exit(0 if data else 1)

        if args.non_sunspec:
            data = ctrl.read_non_sunspec(include_other=args.detail, include_unknown=args.detail)
            ok = not data['errors']
            if args.json:
                _print_json({'ok': ok, **data})
            else:
                print_non_sunspec(data)
            sys.exit(0 if ok else 1)

        if args.status:
            if args.detail:
                print_status(ctrl)
            else:
                print_status_summary(ctrl)
            sys.exit(0)
        
        # Launch monitor dashboard
        if args.monitor:
            from franklinwh_modbus.monitor import CLIMonitor, MonitorConfig
            
            # Disconnect the controller we just connected (monitor will create its own)
            ctrl.disconnect()
            
            config = MonitorConfig(
                ip_address=args.ip,
                port=args.port,
                unit_id=args.unit,
                refresh_rate=5.0,
                use_rich=True,
                quiet=not args.verbose,  # Monitor implies quiet unless --verbose is used
                theme=args.theme,
                # For the 17000 path (b in the TUI, #188)
                dispatch_duration_s=args.duration,
                dispatch_target_soc=args.target_soc if target_soc_given else None,
            )
            monitor = CLIMonitor(config)
            sys.exit(monitor.run())
        
        # Test extension register writability
        if args.test_extension_write:
            print("\n  Testing Extension Register Writability...")
            print("  " + "─" * 54)
            
            # Force re-test by resetting results and running again
            ctrl._extension_write_results = {
                'tested': False,
                'timestamp': None,
                'ongrid_mode': {'writable': False, 'error': None},
                'self_reserve': {'writable': False, 'error': None},
                'tou_reserve': {'writable': False, 'error': None},
            }
            results = ctrl._test_extension_writability()
            
            print(f"\n  Results:")
            for reg_name in ['ongrid_mode', 'self_reserve', 'tou_reserve']:
                reg_result = results.get(reg_name, {})
                addr = {'ongrid_mode': 15507, 'self_reserve': 15508, 'tou_reserve': 15509}[reg_name]
                if reg_result.get('writable'):
                    print(f"    ✓ {reg_name.replace('_', ' ').title():12} ({addr}): WRITABLE")
                else:
                    err = reg_result.get('error', 'unknown')
                    print(f"    ✗ {reg_name.replace('_', ' ').title():12} ({addr}): READ-ONLY ({err})")
            
            writable_count = sum(1 for k in ['ongrid_mode', 'self_reserve', 'tou_reserve']
                                if results.get(k, {}).get('writable'))
            
            print(f"\n  Summary: {writable_count}/3 registers writable")
            if writable_count == 0:
                print("  Note: extension writes are undocumented; FranklinWH has not documented them as writable")
            elif writable_count < 3:
                print("  Note: Partial write access - some features may be limited")
            else:
                print("  All three writes read back as applied on this unit")
            
            print("")
            sys.exit(0)
        
        # Virtual modes (Software Orchestration)
        if args.vmode:
            # Check for aGate native mode conflicts FIRST (before any control)
            if not args.assume_clean_state:
                state = ctrl.check_state()
                native_mode = state.get('ongrid_mode', 'Unknown')
                conflicts = state.get('conflicts', [])
                battery_activity = state.get('battery_activity', 'Unknown')
                
                # Print startup summary
                print_startup_summary(state, args.vmode, args)
            else:
                # Minimal state read for logging
                state = ctrl.check_state()
                conflicts = []
                print("⚠️  --assume-clean-state: Skipping conflict detection")
            
            # Check if aGate is actively controlling via Cloud API
            if conflicts:
                print("\n🚨 CONFLICTS DETECTED - aGate is actively controlling:")
                for conflict in conflicts:
                    print(f"   • {conflict}")
                
                if not args.reset_on_start:
                    print("\n⚠️  Use --reset-on-start to force takeover")
                    print("⚠️  Or change aGate mode in vendor app first")
                    print("⚠️  Exiting to avoid fighting with aGate control!")
                    sys.exit(1)
                else:
                    print("\n⚠️  --reset-on-start specified, forcing takeover...")
            
            # Check for off-grid condition
            grid_connected = state.get('grid_connected', False)
            connection_state = state.get('connection_state', 'Unknown')
            if not grid_connected and not args.off_grid_permitted:
                print(f"\n🚨 OFF-GRID DETECTED - Grid connection state: {connection_state}")
                print("   Operating without grid connection can be unsafe.")
                print("   Use --off-grid-permitted to explicitly allow off-grid operation.")
                sys.exit(1)
            elif not grid_connected and args.off_grid_permitted:
                print(f"\n⚠️  WARNING: Operating OFF-GRID (connection: {connection_state})")
                print("   --off-grid-permitted specified, continuing...")
            
            # Validate SoC limits before operation (GAP-1, GAP-2 safety)
            current_soc = state.get('soc', 0)
            requested_power = args.power or 0
            is_charge_request = requested_power > 0 or args.vmode in ['self_consumption', 'emergency_backup', 'time_of_use']
            is_discharge_request = requested_power < 0 or args.vmode == 'peak_shave'
            
            # Get effective reserve level for validation
            reserve_info = state.get('effective_reserve', {})
            effective_reserve = reserve_info.get('level')
            
            # Check 1: target_soc for charge modes with reserve validation
            if is_charge_request and args.target_soc:
                is_valid, msg, details = ctrl.validate_soc_safety(
                    target_soc=args.target_soc,
                    current_soc=current_soc,
                    operation='charge'
                )
                if not is_valid and not args.force:
                    print(f"\n🛑 SoC VALIDATION FAILED:")
                    print(f"   {msg}")
                    print(f"   Use --force to override (not recommended).")
                    sys.exit(1)
                elif details.get('warning'):
                    print(f"\n⚠️  {details['warning']}")
            
            # Check 2: max_charge_soc for charge modes
            if is_charge_request and current_soc >= args.max_charge_soc:
                print(f"\n🛑 SoC VALIDATION FAILED:")
                print(f"   Current SoC: {current_soc:.1f}%")
                print(f"   Max Charge SoC: {args.max_charge_soc}%")
                print(f"   Cannot charge - at maximum charge limit.")
                print(f"   Use --force to override (not recommended).")
                sys.exit(1)
            
            # Check 3: min_discharge_soc for discharge modes with reserve validation
            if is_discharge_request:
                # Use provided min_discharge_soc or fall back to effective reserve + margin
                if args.min_discharge_soc:
                    min_discharge = args.min_discharge_soc
                elif effective_reserve:
                    min_discharge = effective_reserve + ctrl.SAFETY_MARGIN_PCT
                else:
                    min_discharge = 20  # Default fallback
                
                # If we have a target_soc for discharge, validate it
                if args.target_soc:
                    is_valid, msg, details = ctrl.validate_soc_safety(
                        target_soc=args.target_soc,
                        current_soc=current_soc,
                        operation='discharge'
                    )
                    if not is_valid and not args.force:
                        print(f"\n🛑 SoC VALIDATION FAILED:")
                        print(f"   {msg}")
                        if effective_reserve:
                            print(f"   Current reserve: {effective_reserve}% (from {reserve_info.get('source', 'unknown')})")
                            print(f"   Minimum operational SoC: {reserve_info.get('min_operational', effective_reserve + 5)}%")
                        print(f"   Use --force to override (not recommended).")
                        sys.exit(1)
                
                # Check current SoC against minimum discharge limit
                if current_soc <= min_discharge and not args.force:
                    print(f"\n🛑 SoC VALIDATION FAILED:")
                    print(f"   Current SoC: {current_soc:.1f}%")
                    print(f"   Min Discharge SoC: {min_discharge}%")
                    if effective_reserve:
                        print(f"   (Reserve: {effective_reserve}% + {ctrl.SAFETY_MARGIN_PCT}% safety margin)")
                    print(f"   Cannot discharge - at minimum discharge limit.")
                    print(f"   Use --force to override (not recommended).")
                    sys.exit(1)
            
        if args.reset_on_start:
            ctrl.reset_control_state()
        
        # --- NATIVE MODE SWITCHING (Register 15507) ---
        if args.mode:
            mode_index = NATIVE_MODE_MAP.get(args.mode)
            if mode_index:
                success, msg = ctrl.set_native_mode(mode_index, dry_run=args.dry_run)
                print(f"Native Mode Switch: {'SUCCESS' if success else 'FAILED'}")
                print(f"Message: {msg}")
                sys.exit(0 if success else 1)
        
        # --- NATIVE SELF-CONSUMPTION RESERVE SWITCHING (Register 15508) ---
        if args.self_reserve is not None:
            success, msg = ctrl.set_self_consumption_reserve(args.self_reserve, dry_run=args.dry_run)
            print(f"Self-Consumption Reserve Change: {'SUCCESS' if success else 'FAILED'}")
            print(f"Message: {msg}")
            sys.exit(0 if success else 1)

        # --- NATIVE TOU RESERVE SWITCHING (Register 15509) ---
        if args.tou_reserve is not None:
            success, msg = ctrl.set_tou_reserve(args.tou_reserve, dry_run=args.dry_run)
            print(f"TOU Reserve Change: {'SUCCESS' if success else 'FAILED'}")
            print(f"Message: {msg}")
            sys.exit(0 if success else 1)
        
        # Virtual modes (Software Orchestration)
        if args.vmode:
            # Create virtual mode controller
            from franklinwh_modbus import VirtualModeController, VirtualMode
            vmc = VirtualModeController(
                ctrl,
                max_charge_soc=args.max_charge_soc,
                min_discharge_soc=args.min_discharge_soc,
                soc_ramp_window=args.soc_ramp_window,
                force_soc_limits=args.force,
            )
            
            # Load schedule if provided
            if args.schedule_file:
                try:
                    schedule = TOUSchedule.from_file(args.schedule_file)
                    vmc.tou = schedule
                    print(f"Loaded schedule: {schedule}")
                except Exception as e:
                    print(f"Error loading schedule: {e}")
                    sys.exit(1)
            
            # Map args to mode parameters
            mode_kwargs = {'target_soc': args.target_soc}
            
            if args.vmode == 'self_consumption':
                mode_kwargs['self_reserve_pct'] = args.reserve
            elif args.vmode == 'emergency_backup':
                mode_kwargs['backup_target_soc'] = args.target_soc
            elif args.vmode == 'peak_shave':
                mode_kwargs['peak_shave_threshold'] = args.threshold
            elif args.vmode == 'manual':
                mode_kwargs['manual_power_w'] = args.power or 0
            elif args.vmode == 'time_of_use' and vmc.tou.is_file_based():
                mode_kwargs['tou_schedule'] = vmc.tou
            
            # Set mode and run
            try:
                vmc.set_mode(VirtualMode(args.vmode), dry_run=args.dry_run, **mode_kwargs)
            except ValueError as e:
                print(f"\n❌ CONFIGURATION ERROR: {e}")
                sys.exit(1)
            
            # Handle dry-run for virtual modes
            if args.dry_run:
                print(f"\n{'='*60}")
                print(f"  DRY RUN: {args.vmode} (Virtual Mode)")
                print(f"  Power: {args.power or 'mode-controlled'}W")
                print(f"  Target SoC: {args.target_soc or 'N/A'}")
                print(f"  Duration: {args.duration or 'unlimited'}s")
                print(f"{'='*60}")
                print(f"\n  Would run orchestration loop...")
                print(f"\n  ✓ Dry run complete - no commands sent")
                sys.exit(0)
            
            print(f"\n{'='*60}")
            print(f"  STARTING: {args.vmode} (Virtual Mode)")
            if args.duration:
                print(f"  DURATION: {args.duration}s")
            print(f"  Press Ctrl+C to stop")
            print(f"{'='*60}")
            
            needs_cleanup = True
            vmc.run_continuous(duration_seconds=args.duration, enable_safety_checks=False)
            sys.exit(0)
        
        # Battery dispatch through registers 17022-17027 (#157): one-shot
        if args.backend == '17000' and args.power is not None:
            cmd = BatteryCommand(power_watts=args.power, mode=ControlMode.WATTS)
            success, msg = ctrl.send_command(
                cmd, dry_run=args.dry_run, backend='17000', duration_s=args.duration,
                target_soc=args.target_soc if target_soc_given and args.power else None)
            print(f"Result: {'SUCCESS' if success else 'FAILED'} - {msg}")
            if success and args.power and not args.dry_run:
                print("The aGate stops at the target SoC or when the device timeout ends.")
                print(f"   Check: franklinwh-modbus -i {args.ip} --dispatch-status")
                print(f"   Stop now: franklinwh-modbus -i {args.ip} --stop")
            one_shot_exit = True
            sys.exit(0 if success else 1)

        # Direct power control (no mode)
        if args.power is not None:
            # Check for conflicts before direct control (unless skipped)
            if not args.assume_clean_state:
                state = ctrl.check_state()
                conflicts = state.get('conflicts', [])
                
                # Separate true conflicts from informational messages
                true_conflicts = [c for c in conflicts if not c.startswith('INFO:')]
                
                if conflicts:
                    print_startup_summary(state, 'manual', args)
                
                if true_conflicts:
                    print("\n🚨 CONFLICTS DETECTED:")
                    for conflict in true_conflicts:
                        print(f"   • {conflict}")
                    
                    if not args.reset_on_start:
                        print("\n⚠️  Use --reset-on-start to force takeover")
                        print("⚠️  Or use --assume-clean-state to skip this check")
                        sys.exit(1)
                    else:
                        print("\n⚠️  --reset-on-start specified, continuing...")
                
                # Check for off-grid condition
                if not state.get('grid_connected', False) and not args.off_grid_permitted:
                    print(f"\n🚨 OFF-GRID DETECTED")
                    print("   Use --off-grid-permitted to allow operation")
                    sys.exit(1)
            
            # Check if we should run continuous mode
            # Continuous if: --loop specified, OR duration specified, OR SoC limits specified
            has_duration = args.duration is not None
            has_soc_limits = (args.max_charge_soc != 100 or args.min_discharge_soc is not None)
            has_target_soc = args.target_soc_auto is not None
            # Treat --target-soc as --target-soc-auto when used with --charge/--discharge AND --loop
            if not has_target_soc and args.target_soc != 100 and args.loop:
                args.target_soc_auto = args.target_soc
                has_target_soc = True
            is_controlling = args.power != 0
            
            if (has_duration or has_soc_limits or (has_target_soc and args.loop)) and is_controlling:
                # Run continuous control with SoC limits or target SoC
                from franklinwh_modbus import VirtualModeController, VirtualMode
                vmc = VirtualModeController(
                    ctrl,
                    max_charge_soc=args.max_charge_soc,
                    min_discharge_soc=20 if args.min_discharge_soc is None else args.min_discharge_soc,
                    soc_ramp_window=args.soc_ramp_window
                )
                vmc.set_mode(VirtualMode.MANUAL, dry_run=args.dry_run, manual_power_w=args.power)
                
                if has_target_soc:
                    # Target SoC auto-stop mode
                    target = args.target_soc_auto
                    is_charge = args.power > 0
                    
                    print(f"\n{'='*60}")
                    print(f"  TARGET SoC MODE")
                    print(f"{'='*60}")
                    print(f"  Power: {args.power}W")
                    print(f"  Target SoC: {target:.1f}%")
                    
                    # Get current SoC and validate target
                    state = ctrl.check_state()
                    current_soc = state.get('soc', 0)
                    
                    # GAP-1, GAP-2: Validate target against reserve levels
                    operation = 'charge' if is_charge else 'discharge'
                    is_valid, msg, details = ctrl.validate_soc_safety(
                        target_soc=target,
                        current_soc=current_soc,
                        operation=operation
                    )
                    
                    if not is_valid and not args.force:
                        print(f"\n  🛑 VALIDATION FAILED:")
                        print(f"     {msg}")
                        reserve_info = state.get('effective_reserve', {})
                        if reserve_info:
                            print(f"     Reserve: {reserve_info.get('level')}% ({reserve_info.get('source')})")
                            print(f"     Min operational: {reserve_info.get('min_operational')}%")
                        print(f"\n  Use --force to override (not recommended)")
                        sys.exit(1)
                    
                    if is_charge and current_soc >= target:
                        print(f"\n  ✓ Already at target (SoC: {current_soc:.1f}% >= {target:.1f}%)")
                        print(f"  No action needed.")
                        sys.exit(0)
                    elif not is_charge and current_soc <= target:
                        print(f"\n  ✓ Already at target (SoC: {current_soc:.1f}% <= {target:.1f}%)")
                        print(f"  No action needed.")
                        sys.exit(0)
                    
                    print(f"  Current SoC: {current_soc:.1f}%")
                    print(f"  Will stop when SoC {'>=' if is_charge else '<='} {target:.1f}%")
                    
                    # Show reserve info if applicable
                    reserve_info = state.get('effective_reserve', {})
                    if reserve_info and not is_charge:
                        print(f"  Reserve Level: {reserve_info.get('level')}% ({reserve_info.get('source')})")
                    
                    # Handle dry-run for target-soc-auto mode
                    if args.dry_run:
                        print(f"\n{'='*60}")
                        print(f"  DRY RUN: Would start monitoring loop")
                        print(f"  - Check SoC every 5 seconds")
                        print(f"  - Stop when SoC {'>=' if is_charge else '<='} {target:.1f}%")
                        if args.duration:
                            print(f"  - Max duration: {args.duration}s")
                        print(f"{'='*60}")
                        print(f"\n  ✓ Dry run complete - no commands sent")
                        sys.exit(0)
                    
                    print(f"\n  Press Ctrl+C to stop manually")
                    print(f"{'='*60}\n")
                    
                    # Custom monitoring loop for target SoC
                    start_time = time.time()
                    check_interval = 5  # Check every 5 seconds
                    
                    try:
                        while True:
                            # Check duration timeout
                            if args.duration and (time.time() - start_time) >= args.duration:
                                print(f"\n⏱️  Duration limit ({args.duration}s) reached")
                                break
                            
                            # Check current SoC
                            status = ctrl.read_battery_status()
                            current_soc = status.get('soc', 0)
                            
                            # Check if target reached
                            if is_charge and current_soc >= target:
                                print(f"\n🎯 TARGET REACHED!")
                                print(f"   SoC: {current_soc:.1f}% (target: {target:.1f}%)")
                                break
                            elif not is_charge and current_soc <= target:
                                print(f"\n🎯 TARGET REACHED!")
                                print(f"   SoC: {current_soc:.1f}% (target: {target:.1f}%)")
                                break
                            
                            # Show progress
                            elapsed = int(time.time() - start_time)
                            print(f"  [{elapsed}s] SoC: {current_soc:.1f}% (target: {target:.1f}%)", end='\r')
                            
                            time.sleep(check_interval)
                            
                    except KeyboardInterrupt:
                        print("\n\nInterrupted by user")
                    
                    # Release control
                    print("\n  Releasing control...")
                    ctrl.reset_control_state()
                    print("  ✓ Control released")
                    sys.exit(0)
                
                # Regular duration/SOC limit mode
                if args.dry_run:
                    print(f"\n{'='*60}")
                    print(f"  DRY RUN: Manual mode with SoC limits")
                    print(f"  Power: {args.power}W")
                    print(f"  Max charge SoC: {args.max_charge_soc}%")
                    print(f"  Min discharge SoC: {vmc.min_discharge_soc}%")
                    if args.duration:
                        print(f"  Duration: {args.duration}s")
                    print(f"{'='*60}")
                    print(f"\n  Would run: vmc.run_continuous(")
                    print(f"      duration_seconds={args.duration},")
                    print(f"      enable_safety_checks=False")
                    print(f"  )")
                    print(f"\n  ✓ Dry run complete - no commands sent")
                    sys.exit(0)
                
                if has_duration:
                    print(f"Running manual mode: {args.power}W for {args.duration}s")
                else:
                    print(f"Running manual mode: {args.power}W until SoC limit reached")
                print(f"  Max charge SoC: {args.max_charge_soc}%")
                print(f"  Min discharge SoC: {vmc.min_discharge_soc}%")
                print("Press Ctrl+C to stop")
                needs_cleanup = True
                vmc.run_continuous(duration_seconds=args.duration, enable_safety_checks=False)
                sys.exit(0)
            else:
                # One-shot command
                revert_s = args.revert if args.revert and args.revert > 0 else None
                cmd = BatteryCommand(power_watts=args.power, mode=ControlMode.WATTS)
                success, msg = ctrl.send_command(cmd, dry_run=args.dry_run)
                print(f"Result: {'SUCCESS' if success else 'FAILED'} - {msg}")
                if success:
                    if revert_s:
                        print(f"⏱️  Auto-revert in {revert_s}s (software timer)")
                        try:
                            for remaining in range(int(revert_s), 0, -1):
                                print(f"\r  ⏱️  Reverting in {remaining}s...  ", end='', flush=True)
                                time.sleep(1)
                            print(f"\r  ⏱️  Timer expired — releasing control...  ")
                            ctrl.reset_control_state()
                            print("✓ Auto-reverted — control released")
                        except KeyboardInterrupt:
                            print("\n  ⚠️  Ctrl+C — releasing control early...")
                            ctrl.reset_control_state()
                            print("✓ Control released (interrupted)")
                    else:
                        print(f"✅ Command will PERSIST until you run --stop")
                        print(f"   To release: python3 tools/franklinwh_cli.py -i {args.ip} --stop")
                one_shot_exit = True
                sys.exit(0 if success else 1)
        
        # No action specified
        parser.print_help()
        
    except KeyboardInterrupt:
        print("\nInterrupted")
    except Exception as e:
        logger.error(f"Runtime error: {e}")
        raise
    finally:
        # Cancel command timer on exit
        ctrl.cancel_command_timer()
        
        # Only reset control state if we were running continuous mode
        # Read-only ops (--status/--healthcheck) and one-shot commands should NOT reset
        if needs_cleanup and not one_shot_exit:
            try:
                ctrl.reset_control_state()
                logger.info("Control released")
            except:
                pass
        ctrl.disconnect()


if __name__ == '__main__':
    main()
