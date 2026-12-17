"""read_registers / read_register_ranges, the I/O lock and the shared socket (#134).

Runs pysunspec2's real ModbusClientTCP against a small in-process Modbus TCP
server, so framing, splitting, exception responses and reconnects are real.
"""
import json
import socketserver
import struct
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sunspec2.modbus.modbus import ModbusClientTCP

from franklinwh_modbus import (EXTENSION_REGISTRY, FranklinWHController,
                               ModbusExceptionError, ModbusIOError)
from franklinwh_modbus.firmware_quirks import load_firmware_quirks


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        srv = self.server
        with srv.stats_lock:
            srv.connections += 1
        while True:
            hdr = self._recv(7)
            if hdr is None:
                return
            tid, _, length, unit = struct.unpack('>HHHB', hdr)
            self._hdr = (tid, unit)
            pdu = self._recv(length - 1)
            if pdu is None:
                return
            func, addr, count = struct.unpack('>BHH', pdu[:5])
            with srv.stats_lock:
                srv.requests.append((func, addr, count))
                srv.tids.append(tid)
            if func in (6, 16):
                self._write(srv, func, addr, count, pdu)
                continue
            if addr in srv.delay:
                time.sleep(srv.delay[addr])   # a late reply (#191)
                if srv.delay_once:            # only the first request is slow (#205)
                    del srv.delay[addr]
            if addr in srv.cut_frame:
                # Half a reply, then nothing: the stream is cut part-way (#191)
                self.request.sendall(struct.pack('>HHH', tid, 0, 9)[:5])
                continue
            if srv.stale_frame:
                # An unanswered earlier request's reply, ahead of this one (#191)
                self.request.sendall(struct.pack('>HHHBBBH', (tid - 1) & 0xFFFF, 0, 5, unit, 3, 2, 0x7572))
            regs = [srv.registers.get(a) for a in range(addr, addr + count)]
            if func not in (3, 4):
                body = struct.pack('>BB', func | 0x80, 1)
            elif count > 125 or None in regs:
                body = struct.pack('>BB', func | 0x80, 2)
            else:
                body = struct.pack(f'>BB{count}H', func, count * 2,
                                   *[r + (1000 if func == 4 else 0) for r in regs])
            self.request.sendall(struct.pack('>HHHB', tid, 0, len(body) + 1, unit) + body)
            if srv.drop_after_each:
                return

    def _write(self, srv, func, addr, count, pdu):
        # FC06: count is the value. FC16: count registers follow a byte count.
        values = [count] if func == 6 else list(struct.unpack(f'>{count}H', pdu[6:6 + 2 * count]))
        with srv.stats_lock:
            srv.writes.append((addr, values))
        refused = any(a in srv.refuse_writes for a in range(addr, addr + len(values)))
        if refused or any(a not in srv.registers for a in range(addr, addr + len(values))):
            body = struct.pack('>BB', func | 0x80, 3 if refused else 2)
        else:
            for i, v in enumerate(values):
                if addr + i not in srv.ignore_writes:
                    srv.registers[addr + i] = v
            body = pdu[:5]
            if srv.echo_addr:
                body = body[:1] + struct.pack('>H', srv.echo_addr(addr)) + body[3:]
        tid, unit = self._hdr
        self.request.sendall(struct.pack('>HHHB', tid, 0, len(body) + 1, unit) + body)

    def _recv(self, n):
        data = b''
        while len(data) < n:
            chunk = self.request.recv(n - len(data))
            if not chunk:
                return None
            data += chunk
        return data


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@pytest.fixture
def server():
    srv = _Server(('127.0.0.1', 0), _Handler)
    srv.registers = {a: a % 1000 for a in range(15000, 15600)}
    srv.registers.update({a: a % 1000 for a in range(16000, 16003)})
    srv.registers.update({15502: 3000, 15503: 3000, 15506: 1200, 16000: 1234,
                          15507: 2, 15508: 8, 15509: 15})
    srv.connections = 0
    srv.requests = []
    srv.stats_lock = threading.Lock()
    srv.drop_after_each = False
    srv.writes = []
    srv.refuse_writes = set()   # addresses answered with exception 3
    srv.ignore_writes = set()   # addresses that accept a write but keep their value
    srv.delay = {}              # address -> seconds before the reply (#191)
    srv.delay_once = False      # drop the delay after one slow reply (#205)
    srv.tids = []
    srv.cut_frame = set()       # addresses answered with half a header (#191)
    srv.stale_frame = False     # send a reply with the wrong transaction ID first (#191)
    srv.echo_addr = None        # address -> address echoed in a write reply (#191)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _ctrl(server, persistent=True):
    with patch('franklinwh_modbus.controller.SUNSPEC_AVAILABLE', True):
        ctrl = FranklinWHController(ip_address='127.0.0.1', unit_id=1, timeout=2,
                                    persistent=persistent)
    client = ModbusClientTCP(slave_id=1, ipaddr='127.0.0.1',
                             ipport=server.server_address[1], timeout=2)
    ctrl.dev = SimpleNamespace(client=client, disconnect=client.disconnect, close=lambda: None,
                               write=client.write)
    ctrl._open_socket()
    return ctrl


def test_read_holding_and_input(server):
    ctrl = _ctrl(server)
    assert ctrl.read_registers(15507, 3) == [2, 8, 15]
    assert ctrl.read_registers(15507, 1, table='input') == [1002]
    assert [r[0] for r in server.requests] == [3, 4]


def test_read_over_125_is_split(server):
    ctrl = _ctrl(server)
    regs = ctrl.read_registers(15000, 300)
    assert regs == [a % 1000 for a in range(15000, 15300)]
    assert [r[2] for r in server.requests] == [125, 125, 50]


def test_exception_response_carries_code(server):
    ctrl = _ctrl(server)
    with pytest.raises(ModbusExceptionError) as e:
        ctrl.read_registers(40000, 2)
    assert (e.value.code, e.value.address, e.value.count) == (2, 40000, 2)
    # The connection is still usable afterwards
    assert ctrl.read_registers(15508, 1) == [8]


def test_bad_arguments():
    with patch('franklinwh_modbus.controller.SUNSPEC_AVAILABLE', True):
        ctrl = FranklinWHController(ip_address='127.0.0.1')
    with pytest.raises(ModbusIOError):
        ctrl.read_registers(15500, 1)  # not connected
    for args in ((15500, 0), (-1, 1), (65535, 2)):
        with pytest.raises(ValueError):
            ctrl.read_registers(*args)
    with pytest.raises(ValueError):
        ctrl.read_registers(15500, 1, table='coils')


def test_persistent_uses_one_connection(server):
    ctrl = _ctrl(server)
    for _ in range(5):
        ctrl.read_registers(15500, 14)
    assert server.connections == 1
    assert ctrl.dev.client.socket is not None


def test_not_persistent_closes_after_each_call(server):
    ctrl = _ctrl(server, persistent=False)
    ctrl.read_registers(15500, 14)
    assert ctrl.dev.client.socket is None
    ctrl.read_registers(15500, 14)
    assert server.connections == 2


def test_reconnects_once_after_idle_drop(server):
    ctrl = _ctrl(server)
    server.drop_after_each = True  # like the aGate dropping an idle session
    assert ctrl.read_registers(15508, 1) == [8]
    assert ctrl.read_registers(15509, 1) == [15]  # dead socket -> reconnect, retry
    assert server.connections == 2


def test_gives_up_after_one_retry(server):
    ctrl = _ctrl(server)
    port = server.server_address[1]
    server.shutdown()
    server.server_close()
    ctrl.dev.client.socket.close()
    ctrl.dev.client.ipport = port
    with pytest.raises(ModbusIOError) as e:
        ctrl.read_registers(15508, 1)
    assert not isinstance(e.value, ModbusExceptionError)


def test_ranges_are_merged(server):
    ctrl = _ctrl(server)
    got = ctrl.read_register_ranges([(16000, 3), (15500, 14), (15507, 3), (15520, 2)])
    assert set(got) == set(range(15500, 15514)) | {15520, 15521, 16000, 16001, 16002}
    assert got[15507] == 2 and got[16000] == 1234
    # 15500-15513 and 15520-15521 are 6 apart (gap 8): one request; 16000 is another
    assert server.requests == [(3, 15500, 22), (3, 16000, 3)]


def test_ranges_gap_zero_and_split(server):
    ctrl = _ctrl(server)
    ctrl.read_register_ranges([(15500, 14), (15520, 2)], gap=0)
    ctrl.read_register_ranges([(15000, 200)])
    assert server.requests == [(3, 15500, 14), (3, 15520, 2), (3, 15000, 125), (3, 15125, 75)]


def test_concurrent_reads_are_serialised(server):
    ctrl = _ctrl(server)
    errors = []

    def worker(addr):
        try:
            for _ in range(20):
                assert ctrl.read_registers(addr, 5) == [a % 1000 for a in range(addr, addr + 5)]
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(15000 + 10 * i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert server.connections == 1


def test_extension_reads_use_shared_connection(server):
    ctrl = _ctrl(server)
    ext = ctrl._read_extension_solar()
    assert ext['pv_total'] == 3000 and ext['home_load_ext'] == 1234
    assert ctrl.read_native_mode()['tou_reserve_pct'] == 15
    assert server.connections == 1
    assert server.requests == [(3, 15500, 14), (3, 16000, 1), (3, 15507, 3), (3, 16001, 1)]


def test_registry_is_published_and_read_only():
    quirks = load_firmware_quirks()['behaviours']
    for addr, reg in EXTENSION_REGISTRY.items():
        assert reg['access'] == 'R', addr
        assert reg['quirk'] in quirks, addr
        assert reg['status'] in ('measured', 'inferred', 'unknown'), addr
        if reg['status'] == 'measured':
            assert quirks[reg['quirk']]['mapped'] is True, addr
        if reg['status'] == 'unknown':
            assert quirks[reg['quirk']]['mapped'] is False, addr
            assert reg['name'] == f'Unknown{addr}', addr
    json.dumps(EXTENSION_REGISTRY)  # plain data


def test_registry_lists_every_populated_extension_register():
    # 15000-15043 (low words of 32-bit pairs are read with their high word) and 16000-16002
    pair_low = {15007, 15015, 15030, 15034}
    for a in list(range(15000, 15044)) + [16000, 16001, 16002]:
        if a not in pair_low:
            assert a in EXTENSION_REGISTRY, a
    for a in pair_low:
        assert EXTENSION_REGISTRY[a - 1]['type'] in ('int32', 'uint32'), a
