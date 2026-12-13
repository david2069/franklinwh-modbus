"""CLI --non-sunspec (#188). No hardware: the controller is mocked."""
import json
from unittest.mock import MagicMock, patch

import pytest

from franklinwh_modbus.cli import main


def _pt(addr, label, value, units=None, status='measured', symbol=None):
    return {'addr': addr, 'name': f'P{addr}', 'label': label, 'value': value, 'raw': [0],
            'units': units, 'status': status, 'symbol': symbol, 'source': 'extension'}


DATA = {
    'documented_by_franklinwh': False,
    'note': 'FranklinWH does not document these registers; values come from measurement on one site.',
    'firmware': 'V12R02B65D00',
    'battery': [_pt(15021, 'aPower count', 1, status='inferred'),
                _pt(15035, 'State of charge', 55.3, '%'),
                _pt(17010, 'Battery power (+ = discharging)', -998, 'W', 'CONFIRMED'),
                _pt(17014, 'Battery state', 1, status='CONFIRMED', symbol='CHARGING')],
    'dispatch': {'enabled': True, 'mode': 1, 'mode_name': 'Charge', 'power_w': 1000,
                 'timeout_s': 1800, 'target_soc_pct': 95.0, 'battery_power_w': -998,
                 'battery_soc_pct': 55.3, 'battery_state': 1, 'battery_state_name': 'Charging',
                 'support': {'tested': True, 'floor': 'V12R02B60D00', 'at_or_above_floor': True,
                             'observation': 'charge and discharge applied'}},
    'errors': {},
}


@pytest.fixture
def ctrl_cls():
    mock = MagicMock()
    with patch.dict(main.__globals__, {'FranklinWHController': mock}):
        yield mock


def _run(argv, ctrl_cls, data=DATA):
    ctrl = ctrl_cls.return_value
    ctrl.connect.return_value = True
    ctrl.read_non_sunspec.return_value = data
    with pytest.raises(SystemExit) as exc:
        main(['-i', '192.0.2.110', '--no-banner', '--non-sunspec'] + argv)
    return exc.value.code, ctrl


def test_text_output(ctrl_cls, capsys):
    code, ctrl = _run([], ctrl_cls)
    assert code == 0
    ctrl.read_non_sunspec.assert_called_once_with(include_other=False, include_unknown=False)
    out = capsys.readouterr().out
    assert 'FranklinWH does not document these' in out
    assert 'Firmware V12R02B65D00' in out
    assert '55.3 %' in out and '-998 W' in out and 'CHARGING' in out
    assert 'tested (floor V12R02B60D00)' in out
    assert 'Charge, 1000 W' in out and '95 %' in out and '1800 s' in out
    assert 'Other' not in out
    ctrl.send_command.assert_not_called()
    ctrl.reset_control_state.assert_not_called()


def test_detail_asks_for_other_and_unknown(ctrl_cls, capsys):
    data = dict(DATA, other=[_pt(15000, 'Unknown15000', 7, status='unknown')])
    code, ctrl = _run(['--detail'], ctrl_cls, data)
    assert code == 0
    ctrl.read_non_sunspec.assert_called_once_with(include_other=True, include_unknown=True)
    out = capsys.readouterr().out
    assert 'Other' in out and 'Unknown15000' in out


def test_json_is_the_document(ctrl_cls, capsys):
    code, _ = _run(['--json'], ctrl_cls)
    assert code == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc['ok'] is True and doc['documented_by_franklinwh'] is False
    assert doc['dispatch']['support']['floor'] == 'V12R02B60D00'


def test_failed_block_exits_1_and_says_which(ctrl_cls, capsys):
    data = dict(DATA, dispatch={}, errors={'17000': 'exception 2'},
                battery=[_pt(17010, 'Battery power (+ = discharging)', None, 'W', 'CONFIRMED')])
    code, _ = _run([], ctrl_cls, data)
    assert code == 1
    out = capsys.readouterr().out
    assert '17000 block not read' in out and 'Block 17000 not read: exception 2' in out


@pytest.mark.parametrize('support,text', [
    ({'tested': False, 'floor': 'V12R02B60D00', 'at_or_above_floor': True, 'observation': None},
     'not tested; newer than the floor V12R02B60D00'),
    ({'tested': False, 'floor': 'V12R02B60D00', 'at_or_above_floor': False, 'observation': None},
     'below the floor V12R02B60D00'),
    ({'tested': False, 'floor': 'V12R02B60D00', 'at_or_above_floor': None, 'observation': None},
     'unknown (floor V12R02B60D00)'),
])
def test_firmware_support_wording(ctrl_cls, capsys, support, text):
    data = dict(DATA, dispatch=dict(DATA['dispatch'], support=support))
    _run([], ctrl_cls, data)
    assert text in capsys.readouterr().out



def test_refused_block_still_states_firmware_floor(ctrl_cls, capsys):
    """V10: the 17000 block is refused, and the report still says why (#193)."""
    support = {'tested': False, 'floor': 'V12R02B60D00', 'at_or_above_floor': False, 'observation': None}
    data = dict(DATA, firmware='V10R01B04D00', dispatch={}, dispatch_support=support,
                errors={'17000': 'Modbus exception 2'})
    code, _ = _run([], ctrl_cls, data)
    out = capsys.readouterr().out
    assert code == 1
    assert 'below the floor V12R02B60D00' in out and '17000 block not read' in out


def test_ns_is_short_for_non_sunspec(ctrl_cls):
    code, ctrl = _run([], ctrl_cls)
    ctrl_cls.reset_mock()
    ctrl = ctrl_cls.return_value
    ctrl.connect.return_value = True
    ctrl.read_non_sunspec.return_value = DATA
    with pytest.raises(SystemExit) as exc:
        main(['-i', '192.0.2.110', '--no-banner', '--ns'])
    assert exc.value.code == 0
    ctrl.read_non_sunspec.assert_called_once_with(include_other=False, include_unknown=False)
    ctrl.send_command.assert_not_called()
