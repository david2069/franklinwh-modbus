"""A failed reconnect must not leave a half-working controller (#89).

reconnect() set dev = None but kept the models. They still read on their
own sockets, so SunSpec values looked live while the extension block
(solar total, home load, mode, reserves) was missing for hours, logged
only at debug.
"""
import logging
from unittest.mock import MagicMock, patch

import pytest

from franklinwh_modbus import FranklinWHController, ModbusIOError
from tests.unit.test_partial_reads import _m502, _m714, _use


@pytest.fixture
def ctrl():
    with patch('franklinwh_modbus.controller.SUNSPEC_AVAILABLE', True):
        c = FranklinWHController(ip_address='127.0.0.1', timeout=1)
    c.dev = MagicMock()
    c.models = {502: _m502(), 714: _m714()}
    return c


def test_failed_reconnect_drops_device_and_models(ctrl):
    ctrl.dev.client.connect.side_effect = OSError('host unreachable')   # the reopen fails (#205)
    with patch('franklinwh_modbus.controller.SunSpecModbusClientDeviceTCP',
               side_effect=OSError('host unreachable'), create=True), \
         patch('franklinwh_modbus.controller.time.sleep'):
        assert ctrl.reconnect() is False
    assert ctrl.dev is None
    assert ctrl.models == {}


def test_read_after_failed_reconnect_reconnects(ctrl):
    ctrl.dev = None
    models = {502: _m502(), 714: _m714()}

    def reconnect():
        ctrl.dev = MagicMock()
        return True
    with patch.object(ctrl, 'reconnect', side_effect=reconnect) as rc, _use(ctrl, models), \
         patch.object(ctrl, '_read_extension_solar', return_value={'total_solar': 3000}):
        status = ctrl.read_solar_status()
    rc.assert_called_once()
    assert status['extension'] == {'total_solar': 3000}
    assert 'partial' not in status


def test_read_while_still_down_fails_loudly(ctrl):
    ctrl.dev = None
    ctrl.models = {}
    with patch.object(ctrl, 'reconnect', return_value=False):
        assert ctrl.read_solar_status() == {}  # not a fabricated 0 W
        assert ctrl.read_battery_status() == {}
    assert ctrl.consecutive_failures == 2


def test_extension_failure_is_listed_and_warned(ctrl, caplog):
    models = {502: _m502(out_w=1500), 714: _m714()}
    with _use(ctrl, models), \
         patch.object(ctrl, 'read_registers', side_effect=ModbusIOError('timed out', 15500, 14)), \
         caplog.at_level(logging.WARNING):
        status = ctrl.read_solar_status()
    assert status['ac_power_w'] == 1500
    assert 'extension' not in status
    assert status['partial'] == ['extension']
    assert any('extension' in r.getMessage() and 'timed out' in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING)
    assert ctrl.consecutive_failures == 0  # the link is up


def test_extension_recovery_is_logged(ctrl, caplog):
    models = {502: _m502(), 714: _m714()}
    with _use(ctrl, models):
        with patch.object(ctrl, 'read_registers', side_effect=ModbusIOError('timed out', 15500, 14)):
            ctrl.read_solar_status()
        with patch.object(ctrl, '_read_extension_solar', return_value={'total_solar': 0}), \
             caplog.at_level(logging.WARNING):
            status = ctrl.read_solar_status()
    assert 'partial' not in status
    assert any('extension read recovered' in r.getMessage() for r in caplog.records)
