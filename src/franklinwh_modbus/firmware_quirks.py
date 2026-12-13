"""Per-firmware aGate behaviour record (#91).

Reads the packaged ``firmware_quirks.json``. Read-only: nothing here changes
how the controller talks to the aGate.
"""
import json
import re
from importlib import resources
from typing import Any, Dict, List, Optional, Tuple

ACTIONABLE = ('documented', 'measured')

_cache: Optional[Dict[str, Any]] = None


def load_firmware_quirks() -> Dict[str, Any]:
    """Return the whole record (schema, values, behaviours)."""
    global _cache
    if _cache is None:
        text = resources.files(__package__).joinpath('firmware_quirks.json').read_text(encoding='utf-8')
        _cache = json.loads(text)
    return _cache


def _norm_model(model: Optional[str]) -> str:
    return ' '.join((model or '').split()).casefold()


def observation_model(obs: Dict[str, Any]) -> str:
    """The M1 ``Md`` an observation was made on: its 'model', else the file's default_model (#194)."""
    return obs.get('model') or load_firmware_quirks()['default_model']


def _model_matches(obs: Dict[str, Any], model: Optional[str]) -> bool:
    return model is None or _norm_model(observation_model(obs)) == _norm_model(model)


def quirks_for(firmware: Optional[str], actionable_only: bool = False,
               model: Optional[str] = None) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """Observations for one firmware (M1 ``Vr``), keyed by behaviour id.

    Each value is a list of every observation for that firmware, in file order;
    a behaviour can have more than one (e.g. different dates or conditions).

    With ``model`` (M1 ``Md``, e.g. "aGate X"; case and spacing ignored), only
    observations made on that model (#194). Without it, every model, as before.

    Returns None for an unknown or empty firmware, or a model with no
    observations for it: unknown is not "no quirks". With ``actionable_only``,
    only 'documented' and 'measured' observations.
    """
    vr = (firmware or '').strip()
    if not vr:
        return None
    out = {}
    known = False
    for bid, b in load_firmware_quirks()['behaviours'].items():
        for obs in b['observations']:
            if obs['firmware'] != vr or not _model_matches(obs, model):
                continue
            known = True
            if not actionable_only or obs['status'] in ACTIONABLE:
                out.setdefault(bid, []).append(obs)
    return out if known else None


_FW_RE = re.compile(r'^V(\d+)R(\d+)B(\d+)D(\d+)$')


def firmware_key(firmware: Optional[str]) -> Optional[Tuple[int, int, int, int]]:
    """(V, R, B, D) as numbers for an aGate firmware such as 'V12R02B60D00', or None (#188)."""
    m = _FW_RE.match((firmware or '').strip().upper())
    return tuple(int(g) for g in m.groups()) if m else None


DISPATCH_BEHAVIOUR = 'disp_battery_dispatch'


def dispatch_support(firmware: Optional[str], model: Optional[str] = None) -> Dict[str, Any]:
    """What firmware_quirks.json records about 17000 battery dispatch for one firmware (#188).

    With ``model`` (M1 ``Md``), only observations made on that model (#194).
    Reports, never decides (the client applies its own rule):
    - tested: this firmware has a measured or documented observation
    - floor: the lowest firmware with such an observation
    - at_or_above_floor: V, R, B, D compared numerically; None when the
      firmware is missing or not in the VxxRxxBxxDxx form
    - observation: that firmware's recorded value, or None
    """
    obs = [o for o in load_firmware_quirks()['behaviours'].get(DISPATCH_BEHAVIOUR, {}).get('observations', [])
           if o['status'] in ACTIONABLE and firmware_key(o['firmware']) and _model_matches(o, model)]
    floor = min((o['firmware'] for o in obs), key=firmware_key, default=None)
    key = firmware_key(firmware)
    mine = [o for o in obs if key and firmware_key(o['firmware']) == key]
    return {
        'tested': bool(mine),
        'floor': floor,
        'at_or_above_floor': None if key is None or floor is None else key >= firmware_key(floor),
        'observation': mine[0]['value'] if mine else None,
    }


M704_CHARGE_BEHAVIOUR = 'm704_wset_negative_refused'


def _m704_charge(firmware: Optional[str], model: Optional[str]) -> Dict[str, Any]:
    key = firmware_key(firmware)
    obs = [o for o in load_firmware_quirks()['behaviours'].get(M704_CHARGE_BEHAVIOUR, {}).get('observations', [])
           if o['status'] in ACTIONABLE and key and firmware_key(o['firmware']) == key and _model_matches(o, model)]
    if not obs:
        return {'available': None, 'observation': None, 'status': None, 'date': None, 'refs': []}
    o = obs[-1]
    return {'available': not o['value'].lower().startswith('refused'), 'observation': o['value'],
            'status': o['status'], 'date': o.get('date'), 'refs': list(o['refs'])}


def charge_paths(firmware: Optional[str], model: Optional[str] = None) -> Dict[str, Any]:
    """What firmware_quirks.json records about each way to charge the battery (#194).

    Reports, never decides: the client picks a path. For one firmware (M1 ``Vr``)
    and, optionally, one model (M1 ``Md``; None = any model):

    - 'm704': charging through SunSpec Model 704 (a negative WSet).
      'available' is False when the record says the aGate refuses it, True when
      it says it was accepted, None when this firmware has no measured or
      documented observation (untested, not unsupported). With the
      observation's value, status, date and refs.
    - '17000': dispatch_support(firmware, model), the battery dispatch through
      registers 17022-17027, which FranklinWH does not document.
    """
    return {
        'firmware': (firmware or '').strip() or None,
        'model': model,
        'm704': _m704_charge(firmware, model),
        '17000': dispatch_support(firmware, model),
    }
