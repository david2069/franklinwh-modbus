"""CLI --backend 17000 and --dispatch-status (#157). No hardware: the controller is mocked."""
from unittest.mock import MagicMock, patch

import pytest

from franklinwh_modbus.cli import main

STATUS = {
    'enabled': True, 'mode': 1, 'mode_name': 'Charge', 'power_w': 1000,
    'timeout_s': 1800, 'target_soc_pct': 95.0, 'battery_power_w': -998,
    'battery_soc_pct': 54.2, 'battery_state': 1, 'battery_state_name': 'Charging',
}


@pytest.fixture
def ctrl_cls():
    # Patch the globals main() really uses: another test re-imports the module,
    # so a string-path patch can miss (same fix as test_tcp_connections)
    mock = MagicMock()
    with patch.dict(main.__globals__, {'FranklinWHController': mock}):
        yield mock


def _run(argv, ctrl_cls):
    ctrl = ctrl_cls.return_value
    ctrl.connect.return_value = True
    ctrl.send_command.return_value = (True, 'Command Sent (17000): ok')
    ctrl.read_battery_dispatch_status.return_value = STATUS
    with pytest.raises(SystemExit) as exc:
        main(['-i', '192.0.2.110', '--no-banner'] + argv)
    return exc.value.code, ctrl


def test_charge_17000_passes_target_and_duration(ctrl_cls):
    code, ctrl = _run(['--backend', '17000', '--charge', '1000',
                       '--target-soc', '95', '--duration', '1800'], ctrl_cls)
    assert code == 0
    cmd = ctrl.send_command.call_args.args[0]
    assert cmd.power_watts == 1000
    kw = ctrl.send_command.call_args.kwargs
    assert kw['backend'] == '17000' and kw['target_soc'] == 95 and kw['duration_s'] == 1800
    ctrl.check_state.assert_not_called()


def test_discharge_17000_without_target_uses_library_default(ctrl_cls):
    code, ctrl = _run(['--backend', '17000', '--discharge', '2000'], ctrl_cls)
    assert code == 0
    assert ctrl.send_command.call_args.args[0].power_watts == -2000
    kw = ctrl.send_command.call_args.kwargs
    assert kw['target_soc'] is None and kw['duration_s'] is None


def test_standby_17000_releases(ctrl_cls):
    code, ctrl = _run(['--backend', '17000', '--standby', '--target-soc', '50'], ctrl_cls)
    assert code == 0
    assert ctrl.send_command.call_args.args[0].power_watts == 0
    assert ctrl.send_command.call_args.kwargs['target_soc'] is None


def test_refused_command_exits_1(ctrl_cls):
    ctrl = ctrl_cls.return_value
    ctrl.connect.return_value = True
    ctrl.send_command.return_value = (False, 'E005: Charge target refused')
    with pytest.raises(SystemExit) as exc:
        main(['-i', '192.0.2.110', '--no-banner', '--backend', '17000', '--charge', '1000'])
    assert exc.value.code == 1


def test_sunspec_default_unchanged(ctrl_cls):
    code, ctrl = _run(['--charge', '1000', '--assume-clean-state'], ctrl_cls)
    assert code == 0
    assert 'backend' not in ctrl.send_command.call_args.kwargs


@pytest.mark.parametrize('extra', [['--vmode', 'self'], ['--loop'], ['--revert', '60'],
                                   ['--target-soc-auto', '90'], ['--max-charge-soc', '90']])
def test_17000_rejects_software_loop_flags(extra):
    with pytest.raises(SystemExit) as exc:
        main(['-i', '192.0.2.110', '--backend', '17000', '--charge', '1000'] + extra)
    assert exc.value.code == 2


def test_dispatch_status_text(ctrl_cls, capsys):
    code, _ = _run(['--dispatch-status'], ctrl_cls)
    assert code == 0
    out = capsys.readouterr().out
    assert 'Enabled:      yes' in out and 'Target SoC:   95%' in out and 'Charging' in out


def test_dispatch_status_json(ctrl_cls, capsys):
    import json
    code, _ = _run(['--dispatch-status', '--json'], ctrl_cls)
    assert code == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc['ok'] is True and doc['power_w'] == 1000


def test_dispatch_status_read_failure_exits_1(ctrl_cls):
    ctrl = ctrl_cls.return_value
    ctrl.connect.return_value = True
    ctrl.read_battery_dispatch_status.return_value = {}
    with pytest.raises(SystemExit) as exc:
        main(['-i', '192.0.2.110', '--no-banner', '--dispatch-status'])
    assert exc.value.code == 1
