"""#91: firmware_quirks.json is well formed, public-only and loadable."""
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from franklinwh_modbus.firmware_quirks import load_firmware_quirks, quirks_for

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'src' / 'franklinwh_modbus' / 'firmware_quirks.json'
VR = re.compile(r'^V\d+R\d+B\d+D\d+$')
REF = re.compile(r'^(david2069/[\w-]+#\d+|docs/[\w.-]+\.md)$')


def test_schema():
    q = load_firmware_quirks()
    vals = q['values']
    assert q['schema_version'] == 1
    for bid, b in q['behaviours'].items():
        assert re.fullmatch(r'[a-z0-9_]+', bid)
        assert b['point'] and b['description']
        assert b['our_assessment']['value'] in vals['our_assessment'] and b['our_assessment']['basis']
        vp = b['vendor_position']['value']
        assert vp in vals['vendor_position'] or re.fullmatch(r'fixed_in:V\d+R\d+B\d+D\d+', vp)
        assert isinstance(b['library_handling'], dict)
        assert b['observations'], bid
        for o in b['observations']:
            assert VR.match(o['firmware']), (bid, o)
            assert o['status'] in vals['status']
            assert o['site_count'] >= 1 and o['value']
            assert o['refs'] and all(REF.match(r) for r in o['refs']), (bid, o['refs'])
            if 'date' in o:
                assert re.fullmatch(r'\d{4}-\d{2}-\d{2}', o['date'])


def test_doc_refs_exist():
    for b in load_firmware_quirks()['behaviours'].values():
        for o in b['observations']:
            for r in o['refs']:
                if r.startswith('docs/'):
                    assert (ROOT / r).exists(), r


def test_public_only():
    text = DATA.read_text()
    assert not re.search(r'\b(10|172|192)\.\d+\.\d+\.\d+\b', text)       # LAN IPs
    assert not re.search(r'\b[0-9A-F]{20}\b', text)                       # aGate serials
    assert not re.search(r'\b170\d\d\b', text)                            # private extension range
    assert not re.search(r'/Users/|/home/', text)
    assert 'writable' not in text.lower().replace('as writable', '')     # no writability claims


def test_quirks_for():
    v12 = quirks_for('V12R02B60D00')
    assert v12['m704_wset_sign'][0]['value'] == 'positive = discharge'
    # every observation for a firmware is kept, not just the last
    assert len(quirks_for('V10R01B04D00')['ext_15016_status']) == 3   # two reported + the #132 raw scan
    assert quirks_for(' V12R02B60D00 ') == v12
    assert quirks_for('V99R00B00D00') is None    # unknown is not "no quirks"
    assert quirks_for('') is None and quirks_for(None) is None
    v10 = quirks_for('V10R01B04D00', actionable_only=True)
    assert 'm715_controller_heartbeat' not in v10   # reported only


def test_packaged():
    # setuptools needs package-data for the JSON to ship in the wheel
    text = (ROOT / 'pyproject.toml').read_text()   # no tomllib on 3.10
    assert re.search(r'\[tool\.setuptools\.package-data\]\s*franklinwh_modbus = \[[^\]]*"firmware_quirks\.json"', text)


def test_extension_registers_each_have_an_entry():
    # #132: every public extension register 15000-15043 is recorded on its own
    b = load_firmware_quirks()['behaviours']
    own = {15013: 'ext_15013_battery_power', 15016: 'ext_15016_status', 15035: 'ext_15035_soc'}
    # measured by correlation with the SunSpec chain, 2026-11-03 (#132)
    measured = {15003, 15011, 15013, 15025, 15029, 15030, 15033, 15034, 15035}
    # 2026-11-17 run (#132)
    measured_later = {15022: '2026-11-17'}
    # equal to SunSpec ratings on every read; named in EXTENSION_REGISTRY
    named = {15018, 15019, 15020, 15021}
    for a in range(15000, 15044):
        bid = own.get(a, f'ext_{a}')
        assert bid in b, a
        assert b[bid]['mapped'] is (a in measured or a in measured_later or a in named), a
        if a in measured or a in measured_later:
            date = measured_later.get(a, '2026-11-03')
            assert any(o.get('date') == date and o['status'] == 'measured'
                       for o in b[bid]['observations']), a
        fws = {o['firmware'] for o in b[bid]['observations']}
        assert {'V10R01B04D00', 'V12R02B60D00'} <= fws, a
    for bid, v in b.items():
        if bid.startswith('ext_'):
            assert isinstance(v['mapped'], bool), bid


def test_battery_dispatch_entry():
    # Consumers gate the dispatch block on this record; untested firmware has no observation
    for fw in ('V12R02B60D00', 'V12R02B65D00'):
        obs = quirks_for(fw, actionable_only=True)['disp_battery_dispatch']
        assert obs[0]['status'] == 'measured' and 'applied' in obs[0]['value']
    assert 'disp_battery_dispatch' not in quirks_for('V10R01B04D00')


# --- #194: model key and charge_paths ---

from types import SimpleNamespace  # noqa: E402

from franklinwh_modbus.firmware_quirks import (charge_paths, dispatch_support,  # noqa: E402
                                               observation_model)


def test_default_model_is_the_measured_md():
    q = load_firmware_quirks()
    assert q['default_model'] == 'aGate X'
    o = q['behaviours']['m704_wset_sign']['observations'][0]
    assert observation_model(o) == 'aGate X'
    assert observation_model(dict(o, model='aGate X 20')) == 'aGate X 20'


def test_quirks_for_model():
    any_model = quirks_for('V12R02B60D00')
    assert quirks_for('V12R02B60D00', model='aGate X') == any_model
    assert quirks_for('V12R02B60D00', model='  agate   x ') == any_model   # case and spacing ignored
    assert quirks_for('V12R02B60D00', model='Other gateway') is None      # no observations on that model


@pytest.mark.parametrize('fw,model,m704,tested', [
    ('V12R02B60D00', None, False, True),
    ('V12R02B65D00', 'aGate X', False, True),
    ('V10R01B04D00', None, None, False),      # no M704 charge observation: untested
    ('V12R02B65D00', 'Other gateway', None, False),
    (None, None, None, False),
])
def test_charge_paths(fw, model, m704, tested):
    c = charge_paths(fw, model)
    assert c['m704']['available'] is m704
    assert c['17000']['tested'] is tested
    assert c['17000'] == dispatch_support(fw, model)
    if m704 is False:
        assert c['m704']['observation'].startswith('refused') and c['m704']['status'] == 'measured'
        assert c['m704']['refs']


def test_controller_uses_scanned_md_and_vr():
    from franklinwh_modbus import FranklinWHController
    with patch('franklinwh_modbus.controller.SUNSPEC_AVAILABLE', True):
        ctrl = FranklinWHController(ip_address='192.0.2.110')
    m1 = SimpleNamespace(Vr=SimpleNamespace(value='V12R02B65D00'), Md=SimpleNamespace(value='aGate X'))
    with patch.object(ctrl, 'get_model', return_value=m1):
        c = ctrl.charge_paths()
        assert c['firmware'] == 'V12R02B65D00' and c['model'] == 'aGate X'
        assert c['m704']['available'] is False and c['17000']['tested'] is True
        assert ctrl.dispatch_support()['tested'] is True
    m1.Md.value = 'Other gateway'
    with patch.object(ctrl, 'get_model', return_value=m1):
        assert ctrl.charge_paths()['m704']['available'] is None
