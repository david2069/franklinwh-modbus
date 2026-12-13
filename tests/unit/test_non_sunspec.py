"""Non-SunSpec view: read_non_sunspec() and dispatch_support() (#188).

Runs pysunspec2's real ModbusClientTCP against the in-process Modbus server
from test_register_io, so the block reads and exception responses are real.
"""
from unittest.mock import patch

import pytest

from franklinwh_modbus.firmware_quirks import dispatch_support, firmware_key

from tests.unit.test_register_io import _ctrl, server as _server  # noqa: F401

FW = ', firmware V12R02B65D00'


@pytest.fixture
def server(_server):
    _server.registers.update({a: 0 for a in range(17000, 17100)})
    _server.registers.update({
        15016: 6, 15018: 5000, 15019: 5000, 15021: 1, 15035: 553, 15036: 1000, 16001: 20,
        17001: 1, 17010: 0x10000 - 998, 17011: 2401, 17012: 524, 17013: 553, 17014: 1,
        17044: 13600, 17065: 200,
        17022: 1, 17023: 1, 17024: 1000, 17025: 0, 17026: 1800, 17027: 950,
    })
    return _server


@pytest.fixture
def ctrl(server):
    c = _ctrl(server)
    with patch.object(c, '_firmware_suffix', return_value=FW):
        yield c


def _by_addr(points):
    return {p['addr']: p for p in points}


def test_battery_group_decoded(ctrl):
    r = ctrl.read_non_sunspec()
    b = _by_addr(r['battery'])
    assert [p['addr'] for p in r['battery']] == [a for a, _ in ctrl.NON_SUNSPEC_BATTERY]
    assert b[15021]['value'] == 1 and b[15021]['status'] == 'inferred'
    assert b[17001]['value'] == 1 and b[17001]['status'] == 'GUESS'
    assert b[15035]['value'] == 55.3 and b[15035]['units'] == '%'
    assert b[15036]['value'] == 100.0
    assert b[17010]['value'] == -998 and b[17010]['label'] == 'Battery power (+ = discharging)'
    assert b[17011]['value'] == 240.1 and b[17012]['value'] == 52.4
    assert b[17014]['symbol'] == 'CHARGING' and b[17014]['source'] == '17000'
    assert b[15016]['symbol'] == 'Dispatch (inferred)' and b[15016]['source'] == 'extension'
    assert b[17065]['value'] == 20.0 and b[16001]['value'] == 20
    assert r['documented_by_franklinwh'] is False and 'does not document' in r['note']
    assert r['firmware'] == 'V12R02B65D00' and r['errors'] == {}
    assert 'other' not in r


def test_dispatch_from_same_read(ctrl, server):
    r = ctrl.read_non_sunspec()
    d = r['dispatch']
    assert d['enabled'] and d['mode_name'] == 'Charge' and d['power_w'] == 1000
    assert d['timeout_s'] == 1800 and d['target_soc_pct'] == 95.0
    assert d['support']['tested'] and d['support']['at_or_above_floor']
    assert d['support']['floor'] == 'V12R02B60D00'
    # One read per block that has wanted points; 17000 read once
    reads_17000 = [a for f, a, _ in server.requests if f == 3 and 17000 <= a < 17100]
    assert len(reads_17000) == 1


def test_read_only(ctrl, server):
    ctrl.read_non_sunspec(include_other=True, include_unknown=True)
    assert server.writes == []


def test_failed_block_does_not_hide_others(ctrl, server):
    for a in range(17000, 17100):
        del server.registers[a]
    r = ctrl.read_non_sunspec()
    assert set(r['errors']) == {'17000'}
    b = _by_addr(r['battery'])
    assert b[17010]['value'] is None and b[17010]['raw'] is None
    assert b[15035]['value'] == 55.3 and b[16001]['value'] == 20
    assert r['dispatch'] == {}
    assert r['dispatch_support']['tested'] and r['dispatch_support']['floor'] == 'V12R02B60D00'


def test_other_hides_unknown_unless_asked(ctrl):
    r = ctrl.read_non_sunspec(include_other=True)
    other = _by_addr(r['other'])
    battery = {a for a, _ in ctrl.NON_SUNSPEC_BATTERY}
    assert not battery & set(other)
    assert not set(range(17022, 17028)) & set(other)
    assert 15507 in other and 17053 in other
    assert all(p['status'] not in ('unknown', 'UNKNOWN', 'ZERO') for p in r['other'])
    full = _by_addr(ctrl.read_non_sunspec(include_other=True, include_unknown=True)['other'])
    assert 15000 in full and 17004 in full and set(other) < set(full)


def test_32bit_points_decoded(ctrl, server):
    server.registers.update({15510: 1, 15511: 2})
    r = _by_addr(ctrl.read_non_sunspec(include_other=True)['other'])
    assert r[15510]['value'] == 65538 and r[15510]['raw'] == [1, 2]


def test_points_table_has_no_pads():
    from franklinwh_modbus import FranklinWHController
    pts = FranklinWHController.non_sunspec_points()
    assert 17006 not in pts and 17066 not in pts
    assert pts[17025]['type'] == 'uint32' and pts[17022]['type'] == 'uint16'
    assert pts[17014]['symbols'] == {0: 'STANDBY', 1: 'CHARGING', 2: 'DISCHARGING'}


@pytest.mark.parametrize('fw,tested,above', [
    ('V12R02B60D00', True, True),
    ('V12R02B65D00', True, True),
    ('V12R03B01D00', False, True),
    ('V13R00B00D00', False, True),
    ('V12R02B59D99', False, False),
    ('V10R01B04D00', False, False),
    (None, False, None),
    ('garbage', False, None),
])
def test_dispatch_support(fw, tested, above):
    s = dispatch_support(fw)
    assert s['tested'] is tested and s['at_or_above_floor'] is above
    assert s['floor'] == 'V12R02B60D00'
    assert (s['observation'] is not None) is tested


def test_firmware_key_numeric_order():
    assert firmware_key('V12R02B100D00') > firmware_key('V12R02B65D00')
    assert firmware_key(' v12r02b60d00 ') == (12, 2, 60, 0)
    assert firmware_key('V12R02B60') is None
