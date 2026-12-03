"""CLI output: --status, --healthcheck, --check-alarms as text and --json (#166).

The CLI's own output was never tested, only its argument routing
(test_cli_args.py). These run main() with the controller's reads patched,
and the real command in a subprocess for the stdout/stderr split.
"""
import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from franklinwh_modbus import FranklinWHController, HealthStatus
from franklinwh_modbus import cli
from franklinwh_modbus.constants import DISCLAIMER

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BANNER = 'NOT ENDORSED'
assert BANNER in DISCLAIMER
IP = '192.0.2.110'

READS = {
    'read_nameplate': {'manufacturer': 'FranklinWH', 'model': 'aGate X', 'version': 'V12R02B65D00'},
    'read_battery_status': {'soc': 55.5, 'wh_rating': 13600, 'wh_available': 7500},
    'read_grid_status': {'grid_power_w': 120, 'connection_state': 'Connected',
                         'grid_mode': 'Grid Following', 'ac_type': 'Single-Phase (230V Nominal)',
                         'voltage_v': 240.0},
    'read_solar_status': {'ac_power_w': 0, 'battery_dc_power_w': 1200,
                          'extension': {'total_solar': 0, 'home_load_ext': 1320}},
    'read_control_status': {'wset_enabled': 0, 'wset_pct': 0, 'loc_rem_ctl_name': 'Local'},
    'read_native_mode': {'mode_raw': 2, 'mode_name': 'Self-Consumption', 'self_reserve_pct': 5},
    'get_command_timer_status': {'active': False, 'interval_s': 0},
    'read_alarms': {'system_alrm': 0, 'dc_port_alrm': 0, 'solar_evt': 0,
                    'decoded': {'system': [], 'dc_port': [], 'solar': [], 'battery_status': 'OK'}},
}
HEALTH = HealthStatus(healthy=True, message='HEALTHY', recommendations=['ok'],
                      details={'connection': True, 'soc': 55.5})


@pytest.fixture
def device():
    """The real controller class, with connect and every read patched."""
    patches = [patch.object(FranklinWHController, 'connect', return_value=True),
               patch.object(FranklinWHController, 'healthcheck', return_value=HEALTH),
               patch.object(FranklinWHController, 'active_alarms', return_value=[])]
    patches += [patch.object(FranklinWHController, name, return_value=value)
                for name, value in READS.items()]
    with patch.object(FranklinWHController, '_disclaimer_logged', False):
        for p in patches:
            p.start()
        yield
        for p in patches:
            p.stop()


def run_main(*argv):
    with pytest.raises(SystemExit) as e:
        cli.main(['-i', IP, *argv])
    return e.value.code


@pytest.mark.parametrize('flag', ['--status', '--healthcheck', '--check-alarms'])
def test_json_is_the_only_stdout(device, capsys, flag):
    assert run_main(flag, '--json') == 0
    out = capsys.readouterr().out
    doc = json.loads(out)  # the whole of stdout is one JSON document
    assert doc['ok'] is True
    assert BANNER not in out


def test_status_json_content(device, capsys):
    run_main('--status', '--json')
    doc = json.loads(capsys.readouterr().out)
    assert doc['battery']['soc'] == 55.5
    assert doc['native_mode']['mode_name'] == 'Self-Consumption'
    assert set(doc) >= {'nameplate', 'battery', 'grid', 'solar', 'control', 'native_mode',
                        'command_timer'}


def test_status_json_fails_when_reads_fail(device, capsys):
    with patch.object(FranklinWHController, 'read_battery_status', return_value={}):
        assert run_main('--status', '--json') == 1
    assert json.loads(capsys.readouterr().out)['ok'] is False


def test_alarms_json_lists_active(device, capsys):
    with patch.object(FranklinWHController, 'active_alarms', return_value=['GROUND_FAULT']):
        assert run_main('--check-alarms', '--json') == 1
    assert json.loads(capsys.readouterr().out)['active'] == ['GROUND_FAULT']


def test_text_views_still_print(device, capsys):
    assert run_main('--status') == 0
    assert 'SoC: 56%' in capsys.readouterr().out
    assert run_main('--healthcheck') == 0
    assert 'HEALTH CHECK: HEALTHY' in capsys.readouterr().out
    assert run_main('--check-alarms') == 0
    assert 'No active alarms' in capsys.readouterr().out


def test_json_needs_a_read_command(device, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(['-i', IP, '--stop', '--json'])
    assert e.value.code == 2


def test_no_banner(device, caplog):
    with caplog.at_level('INFO'):
        run_main('--status', '--no-banner')
    assert BANNER not in caplog.text


def test_healthcheck_no_longer_suggests_an_extension_write_test():
    src = open(os.path.join(ROOT, 'src', 'franklinwh_modbus', 'controller.py')).read()
    assert 'Extension write test not completed' not in src


def _cli(*args):
    return subprocess.run([sys.executable, 'tools/franklinwh_cli.py', *args], cwd=ROOT,
                          capture_output=True, text=True, timeout=60)


def test_subprocess_json_on_connect_failure():
    # 192.0.2.0/24 is TEST-NET-1: nothing answers, so connect fails
    r = _cli('-i', '192.0.2.1', '-t', '1', '--status', '--json')
    assert r.returncode == 1
    assert json.loads(r.stdout) == {'ok': False, 'error': 'could not connect to 192.0.2.1:502'}
    assert BANNER in r.stderr  # the notice goes to stderr, never stdout


def test_subprocess_no_banner():
    r = _cli('-i', '192.0.2.1', '-t', '1', '--status', '--json', '--no-banner')
    assert BANNER not in r.stderr and BANNER not in r.stdout


def test_monitor_connect_failure_is_reported(capsys):
    from franklinwh_modbus.monitor import CLIMonitor, MonitorConfig
    mon = CLIMonitor(MonitorConfig(ip_address=IP, port=502, unit_id=1, use_rich=False, quiet=True))
    with patch.object(FranklinWHController, 'connect', return_value=False):
        assert mon.connect() is False
    assert f'could not connect to {IP}:502' in capsys.readouterr().err


def test_version_needs_no_ip(capsys):
    from franklinwh_modbus import __version__
    with pytest.raises(SystemExit) as e:
        cli.create_parser().parse_args(['--version'])
    assert e.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_help_has_no_private_addresses_or_writability_claims(capsys):
    with pytest.raises(SystemExit):
        cli.create_parser().parse_args(['--help'])
    text = capsys.readouterr().out
    assert '192.168.' not in text and 'writability' not in text
