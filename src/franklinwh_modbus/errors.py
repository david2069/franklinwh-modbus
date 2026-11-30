"""Errors raised by the register I/O calls (#134).

The status reads (read_battery_status() and the rest) still return {} on
failure; these are raised only by read_registers() and read_register_ranges().
"""
from typing import Optional


class ModbusIOError(Exception):
    """No usable reply: socket error, timeout or a short response."""

    def __init__(self, message: str, address: Optional[int] = None,
                 count: Optional[int] = None):
        super().__init__(message)
        self.address = address
        self.count = count


class ModbusExceptionError(ModbusIOError):
    """The aGate answered with a Modbus exception response.

    code is the Modbus exception code (e.g. 2 illegal data address,
    3 illegal data value).
    """

    def __init__(self, code: int, address: Optional[int] = None,
                 count: Optional[int] = None):
        super().__init__(f"Modbus exception {code} (address {address}, count {count})",
                         address, count)
        self.code = code
