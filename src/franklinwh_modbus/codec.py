"""Encode and decode raw Modbus register values (#134). No I/O.

Types: int16, uint16, int32, uint32, float32. 32-bit types use two registers;
word_order='big' means the high word comes first (SunSpec order), 'little'
means the low word comes first. sf is a power-of-ten scale factor, as in
SunSpec: value = raw * 10**sf.
"""
import struct
from typing import List, Optional, Sequence, Union

TYPES = {
    # type: (registers, struct format)
    'int16': (1, '>h'),
    'uint16': (1, '>H'),
    'int32': (2, '>i'),
    'uint32': (2, '>I'),
    'float32': (2, '>f'),
}

# SunSpec "not implemented" values, as raw register words
NOT_IMPLEMENTED = {
    'int16': (0x8000,),
    'uint16': (0xFFFF,),
    'int32': (0x8000, 0x0000),
    'uint32': (0xFFFF, 0xFFFF),
    'float32': (0x7FC0, 0x0000),
}


def size(type_: str) -> int:
    """Number of registers a type uses."""
    return _spec(type_)[0]


def _spec(type_: str):
    try:
        return TYPES[type_]
    except KeyError:
        raise ValueError(f"unknown type {type_!r}; expected one of {sorted(TYPES)}") from None


def _order(words: Sequence[int], word_order: str) -> List[int]:
    if word_order == 'big':
        return list(words)
    if word_order == 'little':
        return list(reversed(words))
    raise ValueError(f"word_order must be 'big' or 'little', not {word_order!r}")


def decode(regs: Sequence[int], type_: str, word_order: str = 'big', sf: int = 0,
           na: bool = False) -> Optional[Union[int, float]]:
    """Decode raw uint16 registers into a value.

    Uses the first size(type_) registers. With na=True, a SunSpec
    "not implemented" value returns None; by default the raw value is kept.
    """
    n, fmt = _spec(type_)
    if len(regs) < n:
        raise ValueError(f"{type_} needs {n} registers, got {len(regs)}")
    words = _order(regs[:n], word_order)
    if na and tuple(words) == NOT_IMPLEMENTED[type_]:
        return None
    value = struct.unpack(fmt, struct.pack(f'>{n}H', *words))[0]
    if sf:
        return value * (10 ** sf)
    return value


def encode(value: Union[int, float], type_: str, word_order: str = 'big',
           sf: int = 0) -> List[int]:
    """Encode a value into raw uint16 registers (raw = value / 10**sf, rounded).

    Raises ValueError if the value doesn't fit the type.
    """
    n, fmt = _spec(type_)
    raw = value / (10 ** sf) if sf else value
    if type_ != 'float32':
        raw = int(round(raw))
    try:
        words = struct.unpack(f'>{n}H', struct.pack(fmt, raw))
    except struct.error as e:
        raise ValueError(f"{value} does not fit {type_} (sf {sf}): {e}") from None
    return _order(words, word_order)
