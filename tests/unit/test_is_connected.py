"""is_connected() and virtual-mode cleanup (#71).

is_connected() probed PDU 40071. V10R01B04D00 rejects PDU 40000+ with
exception 2 (QUIRKS, Register Addressing), so it always returned False and
run_continuous() cleanup never called reset_control_state().
"""
import logging
import threading
from unittest.mock import MagicMock, patch

from franklinwh_modbus.modes import VirtualModeController

from tests.unit.test_register_io import _ctrl, server  # noqa: F401 (fixture)


def _with_marker(server):
    # "SunS" at PDU 0, as on the aGate; nothing at 40000+ (exception 2, like V10)
    server.registers.update({0: 0x5375, 1: 0x6E53, 2: 1, 3: 66})


def test_probes_the_marker_where_the_scan_found_it(server):
    _with_marker(server)
    ctrl = _ctrl(server)
    ctrl.dev.base_addr = 0
    assert ctrl.is_connected()
    assert server.requests == [(3, 0, 2)]  # not PDU 40071


def test_falls_back_to_base_address(server):
    _with_marker(server)
    ctrl = _ctrl(server)  # dev has no base_addr
    assert ctrl.base_address == 0
    assert ctrl.is_connected()


def test_false_when_no_marker_or_no_device(server):
    ctrl = _ctrl(server)
    ctrl.dev.base_addr = 15500  # readable, but not "SunS"
    assert not ctrl.is_connected()
    ctrl.dev.base_addr = 40000  # exception 2
    assert not ctrl.is_connected()
    ctrl.dev = None
    assert not ctrl.is_connected()


def _run_and_stop(ctrl_mock):
    vmc = VirtualModeController.__new__(VirtualModeController)
    vmc.ctrl = ctrl_mock
    vmc.max_charge_soc, vmc.min_discharge_soc = 100, 0
    stop = threading.Event()
    stop.set()
    with patch.object(VirtualModeController, 'is_off_grid', return_value=False), \
         patch.object(VirtualModeController, 'tick', return_value=True), \
         patch('franklinwh_modbus.modes.time.sleep'):
        vmc.run_continuous(stop_event=stop)


def test_cleanup_releases_control_even_if_is_connected_says_no(caplog):
    c = MagicMock()
    c.is_connected.return_value = False
    c.reconnect.return_value = False
    c.reset_control_state.return_value = True
    with caplog.at_level(logging.INFO):
        _run_and_stop(c)
    c.reset_control_state.assert_called_once()
    assert 'Control released' in caplog.text
    assert 'Could not release Modbus control' not in caplog.text


def test_cleanup_warns_when_release_fails(caplog):
    c = MagicMock()
    c.is_connected.return_value = True
    c.reset_control_state.return_value = False
    with caplog.at_level(logging.INFO):
        _run_and_stop(c)
    c.reset_control_state.assert_called_once()
    assert 'Could not release Modbus control' in caplog.text
