"""TUI (--monitor) Non-SunSpec: b path, x panel, g target SoC (#188). No hardware or terminal."""
from unittest.mock import MagicMock

import pytest

pytest.importorskip('rich')

from rich.console import Console

from franklinwh_modbus.monitor import CLIMonitor, MonitorConfig

from tests.unit.test_cli_non_sunspec import DATA


@pytest.fixture
def mon():
    m = CLIMonitor(MonitorConfig(ip_address='192.0.2.110', dispatch_duration_s=1800))
    m.controller = MagicMock()
    m.controller.send_command.return_value = (True, 'ok')
    m.controller.is_connected.return_value = True
    m.controller.RATED_MAX_CHARGE_W = 5000
    m.controller.RATED_MAX_DISCHARGE_W = 5000
    m.controller.RATED_MAX_W = 5000
    m.controller.read_non_sunspec.return_value = DATA
    m.controller.read_battery_dispatch_status.return_value = dict(DATA['dispatch'], enabled=False)
    m.data.firmware = 'V12R02B65D00'
    return m


def _keys(m, keys):
    for k in keys:
        assert m._handle_key(k)


def _writes(ctrl):
    return [c[0] for c in ctrl.method_calls
            if c[0] in ('send_command', 'reset_control_state', 'write_registers', 'set_native_mode')]


def _render(renderable) -> str:
    console = Console(width=120, height=50, record=True)
    console.print(renderable)
    return console.export_text()


# --- b: control path ---

def test_b_switches_path_and_writes_nothing(mon):
    _keys(mon, 'b')
    assert mon.backend == '17000'
    _keys(mon, 'b')
    assert mon.backend == 'sunspec'
    assert _writes(mon.controller) == []


@pytest.mark.parametrize('fw,reason', [('', 'firmware not read yet'),
                                       ('V10R01B04D00', 'firmware below V12R02B60D00')])
def test_b_refused_on_firmware(mon, fw, reason):
    mon.data.firmware = fw
    _keys(mon, 'b')
    assert mon.backend == 'sunspec' and reason in mon.command_log[-1]


def test_b_allowed_on_newer_untested_firmware(mon):
    mon.data.firmware = 'V12R03B01D00'
    _keys(mon, 'b')
    assert mon.backend == '17000'


@pytest.mark.parametrize('m704,disp', [(1, False), (0, True)])
def test_b_refused_while_a_command_is_active(mon, m704, disp):
    mon.data.wset_ena = m704
    mon.dispatch_status = {'enabled': disp}
    _keys(mon, 'b')
    assert mon.backend == 'sunspec' and 'Release first (r)' in mon.command_log[-1]
    assert _writes(mon.controller) == []


# --- commands on each path ---

def test_sunspec_path_unchanged(mon):
    _keys(mon, 'c500\r')
    args, kwargs = mon.controller.send_command.call_args
    assert args[0].power_watts == 500 and kwargs == {}


def test_charge_on_17000_path(mon):
    _keys(mon, 'bg95\rc1000\r')
    args, kwargs = mon.controller.send_command.call_args
    assert args[0].power_watts == 1000
    assert kwargs == {'backend': '17000', 'duration_s': 1800, 'target_soc': 95.0}
    assert 'Charge (17000): 1000W' in mon.command_log[-1]


def test_discharge_on_17000_uses_library_default_target(mon):
    _keys(mon, 'bd2000\r')
    args, kwargs = mon.controller.send_command.call_args
    assert args[0].power_watts == -2000 and kwargs['target_soc'] is None


@pytest.mark.parametrize('key,watts', [('m', 5000), ('M', -5000)])
def test_max_on_17000(mon, key, watts):
    mon.controller.RATED_MAX_CHARGE_W = 5000
    mon.controller.RATED_MAX_DISCHARGE_W = 5000
    _keys(mon, 'b' + key)
    args, kwargs = mon.controller.send_command.call_args
    assert args[0].power_watts == watts and kwargs['backend'] == '17000'


def test_s_on_17000_releases(mon):
    _keys(mon, 'bs')
    args, kwargs = mon.controller.send_command.call_args
    assert args[0].power_watts == 0 and kwargs['backend'] == '17000' and kwargs['target_soc'] is None
    assert 'Release 17000 dispatch' in mon.command_log[-1]


def test_plus_minus_on_17000(mon):
    _keys(mon, 'bc1000\r+')
    args, kwargs = mon.controller.send_command.call_args
    assert args[0].power_watts == 1100 and kwargs['backend'] == '17000'


def test_r_releases_both(mon):
    _keys(mon, 'br')
    mon.controller.reset_control_state.assert_called_once_with()


# --- g: target SoC ---

def test_g_needs_17000_path(mon):
    _keys(mon, 'g')
    assert not mon.show_prompt and 'switch path first (b)' in mon.command_log[-1]


@pytest.mark.parametrize('typed,target,log', [('80', 80.0, '80 %'), ('', None, 'library default'),
                                              ('150', None, 'must be 1-100')])
def test_g_sets_target(mon, typed, target, log):
    _keys(mon, 'bg' + typed + '\r')
    assert mon.dispatch_target_soc == target and log in mon.command_log[-1]
    assert _writes(mon.controller) == []


# --- x: panel and reads per tick ---

def test_reads_per_tick(mon):
    mon._fetch_non_sunspec()
    mon.controller.read_non_sunspec.assert_not_called()
    mon.controller.read_battery_dispatch_status.assert_not_called()
    _keys(mon, 'b')
    mon._fetch_non_sunspec()
    mon.controller.read_battery_dispatch_status.assert_called_once()
    _keys(mon, 'x')
    mon._fetch_non_sunspec()
    mon.controller.read_non_sunspec.assert_called_once()
    assert mon.dispatch_status['enabled'] is True
    assert _writes(mon.controller) == []


def test_fetch_never_raises(mon):
    mon.show_non_sunspec = True
    mon.controller.read_non_sunspec.side_effect = OSError('down')
    mon._fetch_non_sunspec()


def test_panel_renders(mon):
    _keys(mon, 'bx')
    mon._fetch_non_sunspec()
    text = _render(mon.render_non_sunspec())
    assert 'Not documented by FranklinWH' in text
    assert '1 aPower' in text and 'SoC 55.3 %' in text and '-998 W CHARGING' in text
    assert 'ENABLED' in text and 'Charge 1000 W' in text and '95 %' in text
    assert 'timeout 1800 s' in text and 'firmware tested' in text
    assert 'g to set' in text


def test_panel_stale_values_after_timeout(mon):
    mon.ns_data = dict(DATA, dispatch=dict(DATA['dispatch'], enabled=False))
    text = _render(mon.render_non_sunspec())
    assert 'left from last dispatch' in text


def test_panel_block_error(mon):
    mon.ns_data = dict(DATA, dispatch={}, errors={'17000': 'exception 2'})
    text = _render(mon.render_non_sunspec())
    assert '17000 block not read' in text and 'Block 17000 not read: exception 2' in text


def test_layouts_and_header(mon):
    text = _render(mon.update_display())
    assert 'SunSpec · Local' in text and '[LIVE]' in text
    _keys(mon, 'bx')
    mon._fetch_non_sunspec()
    text = _render(mon.update_display())
    assert 'Non-SunSpec · Dispatch ACTIVE (r)' in text and '[LIVE]' in text
    assert '[b]' in text and '[g]' in text and '[x]' in text
