"""dispatch_source(): which path is forcing the battery, M704 or 17000 (#197).

The 17000 block and 15016 are read from the in-process Modbus server of
test_register_io; Model 704 is a stand-in with the points it reads.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.unit.test_register_io import _ctrl, server as _server  # noqa: F401


def _m704(ena=0, mod=0, wset=0, pct=0):
    p = lambda v: SimpleNamespace(value=v)  # noqa: E731
    return SimpleNamespace(WSetEna=p(ena), WSetMod=p(mod), WSet=p(wset), WSetPct=p(pct),
                           WSet_SF=p(0), WSetPct_SF=p(0), read=lambda: None)


@pytest.fixture
def server(_server):
    _server.registers.update({a: 0 for a in range(17000, 17100)})
    _server.registers.update({15016: 2, 17022: 0, 17023: 0, 17024: 0, 17025: 0xFFFF,
                              17026: 0xFFFF, 17027: 200})
    return _server


def _source(server, m704=None, writes_before=None):
    c = _ctrl(server)
    with patch.object(c, 'get_model', return_value=m704 if m704 is not None else _m704()):
        r = c.dispatch_source()
    assert server.writes == (writes_before or [])        # read-only
    return r


def test_at_rest(server):
    r = _source(server)
    assert r['kind'] is None and r['mode'] is None and r['w'] is None
    assert r['17000']['enabled'] is False and r['17000']['timeout_s'] is None
    assert r['status_15016'] == {'value': 2, 'symbol': 'Normal', 'status': 'inferred'}
    assert r['errors'] == {}


def test_17000_charge_with_m704_all_zero(server):
    # measured 2026-12-14: M704 reads [0, 0, 0, 0] during a 17000 dispatch
    server.registers.update({15016: 6, 17022: 1, 17023: 1, 17024: 2000, 17025: 0,
                             17026: 180, 17027: 990})
    r = _source(server)
    assert (r['kind'], r['mode'], r['w'], r['target_soc_pct']) == ('17000', 'charge', 2000, 99.0)
    assert r['sunspec'] == {'enabled': False, 'mode': 0, 'w': 0, 'pct': 0}
    assert r['17000']['timeout_s'] == 180
    assert r['status_15016']['symbol'] == 'Dispatch (inferred)'


def test_17000_after_device_timeout_keys_on_17022(server):
    # only 17022 returns to 0; 17023-17027 keep the last command
    server.registers.update({17022: 0, 17023: 2, 17024: 2000, 17025: 0, 17026: 120, 17027: 100})
    r = _source(server)
    assert r['kind'] is None and r['mode'] is None
    assert r['17000']['mode_name'] == 'Discharge'


def test_sunspec_discharge_watts(server):
    r = _source(server, _m704(ena=1, mod=1, wset=1000))
    assert (r['kind'], r['mode'], r['w'], r['target_soc_pct']) == ('sunspec', 'discharge', 1000, None)


def test_sunspec_charge_percent(server):
    c = _ctrl(server)
    with patch.object(c, 'get_model', return_value=_m704(ena=1, mod=0, pct=-50)):
        r = c.dispatch_source()
    assert r['kind'] == 'sunspec' and r['mode'] == 'charge'
    assert r['w'] == 0.5 * c.RATED_MAX_CHARGE_W


def test_both(server):
    server.registers.update({17022: 1, 17023: 2, 17024: 3000})
    r = _source(server, _m704(ena=1, mod=1, wset=-1000))
    assert (r['kind'], r['mode'], r['w']) == ('both', 'charge', 1000)


def test_17000_refused_is_unknown_not_none(server):
    for a in range(17000, 17100):
        del server.registers[a]
    r = _source(server)
    assert r['kind'] == 'unknown' and r['17000'] is None and '17000' in r['errors']


def test_m704_on_while_17000_refused_still_reports_sunspec(server):
    for a in range(17000, 17100):
        del server.registers[a]
    r = _source(server, _m704(ena=1, mod=1, wset=500))
    assert r['kind'] == 'sunspec' and '17000' in r['errors']


def test_m704_missing_is_unknown(server):
    c = _ctrl(server)
    with patch.object(c, 'get_model', return_value=None):
        r = c.dispatch_source()
    assert r['kind'] == 'unknown' and r['sunspec'] is None and 'm704' in r['errors']


def test_m704_missing_but_17000_on_reports_17000(server):
    server.registers.update({17022: 1, 17023: 2, 17024: 2000})
    c = _ctrl(server)
    with patch.object(c, 'get_model', return_value=None):
        r = c.dispatch_source()
    assert (r['kind'], r['mode']) == ('17000', 'discharge')
