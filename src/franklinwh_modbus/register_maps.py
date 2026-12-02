"""Register maps for FranklinWH registers outside SunSpec (#157). Data only, no I/O.

franklinwh_17000: registers 17000-17099. FranklinWH does not document them;
everything was measured on one site (V12R02B60D00) and is experimental.
"""
import json
from importlib import resources
from typing import Any, Dict, Optional

_cache: Dict[str, Dict[str, Any]] = {}


def load_register_map(name: str = 'franklinwh_17000') -> Dict[str, Any]:
    """Return the whole map (description, status and evidence keys, control notes, points)."""
    if name not in _cache:
        text = resources.files(__package__).joinpath('registers', f'{name}.json').read_text(encoding='utf-8')
        _cache[name] = json.loads(text)
    return _cache[name]


def register_point(addr: int, name: str = 'franklinwh_17000') -> Optional[Dict[str, Any]]:
    """The point that starts at addr, or None."""
    for p in load_register_map(name)['points']:
        if p['addr'] == addr:
            return p
    return None
