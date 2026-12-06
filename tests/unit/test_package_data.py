"""Every data file in the package must ship in the wheel (#141)."""
import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / 'src' / 'franklinwh_modbus'


def _package_data_globs():
    text = (ROOT / 'pyproject.toml').read_text()   # no tomllib on 3.10
    m = re.search(r'\[tool\.setuptools\.package-data\]\s*franklinwh_modbus = \[([^\]]*)\]', text)
    assert m, 'package-data for franklinwh_modbus not found'
    return re.findall(r'"([^"]+)"', m.group(1))


def test_every_json_file_is_package_data():
    globs = _package_data_globs()
    files = [p.relative_to(PKG).as_posix() for p in PKG.rglob('*.json')]
    assert 'modbus_capability.json' in files
    missing = [f for f in files if not any(fnmatch.fnmatch(f, g) for g in globs)]
    assert missing == []
