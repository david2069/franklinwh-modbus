"""TCP connection handling (#180): one connection per call, no leaked sockets,
only transport errors reconnect, and link counters.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sunspec2.modbus.modbus import ModbusClientError, ModbusClientTCP

from franklinwh_modbus import FranklinWHController, ModbusExceptionError
from tests.unit.test_register_io import server  # noqa: F401  (fixture)


def _ctrl(server, persistent):
    with patch('franklinwh_modbus.controller.SUNSPEC_AVAILABLE', True):
        ctrl = FranklinWHController(ip_address='127.0.0.1', unit_id=1, timeout=2,
                                    persistent=persistent)
    client = ModbusClientTCP(slave_id=1, ipaddr='127.0.0.1',
                             ipport=server.server_address[1], timeout=2)
    ctrl.dev = SimpleNamespace(client=client, disconnect=client.disconnect, close=lambda: None,
                               write=client.write)
    ctrl._track_connections()
    return ctrl


def test_not_persistent_one_connection_per_call(server):
    # M1: two requests in one call used to be two TCP connections
    ctrl = _ctrl(server, persistent=False)
    ctrl.read_register_ranges([(15500, 2), (16000, 1)], gap=0)
    assert len(server.requests) == 2
    assert server.connections == 1
    assert ctrl.dev.client.socket is None
    ctrl.read_register_ranges([(15500, 2), (16000, 1)], gap=0)
    assert server.connections == 2


def test_link_stats_count_connections(server):
    ctrl = _ctrl(server, persistent=False)
    for _ in range(3):
        ctrl.read_registers(15507, 1)
    stats = ctrl.link_stats()
    assert stats['connect_attempts'] == stats['connections_opened'] == server.connections == 3
    assert stats['connect_failures'] == stats['timeouts'] == stats['reconnects'] == 0
    stats['reconnects'] = 99   # a copy
    assert ctrl.link_stats()['reconnects'] == 0


def test_link_stats_count_connect_failures(server):
    ctrl = _ctrl(server, persistent=True)
    port = server.server_address[1]
    server.shutdown()
    server.server_close()
    ctrl.dev.client.ipport = port
    with pytest.raises(Exception):
        ctrl.read_registers(15507, 1)
    stats = ctrl.link_stats()
    assert stats['connect_failures'] >= 1
    assert stats['connections_opened'] == 0


def _bare_ctrl():
    with patch('franklinwh_modbus.controller.SUNSPEC_AVAILABLE', True):
        c = FranklinWHController(ip_address='127.0.0.1', timeout=1)
    c.dev = MagicMock()
    return c


@pytest.mark.parametrize('error', [ValueError('bad modbus value'), KeyError('socket'),
                                   RuntimeError('timeout in modbus decode')])
def test_non_transport_errors_do_not_reconnect(error):
    # M4: any message containing 'modbus', 'socket' or 'timeout' used to reconnect (a rescan)
    c = _bare_ctrl()
    with patch.object(c, 'reconnect') as rc:
        with pytest.raises(type(error)):
            c._with_retry(MagicMock(side_effect=error))
    rc.assert_not_called()


@pytest.mark.parametrize('error', [ModbusClientError('Connection error: refused'),
                                   BrokenPipeError(), TimeoutError()])
def test_transport_errors_reconnect(error):
    c = _bare_ctrl()
    op = MagicMock(side_effect=[error, 'ok'])
    with patch.object(c, 'reconnect', return_value=True) as rc:
        assert c._with_retry(op) == 'ok'
    rc.assert_called_once()


def test_exception_response_does_not_reconnect():
    c = _bare_ctrl()
    with patch.object(c, 'reconnect') as rc:
        with pytest.raises(ModbusExceptionError):
            c._with_retry(MagicMock(side_effect=ModbusExceptionError(3, 40319, 3)))
    rc.assert_not_called()


def _use_device(c, dev):
    # Patch the globals the method really uses: another test may re-import the module
    return patch.dict(type(c).connect.__globals__, {'SunSpecModbusClientDeviceTCP':
                                                    MagicMock(return_value=dev)})


def _fake_device(scan_error=None):
    dev = MagicMock()
    dev.client = MagicMock(socket=None)
    dev.models = {}

    def scan(*args, **kwargs):
        dev.client.socket = object()   # scan opened its socket
        if scan_error:
            raise scan_error
    dev.scan.side_effect = scan
    return dev


def test_second_connect_closes_the_first_client():
    # M2: connect() replaced self.dev without closing the old socket
    c = _bare_ctrl()
    old = c.dev
    new = _fake_device()
    with _use_device(c, new), patch.object(c, 'discover_ratings'), patch.object(c, '_check_orphaned_vpp'):
        assert c.connect() is True
    old.disconnect.assert_called()
    assert c.dev is new


def test_failed_scan_closes_its_socket():
    # M3: scan() raises before its own disconnect()
    c = _bare_ctrl()
    c.dev = None
    dev = _fake_device(scan_error=RuntimeError('scan failed'))
    with _use_device(c, dev):
        assert c.connect() is False
    dev.client.disconnect.assert_called()


# #201: connect() is one TCP connection; disconnect() never opens one

def _counting_device():
    dev = _fake_device()
    dev.client.connect.side_effect = lambda *a: setattr(dev.client, 'socket', object())
    dev.client.disconnect.side_effect = lambda *a: setattr(dev.client, 'socket', None)
    dev.connects = dev.client.connect    # _track_connections() wraps client.connect
    return dev


@pytest.mark.parametrize('persistent', [True, False])
def test_connect_is_one_connection(persistent):
    c = _bare_ctrl()
    c.persistent = persistent
    c.dev = None
    dev = _counting_device()
    with _use_device(c, dev), patch.object(c, 'discover_ratings'), patch.object(c, '_check_orphaned_vpp'):
        assert c.connect() is True
    assert dev.connects.call_count == 1
    dev.scan.assert_called_once_with(connect=False)
    assert (dev.client.socket is not None) is persistent


def test_connect_sets_the_base_address_list_not_progress():
    c = _bare_ctrl()
    c.dev = None
    c.base_address = 40000
    dev = _counting_device()
    dev.base_addr_list = [40000, 0, 50000]
    with _use_device(c, dev), patch.object(c, 'discover_ratings'), patch.object(c, '_check_orphaned_vpp'):
        assert c.connect() is True
    assert dev.base_addr_list == [40000, 0, 50000]
    c.base_address = 50000
    dev2 = _counting_device()
    dev2.base_addr_list = [40000, 0, 50000]
    with _use_device(c, dev2), patch.object(c, 'discover_ratings'), patch.object(c, '_check_orphaned_vpp'):
        assert c.connect() is True
    assert dev2.base_addr_list == [50000, 40000, 0]


def test_connect_reads_reuse_the_one_connection():
    # the reads inside connect() run on the scan's socket
    c = _bare_ctrl()
    c.persistent = False
    c.dev = None
    dev = _counting_device()
    seen = []
    with _use_device(c, dev), \
            patch.object(c, 'discover_ratings', side_effect=lambda: seen.append(dev.client.socket)), \
            patch.object(c, '_check_orphaned_vpp', side_effect=lambda: seen.append(dev.client.socket)):
        assert c.connect() is True
    assert all(s is not None for s in seen) and dev.connects.call_count == 1


@pytest.mark.parametrize('persistent', [True, False])
def test_disconnect_does_not_open_a_socket(server, persistent):
    ctrl = _ctrl(server, persistent=persistent)
    ctrl.read_registers(15507, 1)
    ctrl.dev.client.disconnect()          # closed, e.g. by a failed request
    ctrl.disconnect()
    assert server.connections == 1
    assert ctrl.link_stats()['connect_attempts'] == 1
