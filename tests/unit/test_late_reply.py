"""A late reply must not be taken as the answer to the next request (#191).

Runs pysunspec2's real ModbusClientTCP against the in-process server from
test_register_io, which can delay a reply or send a stale frame first.
"""
import pytest

from franklinwh_modbus import ModbusIOError

from tests.unit.test_register_io import _ctrl, server  # noqa: F401


def _guarded(server, timeout=0.3):
    ctrl = _ctrl(server)
    ctrl._track_connections()
    client = ctrl.dev.client
    client.timeout = timeout
    client.socket.settimeout(timeout)
    return ctrl


def test_late_reply_not_taken_by_next_read(server):
    ctrl = _guarded(server)
    server.delay[15507] = 0.45
    with pytest.raises(ModbusIOError):
        ctrl.read_registers(15507, 3)      # times out; its reply arrives later
    server.delay.clear()
    # Same length as the late reply, so only the transaction or the socket tells them apart
    assert ctrl.read_registers(15100, 3) == [100, 101, 102]
    assert ctrl.read_registers(15508, 1) == [8]


def test_late_reply_not_taken_by_model_read(server):
    ctrl = _guarded(server)
    client = ctrl.dev.client
    server.delay[15507] = 0.45
    with pytest.raises(Exception):
        client.read(15507, 3)              # a SunSpec model read goes through client.read
    server.delay.clear()
    assert list(client.read(15100, 3)) == list(bytes.fromhex('006400650066'))


def test_clean_timeout_keeps_the_socket(server):
    """The aGate serves one session at a time: a new socket could be refused
    while it still answers the old one, so a clean timeout keeps the socket."""
    ctrl = _guarded(server)
    client = ctrl.dev.client
    sock = client.socket
    server.delay[15507] = 0.45
    with pytest.raises(Exception):
        client.read(15507, 1)
    assert client.socket is sock
    server.delay.clear()
    assert list(client.read(15508, 1)) == [0, 8]
    assert ctrl.link_stats()['stale_replies'] == 1


def test_reply_cut_part_way_closes_the_socket(server):
    ctrl = _guarded(server)
    client = ctrl.dev.client
    server.cut_frame.add(15507)
    with pytest.raises(Exception):
        client.read(15507, 1)
    assert client.socket is None


def test_write_ignores_a_late_read_reply(server):
    ctrl = _guarded(server)
    client = ctrl.dev.client
    server.delay[15507] = 0.45
    with pytest.raises(Exception):
        client.read(15507, 3)
    server.delay.clear()
    client.write(15100, bytes.fromhex('0007'))          # FC06
    client.write(15101, bytes.fromhex('00080009'))      # FC16
    assert (server.registers[15100], server.registers[15101], server.registers[15102]) == (7, 8, 9)
    assert ctrl.link_stats()['stale_replies'] == 1


def test_write_exception_keeps_its_code(server):
    ctrl = _guarded(server, timeout=2)
    server.refuse_writes.add(15100)
    with pytest.raises(Exception, match='Modbus exception: 3'):
        ctrl.dev.client.write(15100, bytes.fromhex('0001'))
    assert ctrl.dev.client.socket is not None


def test_stale_frame_is_discarded(server):
    ctrl = _guarded(server, timeout=2)
    server.stale_frame = True
    assert ctrl.read_registers(15507, 3) == [2, 8, 15]
    assert ctrl.read_registers(15100, 1) == [100]
    assert ctrl.link_stats()['stale_replies'] == 2


def test_exception_reply_keeps_the_socket(server):
    ctrl = _guarded(server, timeout=2)
    sock = ctrl.dev.client.socket
    with pytest.raises(Exception):
        ctrl.read_registers(40000, 1)
    assert ctrl.dev.client.socket is sock
    assert ctrl.read_registers(15508, 1) == [8]


def test_each_request_has_its_own_transaction_id(server):
    ctrl = _guarded(server, timeout=2)
    ctrl.read_registers(15507, 1)
    ctrl.read_registers(15508, 1)
    assert len(set(server.tids)) == 2 and 0 not in server.tids


def test_write_reply_with_address_less_40000_is_accepted(server):
    """The aGate echoes 40318 as 318 in a write reply (V12R02B65D00, G2 2026-12-14)."""
    ctrl = _guarded(server, timeout=2)
    client = ctrl.dev.client
    server.registers.update({40318: 1, 40319: 0, 40320: 0})
    server.echo_addr = lambda a: a - 40000 if a >= 40000 else a
    client.write(40318, bytes.fromhex('0000'))          # FC06
    client.write(40319, bytes.fromhex('00010002'))      # FC16
    assert [server.registers[a] for a in (40318, 40319, 40320)] == [0, 1, 2]
    client.write(15100, bytes.fromhex('0007'))          # below 40000: echoed as sent
    assert server.registers[15100] == 7


@pytest.mark.parametrize('data', ['0000', '00010002'])
def test_write_reply_with_another_address_is_refused(server, data):
    ctrl = _guarded(server, timeout=2)
    client = ctrl.dev.client
    server.registers.update({40318: 1, 40319: 0})
    server.echo_addr = lambda a: a + 1
    with pytest.raises(Exception, match='reply does not match the request'):
        client.write(40318, bytes.fromhex(data))
    assert client.socket is None
