"""Battery dispatch through registers 17022-17027 (#157).

Runs pysunspec2's real ModbusClientTCP against the in-process Modbus server
from test_register_io, so FC06/FC16 framing, read-back and exception
responses are real.
"""
from unittest.mock import MagicMock, patch

import pytest

from franklinwh_modbus import BatteryCommand, ControlMode
from franklinwh_modbus.register_maps import load_register_map, register_point

from tests.unit.test_register_io import _ctrl, server as _server  # noqa: F401

pytestmark = pytest.mark.real_17000

AT_REST = {17022: 0, 17023: 0, 17024: 0, 17025: 0xFFFF, 17026: 0xFFFF, 17027: 200}
RELEASE = [(17022, [0]), (17023, [0]), (17024, [0]), (17025, [0xFFFF, 0xFFFF]), (17027, [200])]


@pytest.fixture
def server(_server):
    _server.registers.update({a: 0 for a in range(17000, 17100)})
    _server.registers.update(AT_REST)
    _server.registers.update({17010: 0x10000 - 1200, 17013: 553, 17014: 2})
    return _server


@pytest.fixture
def ctrl(server):
    c = _ctrl(server)
    with patch('franklinwh_modbus.controller.time.sleep'), \
         patch.object(c, 'read_battery_status', return_value={'soc': 55.3}):
        yield c
    c.cancel_command_timer()


def _send(ctrl, watts, **kw):
    return ctrl.send_command(BatteryCommand(power_watts=watts), backend='17000', **kw)


def test_charge_write_order_and_frames(ctrl, server):
    ok, msg = _send(ctrl, 1000, target_soc=95)
    assert ok, msg
    assert server.writes == [(17025, [0, 600]), (17027, [950]), (17024, [1000]),
                             (17023, [1]), (17022, [1])]
    funcs = [f for f, a, _ in server.requests if f in (6, 16)]
    assert funcs == [16, 6, 6, 6, 6]
    assert msg.startswith('Command Sent (17000)')


def test_discharge_defaults_to_reserve_plus_margin(ctrl, server):
    # Self-Consumption (15507 = 2), self reserve 8 % -> target 13 %
    ok, msg = _send(ctrl, -5000)
    assert ok, msg
    assert server.registers[17023] == 2 and server.registers[17024] == 5000
    assert server.registers[17027] == 130


def test_discharge_refused_when_reserve_unknown(ctrl, server):
    with patch.object(ctrl, 'get_effective_reserve_level', return_value=(None, 'unknown')):
        ok, msg = _send(ctrl, -2000)
    assert not ok and msg.startswith('E007')
    assert server.writes == []


def test_target_below_reserve_refused(ctrl, server):
    ok, msg = _send(ctrl, -2000, target_soc=9)
    assert not ok
    assert server.writes == []


def test_duration_sets_device_timeout_and_software_timer(ctrl, server):
    ok, _ = _send(ctrl, 1000, duration_s=120)
    assert ok
    assert server.writes[0] == (17025, [0, 120])
    assert ctrl.get_command_timer_status()['active']


def test_device_timeout_is_capped(ctrl, server):
    ok, _ = _send(ctrl, 1000, duration_s=100000)
    assert ok
    assert server.writes[0] == (17025, [1, 20864])  # 86400 s


def test_percent_is_refused_not_converted(ctrl, server):
    cmd = BatteryCommand(mode=ControlMode.W_MAX_PCT, power_pct=50)
    ok, msg = ctrl.send_command(cmd, backend='17000')
    assert not ok and 'not converted' in msg
    assert server.writes == []


def test_zero_watts_releases(ctrl, server):
    server.registers.update({17022: 1, 17023: 1, 17024: 1000, 17027: 950})
    ok, msg = _send(ctrl, 0)
    assert ok, msg
    assert server.writes == RELEASE
    assert all(server.registers[a] == v for a, v in AT_REST.items())


def test_readback_mismatch_releases(ctrl, server):
    server.ignore_writes = {17024}
    ok, msg = _send(ctrl, 1000)
    assert not ok and 'not applied' in msg
    assert server.writes[-5:] == RELEASE
    assert server.registers[17022] == 0


def test_refused_write_releases_and_is_not_retried(ctrl, server):
    server.refuse_writes = {17023}
    ok, msg = _send(ctrl, 1000)
    assert not ok and 'Rejected by the aGate' in msg
    assert [a for a, _ in server.writes].count(17025) == 2  # the command once, then the release
    assert server.writes[-5:] == RELEASE
    assert server.registers[17022] == 0


def test_m704_released_first(ctrl, server):
    m704 = MagicMock()
    m704.WSetEna.value = 1
    with patch.object(ctrl, 'get_model', side_effect=lambda n: m704 if n == 704 else None):
        ok, _ = _send(ctrl, 1000)
    assert ok
    assert m704.WSetEna.value == 0
    m704.WSetEna.write.assert_called_once()


def test_dry_run_writes_nothing(ctrl, server):
    ok, msg = _send(ctrl, 1000, dry_run=True)
    assert ok and msg.startswith('Dry Run')
    assert server.writes == []


def test_backend_arguments(ctrl, server):
    assert ctrl.send_command(BatteryCommand(power_watts=1000), backend='modbus')[0] is False
    ok, msg = ctrl.send_command(BatteryCommand(power_watts=1000), target_soc=90)
    assert not ok and 'target_soc' in msg


def test_release_if_active(ctrl, server):
    assert ctrl._release_17000_if_active() is True
    assert server.writes == []  # already off: nothing written
    server.registers[17022] = 1
    assert ctrl._release_17000_if_active() is True
    assert server.writes == RELEASE


def test_release_restores_stale_values_after_device_timeout(ctrl, server):
    # Measured on V12R02B60D00 (#159): expiry clears 17022 only
    server.registers.update({17022: 0, 17023: 1, 17024: 1500, 17025: 0, 17026: 90, 17027: 120})
    assert ctrl._release_17000_if_active() is True
    assert server.writes == RELEASE
    assert all(server.registers[a] == v for a, v in AT_REST.items())
    ok, msg = _send(ctrl, 0)  # 0 W goes through the same check
    assert ok and server.writes == RELEASE  # already at rest: nothing more written


def test_discharge_target_above_current_soc_refused(ctrl, server):
    # Live test 2026-12-03 (#159): SoC 5.5 %, default target 13 % was written
    with patch.object(ctrl, 'read_battery_status', return_value={'soc': 5.5}):
        ok, msg = _send(ctrl, -2000)
    assert not ok and msg.startswith('E003')
    assert server.writes == []


def test_charge_target_below_current_soc_refused(ctrl, server):
    ok, msg = _send(ctrl, 1000, target_soc=50)
    assert not ok and msg.startswith('E005')
    assert server.writes == []


def test_unknown_soc_refused(ctrl, server):
    with patch.object(ctrl, 'read_battery_status', return_value={}):
        ok, msg = _send(ctrl, 1000, target_soc=95)
    assert not ok and msg.startswith('E008')
    assert server.writes == []


def test_release_when_block_absent(ctrl, server):
    for a in range(17000, 17100):
        server.registers.pop(a)  # reads answer exception 2, as on other firmware
    assert ctrl._release_17000_if_active() is True
    assert server.writes == []


def test_reset_control_state_releases_17000(ctrl, server):
    server.registers[17022] = 1
    m704 = MagicMock()
    m704.WSetEna.value = 0
    m704.WSetPct.value = 0
    with patch.object(ctrl, 'get_model', side_effect=lambda n: m704 if n == 704 else None):
        assert ctrl.reset_control_state() is True
    assert server.registers[17022] == 0


def test_read_battery_dispatch_status(ctrl, server):
    server.registers.update({17022: 1, 17023: 2, 17024: 5000, 17025: 0, 17026: 600, 17027: 130})
    st = ctrl.read_battery_dispatch_status()
    assert st == {
        'enabled': True, 'mode': 2, 'mode_name': 'Discharge', 'power_w': 5000,
        'timeout_s': 600, 'target_soc_pct': 13.0, 'battery_power_w': -1200,
        'battery_soc_pct': 55.3, 'battery_state': 2, 'battery_state_name': 'Discharging',
    }
    assert server.requests == [(3, 17010, 18)]
    server.registers.update(AT_REST)
    assert ctrl.read_battery_dispatch_status()['timeout_s'] is None


def test_register_map():
    m = load_register_map()
    addr = 17000
    for p in m['points']:
        assert p['addr'] == addr, p['name']
        addr += p['size']
    assert addr == 17100
    names = [p['name'] for p in m['points']]
    assert len(names) == len(set(names))
    assert {p['addr'] for p in m['points'] if p['access'] == 'RW'} == {17022, 17023, 17024, 17025, 17027}
    assert register_point(17024)['name'] == 'DispW'
    assert register_point(17026) is None  # inside DispTmOut
    assert 'does not document' in m['desc']
