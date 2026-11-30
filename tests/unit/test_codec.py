"""franklinwh_modbus.codec: encode/decode of raw registers (#134)."""
import math

import pytest

from franklinwh_modbus import codec


@pytest.mark.parametrize('type_, value, regs', [
    ('uint16', 13600, [13600]),
    ('int16', -4998, [0xEC7A]),
    ('int32', -24, [0xFFFF, 0xFFE8]),
    ('uint32', 5964768, [0x005B, 0x03E0]),
    ('float32', 1.5, [0x3FC0, 0x0000]),
])
def test_round_trip(type_, value, regs):
    assert codec.encode(value, type_) == regs
    assert codec.decode(regs, type_) == value


def test_little_word_order():
    assert codec.encode(5964768, 'uint32', word_order='little') == [0x03E0, 0x005B]
    assert codec.decode([0x03E0, 0x005B], 'uint32', word_order='little') == 5964768


def test_scale_factor():
    assert codec.decode([2416], 'uint16', sf=-1) == pytest.approx(241.6)
    assert codec.encode(241.6, 'uint16', sf=-1) == [2416]


def test_not_implemented_kept_unless_asked():
    assert codec.decode([0xFFFF], 'uint16') == 65535
    assert codec.decode([0xFFFF], 'uint16', na=True) is None
    assert codec.decode([0x8000], 'int16', na=True) is None
    assert codec.decode([0xFFFF, 0xFFFF], 'uint32', na=True) is None
    assert codec.decode([0x7FC0, 0x0000], 'float32', na=True) is None
    assert math.isnan(codec.decode([0x7FC0, 0x0000], 'float32'))


def test_errors():
    with pytest.raises(ValueError):
        codec.encode(70000, 'uint16')
    with pytest.raises(ValueError):
        codec.encode(-1, 'uint32')
    with pytest.raises(ValueError):
        codec.decode([1], 'int32')
    with pytest.raises(ValueError):
        codec.decode([1], 'int64')
    with pytest.raises(ValueError):
        codec.decode([1, 2], 'uint32', word_order='middle')


def test_size():
    assert [codec.size(t) for t in ('int16', 'uint16', 'int32', 'uint32', 'float32')] == [1, 1, 2, 2, 2]
