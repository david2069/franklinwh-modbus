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


def quirks_for(firmware: Optional[str], actionable_only: bool = False) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """Observations for one firmware (M1 ``Vr``), keyed by behaviour id.

    Each value is a list of every observation for that firmware, in file order;
    a behaviour can have more than one (e.g. different dates or conditions).

    Returns None for an unknown or empty firmware: unknown is not "no quirks".
    With ``actionable_only``, only 'documented' and 'measured' observations.
    """
    vr = (firmware or '').strip()
    if not vr:
        return None
    out = {}
    for bid, b in load_firmware_quirks()['behaviours'].items():
        for obs in b['observations']:
            if obs['firmware'] == vr and (not actionable_only or obs['status'] in ACTIONABLE):
                out.setdefault(bid, []).append(obs)
    known = {o['firmware'] for b in load_firmware_quirks()['behaviours'].values() for o in b['observations']}
    return out if vr in known else None


_FW_RE = re.compile(r'^V(\d+)R(\d+)B(\d+)D(\d+)$')


def firmware_key(firmware: Optional[str]) -> Optional[Tuple[int, int, int, int]]:
    """(V, R, B, D) as numbers for an aGate firmware such as 'V12R02B60D00', or None (#188)."""
    m = _FW_RE.match((firmware or '').strip().upper())
    return tuple(int(g) for g in m.groups()) if m else None


DISPATCH_BEHAVIOUR = 'disp_battery_dispatch'


def dispatch_support(firmware: Optional[str]) -> Dict[str, Any]:
    """What firmware_quirks.json records about 17000 battery dispatch for one firmware (#188).

    Reports, never decides (the client applies its own rule):
    - tested: this firmware has a measured or documented observation
    - floor: the lowest firmware with such an observation
    - at_or_above_floor: V, R, B, D compared numerically; None when the
      firmware is missing or not in the VxxRxxBxxDxx form
    - observation: that firmware's recorded value, or None
    """
    obs = [o for o in load_firmware_quirks()['behaviours'].get(DISPATCH_BEHAVIOUR, {}).get('observations', [])
           if o['status'] in ACTIONABLE and firmware_key(o['firmware'])]
    floor = min((o['firmware'] for o in obs), key=firmware_key, default=None)
    key = firmware_key(firmware)
    mine = [o for o in obs if key and firmware_key(o['firmware']) == key]
    return {
        'tested': bool(mine),
        'floor': floor,
        'at_or_above_floor': None if key is None or floor is None else key >= firmware_key(floor),
        'observation': mine[0]['value'] if mine else None,
    }
