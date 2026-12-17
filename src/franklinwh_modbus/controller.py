"""
FranklinWH Modbus Battery Manager - Hardware Controller

This module provides the FranklinWHController class for direct Modbus
communication with FranklinWH aGate battery systems.
"""

import functools
import logging
import time
import struct
import threading
import warnings
from typing import Callable, Dict, Any, Optional, Tuple, List, Union

from . import write_trace as _wt
from .errors import ModbusExceptionError, ModbusIOError
from .types import BatteryCommand, ControlMode, HealthStatus, ONGRID_MODES
from .constants import DISCLAIMER, get_pics_enum_desc

logger = logging.getLogger(__name__)

# Try to import sunspec2, fallback to None if not available
try:
    from sunspec2.modbus.client import SunSpecModbusClientDeviceTCP
    SUNSPEC_AVAILABLE = True
except ImportError:
    SunSpecModbusClientDeviceTCP = None
    SUNSPEC_AVAILABLE = False

try:
    from sunspec2.modbus.modbus import (ModbusClientError, ModbusClientException,
                                        ModbusClientTimeout)
except ImportError:
    class ModbusClientError(Exception): pass
    class ModbusClientException(ModbusClientError): pass
    class ModbusClientTimeout(ModbusClientError): pass

# A reply is matched to its request by transaction ID; at most this many
# replies to earlier requests are dropped before giving up (#191)
_MAX_STALE_REPLIES = 8


class _MidFrame(Exception):
    """The connection failed part-way through a reply frame (#191)."""


def _recv_exact(sock, n: int, frame_started: bool) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except TimeoutError as e:
            if frame_started or buf:
                raise _MidFrame(f'timed out part-way through a reply: {e}') from e
            raise
        if not chunk:
            raise _MidFrame('connection closed by the aGate')
        buf += chunk
    return bytes(buf)


def _exchange(client, stats, pdu: bytes, what: str) -> bytes:
    """Send one request PDU and return the reply PDU with the same transaction ID (#191).

    pysunspec2 sends transaction ID 0 and takes whatever reply comes next, so a
    late reply to a timed-out request became the answer to the next request
    (scale factors read as ASCII, counters with a stray word). This numbers each
    request and drops replies to earlier ones.

    A clean timeout (no byte of a reply read) keeps the socket: the late reply
    is dropped when it arrives, and the aGate, which serves one session at a
    time, is not asked for a new one. A timeout part-way through a frame, a
    closed connection or a malformed frame closes the socket, since the stream
    can no longer be split into frames.
    """
    client._fwh_tid = (getattr(client, '_fwh_tid', 0) % 0xFFFF) + 1
    tid = client._fwh_tid
    req = struct.pack('>HHHB', tid, 0, len(pdu) + 1, int(client.slave_id)) + pdu
    try:
        if client.trace_func:
            client.trace_func('> ' + req.hex().upper())
        try:
            client.socket.sendall(req)
        except Exception as e:
            raise ModbusClientError(f'Socket write error: {e}')
        for _ in range(_MAX_STALE_REPLIES + 1):
            rtid, _proto, length = struct.unpack('>HHH', _recv_exact(client.socket, 6, False))
            if not 3 <= length <= 254:
                raise _MidFrame(f'{what}: invalid reply length {length}')
            body = _recv_exact(client.socket, length, True)[1:]    # drop the unit ID
            if client.trace_func:
                client.trace_func('< ' + body.hex().upper())
            if rtid == tid:
                return body
            stats['stale_replies'] += 1
            logger.debug(f"Dropped a reply to an earlier request (transaction {rtid}, "
                         f"expected {tid}) before {what}")
        raise ModbusClientError(f'{what}: no reply with transaction {tid}')
    except _MidFrame as e:
        client.disconnect()
        raise ModbusClientError(f'{what}: {e}') from e
    except TimeoutError:
        raise                       # clean: read() turns it into ModbusClientTimeout
    except Exception:
        client.disconnect()
        raise


def _is_timeout(e: BaseException) -> bool:
    """A clean timeout: no reply in time, possibly wrapped with `raise ... from` (#205).

    Follows __cause__ only: __context__ can hold an earlier, unrelated timeout.
    """
    for _ in range(5):
        if e is None:
            return False
        if isinstance(e, (ModbusClientTimeout, TimeoutError)):
            return True
        e = e.__cause__
    return False


def _reply_matches(client, body: bytes, func: int, expect: bytes, exc_text: str, what: str) -> bytes:
    """Raise for an exception reply or one that does not answer this request."""
    if len(body) >= 2 and body[0] == (func | 0x80):
        raise ModbusClientException(exc_text % body[1])
    if body[0] != func or not expect(body):
        client.disconnect()
        raise ModbusClientError(f'{what}: reply does not match the request '
                                f'(function {body[0]}, {len(body) - 1} bytes)')
    return body


def _checked_tcp_read(client, stats, addr, count, op=3):
    """ModbusClientTCP._read, with the reply matched to the request (#191)."""
    what = f'read {addr} x{count}'
    body = _exchange(client, stats, struct.pack('>BHH', op, int(addr), int(count)), what)
    _reply_matches(client, body, op, lambda b: len(b) == 2 + count * 2 and b[1] == count * 2,
                   'Modbus exception %d: addr: ' + f'{addr} count: {count}', what)
    return body[2:]


def _echo_addr_ok(echo: bytes, addr) -> bool:
    """The address a write reply echoes: the requested one, or, for 40000 and up,
    the requested one minus 40000 (firmware_quirks pdu_40000_write_response_address, #107):
    the aGate echoes 40318 as 318 (V12R02B65D00, measured
    2026-12-14, #191); the transaction ID already ties the reply to the request.
    """
    got, addr = struct.unpack('>H', echo)[0], int(addr)
    return got == addr or (addr >= 40000 and got == addr - 40000)


def _checked_tcp_write(client, stats, addr, data):
    """ModbusClientTCP._write (FC16), with the reply matched to the request (#191)."""
    n = len(data) // 2
    what = f'write {addr} x{n}'
    body = _exchange(client, stats, struct.pack('>BHHB', 16, int(addr), n, len(data)) + bytes(data), what)
    _reply_matches(client, body, 16,
                   lambda b: len(b) == 5 and _echo_addr_ok(b[1:3], addr) and b[3:5] == struct.pack('>H', n),
                   'Modbus exception: %d', what)


def _checked_tcp_write_single(client, stats, addr, data):
    """ModbusClientTCP._write_single (FC06), with the reply matched to the request (#191)."""
    what = f'write {addr} x1'
    pdu = struct.pack('>BH', 6, int(addr)) + bytes(data)
    body = _exchange(client, stats, pdu, what)
    _reply_matches(client, body, 6,
                   lambda b: len(b) == len(pdu) and _echo_addr_ok(b[1:3], addr) and b[3:] == pdu[3:],
                   'Modbus exception: %d', what)


# Cloud API availability flag
CLOUD_API_AVAILABLE = False

# What M701 MnAlrmInfo always reads on V10R01B04D00 and V12R02B60D00: a fixed
# placeholder, not alarm text (#136, firmware_quirks.json m701_mnalrminfo).
MNALRMINFO_PLACEHOLDER = "Manufacturer custom error info"

# Largest read in one request (Modbus limit for FC03/FC04)
MAX_READ_COUNT = 125
SUNS_MARKER = [0x5375, 0x6E53]  # "SunS" at the start of a SunSpec map
_TABLES = {'holding': 3, 'input': 4}


def _io(method):
    """Run a controller method under the I/O lock (#134).

    The lock is re-entrant, so I/O methods may call each other. With
    persistent=False the outermost call opens one socket and closes it when it
    returns, so the whole call is one TCP connection (#180).
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._io_lock:
            self._io_depth += 1
            if self._io_depth == 1:
                # Also when persistent: a failed request closes the socket (#191)
                self._open_socket()
            try:
                return method(self, *args, **kwargs)
            finally:
                self._io_depth -= 1
                if self._io_depth == 0 and not self.persistent:
                    self._close_socket()
    return wrapper


def _sunspec_symbols(model_id: int, point: str, group: Optional[str] = None) -> Dict[int, str]:
    """Symbol names for a point, from the SunSpec model definitions in pysunspec2.

    Returns {value: name}; for a bitfield the value is the bit number. Empty if
    the definitions are unavailable or the point has no symbols.
    """
    try:
        from sunspec2.device import get_model_def
        g = get_model_def(model_id)['group']
        if group:
            g = next(sg for sg in g.get('groups', []) if sg['name'] == group)
        pdef = next(p for p in g['points'] if p['name'] == point)
        return {sym['value']: sym['name'] for sym in pdef.get('symbols', [])}
    except Exception as e:
        logger.debug(f"No SunSpec symbols for {model_id}.{point}: {e}")
        return {}


def _bit_names(value: int, names: Dict[int, str]) -> List[str]:
    """Names of the set bits in value; bits without a name come out as BIT_n."""
    return [names.get(bit, f'BIT_{bit}') for bit in range(32) if value & (1 << bit)]


class _StateDict(dict):
    """check_state() result; warns when the deprecated 'actual_power' is read (#114 A3)."""

    def _warn(self, key):
        if key == 'actual_power':
            warnings.warn("check_state()['actual_power'] is the setpoint, not measured power; "
                          "use 'setpoint_w' or 'measured_dc_w'", DeprecationWarning, stacklevel=3)

    def __getitem__(self, key):
        self._warn(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._warn(key)
        return super().get(key, default)


class FranklinWHController:
    """FranklinWH aGate controller using sunspec2 model-based access."""
    
    _disclaimer_logged = False   # set once per process, see DISCLAIMER

    # FranklinWH manufacturer extension registers (15500+)
    # NOTE: Writes to these are accepted at the protocol level but are not
    # applied on the firmware tested. The cause is not documented by
    # FranklinWH; read-back verification is how the library detects it.
    EXT_BASE = 15500
    EXT_PV_TOTAL = 15502
    EXT_HOME_LOAD = 15506
    EXT_HOME_LOAD_HIRES = 16000       # Undocumented high-res mirror (~1W vs ~100W quantized)
    EXT_ONGRID_MODE = 15507      # 1=Backup, 2=Self-Consumption, 3=TOU
    EXT_SELF_RESERVE = 15508     # Percentage
    EXT_TOU_RESERVE = 15509      # Percentage
    EXT_ACTIVE_RESERVE = 16001   # Undocumented: active mode's reserve (measured V12R02B60D00; #90)
    EB_RESERVE_PCT = 100         # Emergency Backup holds the battery full (16001 = 100 measured; #90)
    
    # Battery dispatch block 17022-17027 (#157). Not documented by FranklinWH;
    # measured on V12R02B60D00 and V12R02B65D00. Used only with backend='17000'.
    DISP_ENA = 17022             # 0 disabled, 1 enabled
    DISP_MOD = 17023             # 1 charge, 2 discharge
    DISP_W = 17024               # power magnitude, W
    DISP_TMOUT = 17025           # uint32 seconds (17025-17026); 0xFFFFFFFF at rest
    DISP_SOC = 17027             # target SoC, 0.1 %; 200 at rest
    DISP_AT_REST = [0, 0, 0, 0xFFFF, 0xFFFF, 200]  # 17022-17027 with no dispatch
    DISP_MODES = {0: 'Not set', 1: 'Charge', 2: 'Discharge', 3: 'Standby'}
    DISP_BATTERY_STATES = {0: 'Standby', 1: 'Charging', 2: 'Discharging'}
    DISP_DEFAULT_TIMEOUT_S = 600  # device timeout when duration_s isn't given
    DISP_MAX_TIMEOUT_S = 86400
    BACKENDS = ('sunspec', '17000')
    
    # Native operating modes (15507), each read on V12R02B60D00 with the app
    # in that mode (#75). No other value has been observed.
    NATIVE_MODES = {
        1: 'Emergency Backup',
        2: 'Self-Consumption',
        3: 'TOU'
    }

    # SunSpec 713 Sta (model_713.json): storage status
    M713_STA_OK = 0
    M713_STA_WARNING = 1
    M713_STA_ERROR = 2
    
    def __init__(
        self,
        ip_address: str,
        port: int = 502,
        unit_id: int = 2,  # FranklinWH default
        timeout: float = 10.0,
        base_address: int = 0,  # sunspec2 uses 0 for auto/scan
        auto_release_orphan: bool = False,  # Release orphaned VPP on connect
        max_charge_w: Optional[float] = None,
        max_discharge_w: Optional[float] = None,
        write_trace: Optional[Callable[['_wt.WriteRecord'], None]] = None,
        persistent: bool = True,
    ):
        if not SUNSPEC_AVAILABLE:
            raise ImportError("sunspec2 package is required. Install with: pip install sunspec2")
        
        # Legal notice, once per process rather than once per controller.
        if not FranklinWHController._disclaimer_logged:
            logger.info(DISCLAIMER)
            FranklinWHController._disclaimer_logged = True
        
        self.ip_address = ip_address
        self.port = port
        self.unit_id = unit_id
        self.timeout = timeout
        self.base_address = base_address
        self.auto_release_orphan = auto_release_orphan
        self._override_max_charge_w = max_charge_w
        self._override_max_discharge_w = max_discharge_w
        self.dev: Optional[SunSpecModbusClientDeviceTCP] = None
        self.models: dict = {}
        # One connection, one request at a time (#134). persistent=True keeps the
        # socket open between calls; False closes it after each call, so other
        # Modbus clients can use the aGate (it takes one client at a time).
        self.persistent = persistent
        self._io_lock = threading.RLock()
        self._io_depth = 0
        # TCP accounting for callers that budget connections to the aGate (#180)
        self._link_stats: Dict[str, int] = dict.fromkeys(
            ('connect_attempts', 'connections_opened', 'connect_failures',
             'timeouts', 'reconnects', 'stale_replies'), 0)
        # The last write that raised, so a refusal can be logged with its frame (#114 A4)
        self._failed_write: Optional[Tuple[int, bytes]] = None
        # Opt-in record of every write and the aGate's reply (#124).
        # write_source is passed through unchanged; the caller decides what it means.
        self.write_trace = write_trace
        self.write_source: Optional[str] = None
        self._point_map: Optional[Dict[int, str]] = None
        
        # I/O health: lets callers tell stale data from an empty read.
        # Read methods return {} on failure; these record why and since when.
        self.last_success_ts: Optional[float] = None
        self.last_error: Optional[str] = None
        self.last_error_ts: Optional[float] = None
        self.consecutive_failures: int = 0
        self._last_failure_warning_ts: float = 0.0
        # Models that failed inside an otherwise successful read: name -> last warning ts
        self._partial_failures: Dict[str, float] = {}
        self._extension_writable: Optional[bool] = None
        
        # Software command timeout (hardware WSetRvrtTms doesn't work)
        self._command_timer: Optional[threading.Timer] = None
        self._command_timer_lock = threading.Lock()
        self._disp17000_warned = False
        
        # Extension register write test results
        self._extension_write_results: Dict[str, Any] = {
            'tested': False,
            'timestamp': None,
            'ongrid_mode': {'writable': False, 'error': None},
            'self_reserve': {'writable': False, 'error': None},
            'tou_reserve': {'writable': False, 'error': None},
        }
        
    @_io
    def connect(self) -> bool:
        """Connect and scan for models: one TCP connection (#201).

        The scan runs on the shared socket. With persistent=False it is closed
        when connect() returns; with persistent=True it stays open.
        """
        with self._io_lock:
            self._io_depth += 1
            try:
                return self._connect()
            finally:
                self._io_depth -= 1
                if self._io_depth == 0 and not self.persistent:
                    self._close_socket()

    def _connect(self) -> bool:
        try:
            # A second connect() must not leave the first client's socket open (#180 M2)
            self.disconnect()
            logger.debug(f"Connecting to {self.ip_address}:{self.port} (unit {self.unit_id})")
            self._scan_new_device()

            numeric_models = [k for k in self.models.keys() if isinstance(k, int)]
            logger.debug(f"Found models: {sorted(numeric_models)}")

            # Verify critical models exist
            required = [704, 713, 701]  # Control, Battery, Grid
            missing = [m for m in required if m not in self.models]
            if missing:
                logger.warning(f"Missing recommended models: {missing}")

            self.discover_ratings()

            # connect() must never write to the device. The extension
            # writability test writes 15507-15509, so it is opt-in only:
            # call test_extension_writability() explicitly.

            # Check for orphaned VPP state from previous session
            self._check_orphaned_vpp()

            return True

        except Exception as e:
            logger.error(f"Connection failed: {e}")
            self._close_socket()
            return False

    def _scan_new_device(self):
        """Create the pysunspec2 device and scan it on one shared socket (#201, #205).

        Used by connect() and reconnect(), so each is one TCP connection.
        """
        self.dev = SunSpecModbusClientDeviceTCP(
            slave_id=self.unit_id,
            ipaddr=self.ip_address,
            ipport=self.port,
            timeout=self.timeout,
        )
        self._track_writes()
        self._track_connections()
        # pysunspec2's scan() takes no base address: it tries base_addr_list.
        # 0 means auto (its default order). Passing the address to scan() put
        # it in `progress`, which cost a failed scan and two connects (#201).
        if self.base_address:
            defaults = list(getattr(self.dev, 'base_addr_list', None) or [40000, 0, 50000])
            self.dev.base_addr_list = [self.base_address] + [a for a in defaults
                                                             if a != self.base_address]
        logger.debug(f"Scanning for SunSpec models (base_addr={self.base_address or 'auto'})...")
        self.dev.client.connect()
        self.dev.scan(connect=False)
        self.models = {
            int(k) if str(k).isdigit() else k: v
            for k, v in self.dev.models.items()
        }

    def _socket_open(self) -> bool:
        client = getattr(self.dev, 'client', None) if self.dev else None
        return getattr(client, 'socket', None) is not None

    def _check_orphaned_vpp(self) -> None:
        """Check if VPP control is active from a previous session.
        
        Reads WSetEna (318) and logs if VPP is active. This is informational
        only — WSetEna=1 is the NORMAL persistent state after any command
        because hardware reversion does not work (PICS Issue 4).
        """
        try:
            m704 = self.get_model(704)
            if not m704:
                return
            m704.read()
            wset_ena = getattr(m704, 'WSetEna', None)
            if wset_ena and wset_ena.value == 1:
                wset_pct = getattr(m704, 'WSetPct', None)
                pct_val = wset_pct.value if wset_pct else '?'
                logger.debug(
                    f"Active VPP state detected: WSetEna=1, WSetPct={pct_val}. "
                    f"This is normal — hardware reversion is cosmetic (PICS Issue 4)."
                )
                if self.auto_release_orphan:
                    logger.debug("auto_release_orphan=True — releasing VPP state")
                    self.reset_control_state()
        except Exception as e:
            logger.debug(f"Orphan check failed (non-critical): {e}")
    
    @_io
    def test_extension_writability(self) -> Dict[str, Any]:
        """
        Test writability of FranklinWH extension registers. WRITES TO THE DEVICE.
        
        Tests OnGridMode (15507), SelfReserve (15508), and TOUReserve (15509)
        by writing a test value (alternate mode, reserve + 1), reading it back
        and restoring the original. On a unit where these registers are
        writable this briefly changes the operating mode and reserves, and a
        dropped connection between write and restore leaves them changed.
        Call only on explicit user request (e.g. CLI --test-extension-write);
        connect() never runs it.
        
        Never raises. Returns dict with test results stored in
        self._extension_write_results.
        """
        import time
        import struct
        self._extension_write_results['timestamp'] = time.time()
        
        if not self.dev or not self.dev.client:
            self._extension_write_results['ongrid_mode']['error'] = 'No connection'
            self._extension_write_results['self_reserve']['error'] = 'No connection'
            self._extension_write_results['tou_reserve']['error'] = 'No connection'
            return self._extension_write_results
        
        client = self.dev.client
        
        # Helper to read registers using raw socket (sunspec2 client doesn't have read_holding_registers)
        def read_regs(addr: int, count: int) -> Optional[list]:
            try:
                client.connect()
                sock = client.socket
                if not sock:
                    return None
                # Modbus TCP request: transaction_id(2), protocol(2), length(2), unit(1), function(1), addr(2), count(2)
                req = struct.pack('>HHHBBHH', 0, 0, 6, self.unit_id, 3, addr, count)
                sock.sendall(req)
                resp = sock.recv(256)
                # Response: transaction_id(2), protocol(2), length(2), unit(1), function(1), byte_count(1), data...
                if len(resp) >= 9 + count * 2:
                    return list(struct.unpack(f'>{count}H', resp[9:9+count*2]))
            except Exception:
                pass
            return None
        
        # Helper to write a single register
        def write_reg(addr: int, value: int) -> bool:
            try:
                client.connect()
                sock = client.socket
                if not sock:
                    return False
                # Modbus TCP write request
                resp = self._fc06(sock, addr, value)
                return len(resp) >= 12
            except Exception:
                return False
        
        # Test 1: OnGridMode (15507)
        # Test: read -> write Self-Consumption (2) -> verify -> restore original
        try:
            regs = read_regs(self.EXT_ONGRID_MODE, 1)
            original = regs[0] if regs else None
            if original is None:
                self._extension_write_results['ongrid_mode']['error'] = 'Read failed'
            elif original not in (0, 1, 2, 3):
                self._extension_write_results['ongrid_mode']['error'] = f'Invalid value: {original}'
            else:
                # Try to write Self-Consumption mode (2)
                test_value = 2 if original != 2 else 1  # Use 2 or alternate with 1
                if write_reg(self.EXT_ONGRID_MODE, test_value):
                    # Verify write
                    time.sleep(0.1)
                    verified_regs = read_regs(self.EXT_ONGRID_MODE, 1)
                    verified = verified_regs[0] if verified_regs else None
                    if verified == test_value:
                        self._extension_write_results['ongrid_mode']['writable'] = True
                        # Restore original
                        write_reg(self.EXT_ONGRID_MODE, original)
                    else:
                        self._extension_write_results['ongrid_mode']['error'] = 'Verify failed (read-only?)'
                else:
                    self._extension_write_results['ongrid_mode']['error'] = 'Write accepted but not applied'
        except Exception as e:
            self._extension_write_results['ongrid_mode']['error'] = str(e)[:50]
        
        # Test 2: SelfReserve (15508)
        # Test: read -> write +1 -> verify -> restore
        try:
            regs = read_regs(self.EXT_SELF_RESERVE, 1)
            original = regs[0] if regs else None
            if original is None:
                self._extension_write_results['self_reserve']['error'] = 'Read failed'
            elif not (0 <= original <= 100):
                self._extension_write_results['self_reserve']['error'] = f'Invalid value: {original}'
            else:
                # Try to write +1 (wrap at 100)
                test_value = (original + 1) % 101
                if write_reg(self.EXT_SELF_RESERVE, test_value):
                    time.sleep(0.1)
                    verified_regs = read_regs(self.EXT_SELF_RESERVE, 1)
                    verified = verified_regs[0] if verified_regs else None
                    if verified == test_value:
                        self._extension_write_results['self_reserve']['writable'] = True
                        write_reg(self.EXT_SELF_RESERVE, original)
                    else:
                        self._extension_write_results['self_reserve']['error'] = 'Verify failed (read-only?)'
                else:
                    self._extension_write_results['self_reserve']['error'] = 'Write accepted but not applied'
        except Exception as e:
            self._extension_write_results['self_reserve']['error'] = str(e)[:50]
        
        # Test 3: TOUReserve (15509)
        # Test: read -> write +1 -> verify -> restore
        try:
            regs = read_regs(self.EXT_TOU_RESERVE, 1)
            original = regs[0] if regs else None
            if original is None:
                self._extension_write_results['tou_reserve']['error'] = 'Read failed'
            elif not (0 <= original <= 100):
                self._extension_write_results['tou_reserve']['error'] = f'Invalid value: {original}'
            else:
                test_value = (original + 1) % 101
                if write_reg(self.EXT_TOU_RESERVE, test_value):
                    time.sleep(0.1)
                    verified_regs = read_regs(self.EXT_TOU_RESERVE, 1)
                    verified = verified_regs[0] if verified_regs else None
                    if verified == test_value:
                        self._extension_write_results['tou_reserve']['writable'] = True
                        write_reg(self.EXT_TOU_RESERVE, original)
                    else:
                        self._extension_write_results['tou_reserve']['error'] = 'Verify failed (read-only?)'
                else:
                    self._extension_write_results['tou_reserve']['error'] = 'Write accepted but not applied'
        except Exception as e:
            self._extension_write_results['tou_reserve']['error'] = str(e)[:50]
        
        self._extension_write_results['tested'] = True
        
        # Log summary
        writable_count = sum(1 for k in ['ongrid_mode', 'self_reserve', 'tou_reserve'] 
                            if self._extension_write_results[k]['writable'])
        if writable_count == 3:
            logger.debug("Extension registers: FULL WRITE ACCESS (OnGridMode + Reserves)")
        elif writable_count > 0:
            writable_regs = [k for k in ['ongrid_mode', 'self_reserve', 'tou_reserve'] 
                           if self._extension_write_results[k]['writable']]
            logger.debug(f"Extension registers: PARTIAL WRITE ACCESS ({', '.join(writable_regs)})")
        else:
            logger.debug("Extension registers: READ-ONLY (writes accepted but not applied)")
        
        return self._extension_write_results
    
    # Backward-compatible name used by tools/
    _test_extension_writability = test_extension_writability
    
    def get_extension_write_status(self) -> Dict[str, Any]:
        """Get the results of the extension write test."""
        return self._extension_write_results.copy()
    
    def disconnect(self):
        """Close connection.

        Takes the I/O lock but never opens a socket just to close it (#201).
        """
        with self._io_lock:
            self._disconnect()

    def _disconnect(self):
        if self.dev:
            # pysunspec2's TCP close() is a no-op; disconnect() closes the socket.
            # Without it a raw-socket read leaves the aGate's one session held (#138).
            for close in (self.dev.disconnect, self.dev.close):
                try:
                    close()
                except Exception:
                    pass
            self.dev = None
            logger.debug("Disconnected")
    
    def _open_socket(self):
        """Open the shared socket, so every request reuses it (#134, #180).

        With persistent=False the outermost I/O call closes it again.
        """
        client = getattr(self.dev, 'client', None) if self.dev else None
        if client is None or getattr(client, 'socket', None) is not None:
            return
        try:
            self.dev.client.connect()
        except Exception as e:
            # The scan or the next read reports the failure
            logger.debug(f"Could not open the Modbus socket: {e}")

    def _close_socket(self):
        """Close the shared socket, keeping the scanned models (#134)."""
        client = getattr(self.dev, 'client', None) if self.dev else None
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass

    @_io
    def read_registers(self, addr: int, count: int, table: str = 'holding') -> List[int]:
        """Read raw registers: FC03 (table='holding') or FC04 (table='input') (#134).

        addr is a PDU address (base 0), as everywhere in this library. Reads
        over 125 registers are split. Returns raw uint16 values; decode them
        with franklinwh_modbus.codec.

        Raises ModbusExceptionError (with .code) when the aGate answers with
        an exception, and ModbusIOError when there is no usable reply. After a
        socket error it reconnects and retries once: the aGate drops a session
        that has been idle for about 10 s. After a clean timeout it retries once
        on the same socket (#205). Does not update the link-health
        counters (consecutive_failures, last_error) used by the status reads.
        """
        if table not in _TABLES:
            raise ValueError(f"table must be 'holding' or 'input', not {table!r}")
        if count < 1 or addr < 0 or addr + count > 0x10000:
            raise ValueError(f"invalid range: address {addr}, count {count}")
        if self.dev is None:
            raise ModbusIOError("not connected", addr, count)
        client = self.dev.client
        retried_in_place = reopened = False
        while True:
            try:
                data = client.read(addr, count, op=_TABLES[table])
            except ModbusClientException as e:
                code = _wt.exception_code_from(e)
                if code is None:
                    raise ModbusIOError(f"read {addr} x{count}: {e}", addr, count) from e
                raise ModbusExceptionError(code, addr, count) from e
            except Exception as e:
                if not retried_in_place and _is_timeout(e) and self._socket_open():
                    # Clean timeout: the late reply is dropped by transaction ID (#191, #205)
                    retried_in_place = True
                    logger.debug(f"Read {addr} x{count} timed out; retrying on the same socket")
                    continue
                self._close_socket()
                if not reopened:
                    reopened = True
                    logger.debug(f"Read {addr} x{count} failed ({e}); reconnecting once")
                    self._open_socket()
                    continue
                raise ModbusIOError(f"read {addr} x{count}: {e}", addr, count) from e
            if len(data) != count * 2:
                raise ModbusIOError(f"read {addr} x{count}: short response "
                                    f"({len(data)} of {count * 2} bytes)", addr, count)
            return list(struct.unpack(f'>{count}H', data))

    @_io
    def read_register_ranges(self, ranges, gap: int = 8,
                             table: str = 'holding') -> Dict[int, int]:
        """Read several (addr, count) ranges in as few requests as possible (#134).

        Ranges no more than gap registers apart are read in one request (the
        registers in between are read and dropped); each request is at most
        125 registers. Use gap=0 where the registers between ranges may not
        exist, since reading them can return exception 2. Returns
        {address: raw uint16} for the requested addresses only. Raises as
        read_registers() does; nothing is returned if any request fails.
        """
        wanted = []
        for addr, count in ranges:
            if count < 1 or addr < 0 or addr + count > 0x10000:
                raise ValueError(f"invalid range: address {addr}, count {count}")
            wanted.append((addr, addr + count))
        spans: List[List[int]] = []
        for start, end in sorted(wanted):
            if spans and start <= spans[-1][1] + gap:
                spans[-1][1] = max(spans[-1][1], end)
            else:
                spans.append([start, end])
        values: Dict[int, int] = {}
        for start, end in spans:
            for chunk in range(start, end, MAX_READ_COUNT):
                n = min(MAX_READ_COUNT, end - chunk)
                for i, v in enumerate(self.read_registers(chunk, n, table)):
                    values[chunk + i] = v
        return {a: values[a] for start, end in wanted for a in range(start, end)}

    @_io
    def is_connected(self) -> bool:
        """Check if connection is alive by reading the SunSpec marker.

        Reads the 2-register "SunS" marker where the scan found it (pysunspec2
        records it in dev.base_addr: PDU 0 on the aGate). It used to read
        PDU 40071, which V10R01B04D00 rejects with exception 2, so it always
        returned False there (#71).
        """
        if self.dev is None:
            return False
        addr = getattr(self.dev, 'base_addr', None)
        if addr is None:
            addr = self.base_address
        try:
            return self.read_registers(addr, 2) == SUNS_MARKER
        except Exception:
            return False
    
    @_io
    def reconnect(self, rescan: bool = False) -> bool:
        """Reconnect to the aGate.

        By default this reopens the session and keeps the scanned models: one
        TCP connection and no reads (#205). A full rescan takes dozens of reads,
        and on a link with slow replies one of them times out, the rescan
        fails, and every later call rescans again without recovering (G1,
        2026-12-17). A rescan still runs when rescan=True, when there are no
        scanned models, or when the reopen fails. connect() always rescans.
        """
        logger.info("Attempting to reconnect...")
        self._link_stats['reconnects'] += 1
        if not rescan and self.dev is not None and self.models:
            self._close_socket()
            time.sleep(1.0)  # Pause for the aGate to drop the old session
            try:
                self.dev.client.connect()
                logger.info("Reconnected (scanned models kept)")
                return True
            except Exception as e:
                logger.warning(f"Reopening the session failed ({e}); rescanning")

        self.disconnect()
        time.sleep(1.0)  # Longer pause for aGate to reset
        # Completely recreate the client: clears any corrupted internal state
        try:
            # One TCP connection: the scan runs on the shared socket (#205, as #201)
            self._scan_new_device()
            logger.info("Reconnected successfully (rescanned)")
            return True

        except Exception as e:
            logger.error(f"Reconnection failed: {e}")
            self._close_socket()  # scan() skips its own disconnect when it raises (#180 M3)
            # Drop the models too: the old ones still read on their own
            # sockets, which left extension values missing for hours (#89)
            self.dev = None
            self.models = {}
            return False
    
    READ_FAILURE_WARN_INTERVAL_S = 60.0
    
    def _record_read_failure(self, what: str, error: Exception):
        """Record a failed read; warn on the first and then at most once a minute."""
        now = time.time()
        self.consecutive_failures += 1
        self.last_error = f"{what}: {error}"
        self.last_error_ts = now
        if (self.consecutive_failures == 1
                or now - self._last_failure_warning_ts >= self.READ_FAILURE_WARN_INTERVAL_S):
            since = (f", last success {now - self.last_success_ts:.0f}s ago"
                     if self.last_success_ts else "")
            logger.warning(f"Failed to read {what}: {error} "
                           f"({self.consecutive_failures} consecutive failures{since})")
            self._last_failure_warning_ts = now
        else:
            logger.debug(f"Failed to read {what}: {error}")
    
    def _record_partial_failure(self, model: str, error: Exception):
        """Record one model failing inside a read that otherwise succeeded.

        Warns on the first failure of that model and then at most once a minute.
        Does not count towards consecutive_failures: the link is up.
        """
        now = time.time()
        name = f"Model {model}" if model.isdigit() else model
        self.last_error = f"{name}: {error}"
        self.last_error_ts = now
        last = self._partial_failures.get(model)
        if last is None or now - last >= self.READ_FAILURE_WARN_INTERVAL_S:
            logger.warning(f"Could not read {name}: {error} (result is partial)")
            self._partial_failures[model] = now
        else:
            logger.debug(f"Could not read {name}: {error}")
        # A request that failed part-way through a reply closed the socket
        # (#191); reopen it so the rest of this call shares one connection
        self._open_socket()
    
    def _record_partial_success(self, model: str):
        """Log once when a model that was failing reads again."""
        if self._partial_failures.pop(model, None) is not None:
            name = f"Model {model}" if model.isdigit() else model
            logger.warning(f"{name} read recovered")
    
    def _record_io_success(self):
        """Record a successful Modbus operation, logging recovery after failures."""
        if self.consecutive_failures:
            logger.warning(f"Modbus I/O recovered after {self.consecutive_failures} failed reads")
            self.consecutive_failures = 0
        self.last_success_ts = time.time()
    
    @property
    def data_age_s(self) -> Optional[float]:
        """Seconds since the last successful Modbus operation, or None if never."""
        if self.last_success_ts is None:
            return None
        return time.time() - self.last_success_ts
    
    def _track_writes(self):
        """Record a device write that raises.

        pysunspec2's exception text has only the code, so this lets
        _log_refusal() name the register and values that were refused.
        """
        dev_write = self.dev.write
        self._point_map = None

        def write(addr, data):
            func = 6 if len(data) == 2 else 16
            try:
                result = dev_write(addr, data)
            except Exception as e:
                self._failed_write = (addr, data)
                code = _wt.exception_code_from(e)
                self._emit_write(addr, func, _wt.regs_from_bytes(data), False, code,
                                 None if code is not None else str(e))
                raise
            self._emit_write(addr, func, _wt.regs_from_bytes(data), True)
            return result

        self.dev.write = write

    def _track_connections(self):
        """Count TCP connects and timeouts on the pysunspec2 client (#180); guard replies (#191)."""
        client = self.dev.client
        stats = self._link_stats
        client_connect, client_read, client_write = client.connect, client.read, client.write

        def connect(*args, **kwargs):
            stats['connect_attempts'] += 1
            try:
                result = client_connect(*args, **kwargs)
            except Exception:
                stats['connect_failures'] += 1
                raise
            stats['connections_opened'] += 1
            return result

        def timed(call):
            def wrapper(*args, **kwargs):
                try:
                    return call(*args, **kwargs)
                except ModbusClientTimeout:
                    stats['timeouts'] += 1
                    raise
            return wrapper

        client.connect = connect
        client.read = timed(client_read)
        client.write = timed(client_write)
        # Match every reply to its request by transaction ID (#191)
        client._read = functools.partial(_checked_tcp_read, client, stats)
        client._write = functools.partial(_checked_tcp_write, client, stats)
        client._write_single = functools.partial(_checked_tcp_write_single, client, stats)

    def link_stats(self) -> Dict[str, int]:
        """TCP counters since the controller was created (#180).

        connect_attempts, connections_opened and connect_failures count TCP
        connects to the aGate (the scan's included); timeouts counts requests
        with no reply in time; reconnects counts reconnect() calls (a reopen
        that keeps the scanned models, or a rescan; #205); stale_replies counts replies dropped because they answered an
        earlier request (#191). Policy (budgets, back-off) is the caller's.
        """
        return dict(self._link_stats)

    def _point_name(self, addr: int) -> Optional[str]:
        """'<model>.<point>' for a PDU address, from the scanned models; None if unknown."""
        if self._point_map is None:
            pmap = {}
            for mid, models in (self.models or {}).items():
                if not isinstance(mid, int):
                    continue
                for m in (models if isinstance(models, list) else [models]):
                    base = getattr(m, 'model_addr', None)
                    if base is None:
                        continue
                    for name, pt in getattr(m, 'points', {}).items():
                        pmap.setdefault(base + pt.offset, f"{mid}.{name}")
            self._point_map = pmap
        return self._point_map.get(addr)

    def _emit_write(self, addr: int, func: int, values, ok: bool,
                    exception_code: Optional[int] = None, error: Optional[str] = None):
        """Pass one write to the write_trace hook and the DEBUG writes log (#124)."""
        try:
            fw = self._firmware_suffix()[len(', firmware '):] or None
            point = self._point_name(addr)
        except Exception:
            fw, point = None, None
        _wt.emit(self.write_trace, addr, func, values, ok, exception_code, error,
                 point, fw, self.write_source)

    def _fc06(self, sock, addr: int, value: int) -> bytes:
        """Raw FC06 write of one register; recorded for write_trace. Returns the response."""
        req = struct.pack('>HHHBBHH', 0, 0, 6, self.unit_id, 6, addr, value)
        try:
            sock.sendall(req)
            resp = sock.recv(256)
        except Exception as e:
            self._emit_write(addr, 6, [value], False, error=str(e))
            raise
        ok, code, err = _wt.reply_from_response(resp, 6)
        self._emit_write(addr, 6, [value], ok, code, err)
        return resp

    def _firmware_suffix(self) -> str:
        """', firmware <Vr>' for log lines, or '' when M1 hasn't been read."""
        m1 = self.get_model(1)
        vr = getattr(getattr(m1, 'Vr', None), 'value', None) if m1 else None
        return f", firmware {str(vr).strip()}" if vr else ''

    def _log_ext_write(self, reg: int, written: int, read_back: Optional[int] = None,
                       exc_code: Optional[int] = None, resp_len: Optional[int] = None):
        """Log an extension-register write that was refused or didn't read back (#114 A5).

        Records only what the write did; makes no claim about writability.
        """
        fw = self._firmware_suffix()
        if exc_code is not None:
            logger.warning(f"Refused by the aGate: write to register {reg} "
                           f"[0x{written:04X}] -> Modbus exception: {exc_code}{fw}")
        elif read_back is None:
            logger.warning(f"Extension write to register {reg} ({written}): "
                           f"read-back failed (len={resp_len}){fw}")
        elif read_back != written:
            logger.warning(f"Extension write not applied: register {reg} "
                           f"wrote {written}, read back {read_back}{fw}")

    def _log_refusal(self, e: Exception):
        """Log a Modbus exception response from the aGate (#114 A4)."""
        firmware = self._firmware_suffix()
        if self._failed_write:
            addr, data = self._failed_write
            regs = struct.unpack(f'>{len(data) // 2}H', data[:len(data) // 2 * 2])
            values = ' '.join(f'0x{r:04X}' for r in regs)
            logger.warning(f"Refused by the aGate: write to register {addr} "
                           f"[{values}] -> {e}{firmware}")
        else:
            logger.warning(f"Refused by the aGate: read -> {e}{firmware}")

    def _with_retry(self, operation, max_retries: int = 2):
        """Execute operation with automatic reconnect on failure.

        A clean timeout (no reply, socket still open) is retried once on the
        same socket first: since #191 a late reply is matched by transaction ID
        and dropped, and the aGate serves one session at a time, so a reconnect
        and full rescan is not needed for a slow reply (#205). A second failure,
        or a closed socket, reconnects as before.
        """
        if max_retries < 1:
            return operation()
        attempt, retried_in_place = 0, False
        while True:
            self._failed_write = None
            try:
                if self.dev is None:
                    # After a failed reconnect: reconnect rather than half-read (#89)
                    raise ConnectionError("not connected")
                result = operation()
                self._record_io_success()
                return result
            except ModbusClientException as e:
                # The device answered with a Modbus exception response (e.g. 3,
                # illegal data value): a refusal, not a connection fault.
                # Reconnecting and resending gets the same answer (#96).
                self._log_refusal(e)
                raise ModbusClientException(f"Rejected by the aGate ({e})") from e
            except Exception as e:
                # Only transport failures reconnect (a full rescan). Matching
                # 'modbus' in the message sent other errors there too (#180 M4).
                is_connection_error = (
                    isinstance(e, (ConnectionError, OSError, ModbusClientError, ModbusIOError))
                    and not isinstance(e, ModbusExceptionError)
                )

                if (not retried_in_place and _is_timeout(e) and self._socket_open()):
                    retried_in_place = True
                    logger.debug(f"Timed out ({e}); retrying on the same socket (#205)")
                    continue
                if is_connection_error and attempt < max_retries - 1:
                    attempt += 1
                    logger.warning(f"Connection issue ({e}), attempt {attempt}/{max_retries}, reconnecting...")
                    if self.reconnect():
                        logger.info("Reconnected, retrying operation...")
                        continue
                    # reconnect() has logged the failure with its cause (#191)
                raise
    
    def get_model(self, model_id: int):
        """Get model instance, handling list wrapper."""
        model = self.models.get(model_id)
        if model is None:
            return None
        if isinstance(model, list):
            return model[0] if model else None
        return model
    
    def get_enum_desc(self, model_id: int, point_name: str, value: int) -> str:
        """Resolve a PICS-certified integer enum value to its string representation.
        
        Args:
            model_id: SunSpec model ID (e.g. 701, 703, 704, 715)
            point_name: The SunSpec point/register name (e.g. 'InvSt', 'ES')
            value: The raw integer value read from the register
            
        Returns:
            The string description of the enum value.
        """
        return get_pics_enum_desc(model_id, point_name, value)

    
    def _get_scale_factor(self, model, sf_name: str) -> int:
        """Get scale factor value, default to 0.

        SunSpec scale factors are always in range [-10, 10].
        Values outside this range (e.g. -32768 / 0x8000) indicate
        corrupt register data and are clamped to 0 to prevent
        OverflowError in 10**sf arithmetic.
        """
        sf_point = getattr(model, sf_name, None)
        if sf_point and hasattr(sf_point, 'value'):
            val = sf_point.value
            if val is not None and -10 <= val <= 10:
                return val
            if val is not None:
                logger.warning(f"Corrupt scale factor {sf_name}={val}, using 0")
        return 0
    
    @staticmethod
    def _m714_total_dcw(m714, sf_w: int) -> float:
        """Total battery DC power from the M714 model-level DCW (0 if not reported)."""
        dcw = getattr(getattr(m714, 'DCW', None), 'value', None)
        return dcw * (10 ** sf_w) if dcw is not None else 0

    @_io
    def read_battery_status(self) -> dict:
        """Read current battery status from Model 713 and 714.
        
        Returns dict with:
            soc, soh, wh_rating, wh_available (from M713)
            status_raw: M713.Sta raw value (SunSpec 2: 0 OK, 1 WARNING, 2 ERROR; not a battery state)
            battery_state: Derived from M714 DCW power direction (CHARGING/DISCHARGING/IDLE)
            battery_power_w (model DCW), battery_current_a, battery_temp_c (from M714)
            individual_batteries: one entry per M714 port (Prt group) with
                power_w, voltage_v, current_a, temp_c
            A value the aGate doesn't report is None, not 0: SunSpec's
            not-implemented value, or a port whose DCV reads 0 (V12R02B60D00
            returns 0 for the whole port block, #129). battery_current_a is model
            DCA, else DCW / mean port voltage, else None (#130).
            partial: list of models that failed to read (e.g. ['714']); present
                only when some data is missing. Their keys are left out.
        """
        def _do_read():
            m713 = self.get_model(713)
            if not m713:
                raise ConnectionError("Model 713 not available")
            
            m713.read()
            
            sf_wh = self._get_scale_factor(m713, 'WH_SF')
            sf_pct = self._get_scale_factor(m713, 'Pct_SF')
            
            result = {
                'soc': round(m713.SoC.value * (10 ** sf_pct), 1),
                'soh': round(m713.SoH.value * (10 ** sf_pct), 1),
                'wh_rating': m713.WHRtg.value * (10 ** sf_wh),
                'wh_available': m713.WHAvail.value * (10 ** sf_wh),
                'status_raw': m713.Sta.value,  # 0 OK, 1 WARNING, 2 ERROR
            }
            
            # Model 714 - Battery DC power
            # FranklinWH aGate M714.DCW sign convention (confirmed empirically):
            #   positive = power OUT of battery (Discharging)
            #   negative = power INTO battery (Charging)
            m714 = self.get_model(714)
            if m714:
                try:
                    m714.read()
                    sf_w = self._get_scale_factor(m714, 'DCW_SF')
                    sf_a = self._get_scale_factor(m714, 'DCA_SF')
                    sf_v = self._get_scale_factor(m714, 'DCV_SF')
                    sf_tmp = self._get_scale_factor(m714, 'Tmp_SF')
                    
                    total_dc_power = self._m714_total_dcw(m714, sf_w)
                    result['battery_power_w'] = total_dc_power
                    
                    # Derive battery state from total DC power direction (±50W deadband)
                    # M713.Sta is OK/WARNING/ERROR, not a battery state
                    if total_dc_power < -50:
                        result['battery_state'] = 'Charging'
                    elif total_dc_power > 50:
                        result['battery_state'] = 'Discharging'
                    else:
                        result['battery_state'] = 'Idle'
                    
                    # Per-port values come from the M714 Prt repeating group (#130).
                    # Unreported values are None, not 0: pysunspec2 gives None for
                    # SunSpec's not-implemented value, and a port whose DCV is 0 is
                    # not populated (V12R02B60D00 returns plain 0 for the whole
                    # port block while model DCW is non-zero, #129).
                    def scaled(point, sf):
                        v = getattr(point, 'value', None)
                        return None if v is None else v * (10 ** sf)
                    
                    batteries = []
                    for idx, port in enumerate(getattr(m714, 'Prt', None) or []):
                        voltage = scaled(getattr(port, 'DCV', None), sf_v)
                        populated = voltage is not None and voltage > 0
                        power = scaled(getattr(port, 'DCW', None), sf_w) if populated else None
                        current = scaled(getattr(port, 'DCA', None), sf_a) if populated else None
                        if populated and not current and power is not None:
                            current = round(power / voltage, 2)   # DCA not populated: I = P / V
                        temp = scaled(getattr(port, 'Tmp', None), sf_tmp) if populated else None
                        batteries.append({
                            'port': idx + 1,
                            'power_w': power,
                            'voltage_v': voltage if populated else None,
                            'current_a': current,
                            'temp_c': round(temp, 1) if temp is not None else None,
                        })
                    result['individual_batteries'] = batteries
                    
                    # DC current: model DCA when non-zero; otherwise model DCW over
                    # the mean voltage of populated ports; otherwise not reported.
                    model_dca = scaled(getattr(m714, 'DCA', None), sf_a)
                    voltages = [b['voltage_v'] for b in batteries if b['voltage_v']]
                    if model_dca:
                        result['battery_current_a'] = model_dca
                    elif voltages:
                        result['battery_current_a'] = round(total_dc_power / (sum(voltages) / len(voltages)), 2)
                    else:
                        result['battery_current_a'] = None
                    
                    # Battery temperature: the hottest populated port, else not reported
                    temps = [b['temp_c'] for b in batteries if b['temp_c'] is not None]
                    result['battery_temp_c'] = max(temps) if temps else None
                    self._record_partial_success('714')
                except Exception as e:
                    for key in ('battery_power_w', 'battery_state', 'battery_current_a',
                                'battery_temp_c', 'individual_batteries'):
                        result.pop(key, None)
                    result['partial'] = ['714']
                    self._record_partial_failure('714', e)
            
            return result
        
        try:
            return self._with_retry(_do_read, max_retries=2)
        except Exception as e:
            self._record_read_failure('battery status', e)
            return {}
    
    @_io
    def read_grid_status(self) -> dict:
        """Read grid status from Model 701.
        
        Returns dict with:
            grid_power_w, grid_va, grid_var, voltage_v, frequency_hz,
            connection_state, inverter_state, grid_mode, ac_type,
            current_a, power_factor, ambient_temp_c, cabinet_temp_c,
            grid_export_wh, grid_import_wh
        """
        def _do_read():
            m701 = self.get_model(701)
            if not m701:
                raise ConnectionError("Model 701 not available")
            
            m701.read()
            
            sf_w = self._get_scale_factor(m701, 'W_SF')
            sf_v = self._get_scale_factor(m701, 'V_SF')
            sf_hz = self._get_scale_factor(m701, 'Hz_SF')
            sf_a = self._get_scale_factor(m701, 'A_SF')
            sf_pf = self._get_scale_factor(m701, 'PF_SF')
            sf_tmp = self._get_scale_factor(m701, 'Tmp_SF')
            
            voltage = round(m701.LNV.value * (10 ** sf_v), 1) if m701.LNV.value is not None else 0
            freq = round(m701.Hz.value * (10 ** sf_hz), 2) if m701.Hz.value is not None else 0
            
            # Connection state
            conn_st = m701.ConnSt.value if hasattr(m701, 'ConnSt') and m701.ConnSt.value is not None else -1
            CONN_STATES = {0: 'Disconnected', 1: 'Connected', 2: 'Fault'}
            
            # Inverter state
            inv_st = m701.InvSt.value if hasattr(m701, 'InvSt') and m701.InvSt.value is not None else -1
            INVERTER_STATES = {0: 'Off', 1: 'Sleeping', 2: 'Starting', 3: 'Running',
                              4: 'Throttled', 5: 'Shutting Down', 6: 'Fault',
                              7: 'Standby', 8: 'Test', 9: 'Manufacturing'}
            
            # Grid mode from DERMode bitfield (SunSpec 701)
            # Bit 0 = Grid Following, Bit 1 = Grid Forming, Bit 2 = PV Clipped
            der_mode_raw = m701.DERMode.value if hasattr(m701, 'DERMode') and m701.DERMode.value is not None else 0
            if der_mode_raw & (1 << 2):
                grid_mode = 'PV Clipped'
            elif der_mode_raw & (1 << 1):
                grid_mode = 'Grid Forming'
            elif der_mode_raw & (1 << 0):
                grid_mode = 'Grid Following'
            else:
                grid_mode = 'Grid Following (default)'
            
            # Determine AC type from the voltage band (not M701.ACType, which is
            # unverified on the aGate; #42)
            if 200 <= voltage <= 260:
                ac_type = 'Single-Phase (230V Nominal)'
            elif 100 <= voltage < 200:
                ac_type = 'Single-Phase (120V Nominal)'
            elif 380 <= voltage <= 420:
                ac_type = 'Three-Phase (400V Line-Line)'
            else:
                ac_type = 'Unknown'
            
            # Current (A field or AphA fallback)
            current = 0
            if hasattr(m701, 'A') and m701.A.value is not None:
                current = round(m701.A.value * (10 ** sf_a), 1)
            elif hasattr(m701, 'AphA') and m701.AphA.value is not None:
                current = round(m701.AphA.value * (10 ** sf_a), 1)
            
            # Power factor
            pf = 0
            if hasattr(m701, 'PF') and m701.PF.value is not None:
                pf = round(m701.PF.value * (10 ** sf_pf), 3)
            
            # Temperatures (FranklinWH implements TmpAmb and TmpCab)
            ambient_temp = 0
            if hasattr(m701, 'TmpAmb') and m701.TmpAmb.value is not None:
                ambient_temp = round(m701.TmpAmb.value * (10 ** sf_tmp), 1)
            
            cabinet_temp = 0
            if hasattr(m701, 'TmpCab') and m701.TmpCab.value is not None:
                cabinet_temp = round(m701.TmpCab.value * (10 ** sf_tmp), 1)
            
            # Lifetime grid energy accumulators (Wh)
            sf_wh = self._get_scale_factor(m701, 'TotWh_SF')
            grid_export_wh = 0
            if hasattr(m701, 'TotWhInj') and m701.TotWhInj.value is not None:
                grid_export_wh = round(m701.TotWhInj.value * (10 ** sf_wh))
            grid_import_wh = 0
            if hasattr(m701, 'TotWhAbs') and m701.TotWhAbs.value is not None:
                grid_import_wh = round(m701.TotWhAbs.value * (10 ** sf_wh))
            
            return {
                'grid_power_w': m701.W.value * (10 ** sf_w) if m701.W.value is not None else 0,
                'grid_va': m701.VA.value * (10 ** sf_w) if m701.VA.value is not None else 0,
                'grid_var': m701.Var.value * (10 ** sf_w) if m701.Var.value is not None else 0,
                'voltage_v': voltage,
                'frequency_hz': freq,
                'current_a': current,
                'power_factor': pf,
                'ambient_temp_c': ambient_temp,
                'cabinet_temp_c': cabinet_temp,
                'connection_state': CONN_STATES.get(conn_st, f'Unknown({conn_st})'),
                'inverter_state': INVERTER_STATES.get(inv_st, f'Unknown({inv_st})'),
                'grid_mode': grid_mode,
                'ac_type': ac_type,
                'grid_export_wh': grid_export_wh,
                'grid_import_wh': grid_import_wh,
            }
        
        try:
            return self._with_retry(_do_read, max_retries=2)
        except Exception as e:
            self._record_read_failure('grid status', e)
            return {}
    
    @_io
    def read_solar_status(self) -> dict:
        """Read solar status from Model 502 (AC output), Model 714 (battery DC), and extensions.

        A model that fails to read is listed in 'partial' (e.g. ['502']) and its
        keys are left out, rather than reported as 0. If every model fails and
        the extension read returns nothing, the read has failed: {} is returned
        and counted in consecutive_failures, as for the other reads (#150).
        """
        def _do_read():
            partial = []
            errors = []
            attempted = 0
            ext_solar = None
            # Model 502 - Solar AC Output (for AC-coupled systems like aGate X)
            m502 = self.get_model(502)
            solar_ac_power = 0
            if m502:
                attempted += 1
                try:
                    m502.read()
                    sf_w = self._get_scale_factor(m502, 'W_SF')
                    # Model 502 uses OutPw (Output Power), not W
                    if hasattr(m502, 'OutPw') and m502.OutPw.value is not None:
                        solar_ac_power = m502.OutPw.value * (10 ** sf_w)
                    self._record_partial_success('502')
                except Exception as e:
                    partial.append('502')
                    errors.append(e)
            
            # Model 714 - Battery DC Power (not solar!)
            m714 = self.get_model(714)
            battery_dc_power = 0
            if m714:
                attempted += 1
                try:
                    m714.read()
                    sf_w = self._get_scale_factor(m714, 'DCW_SF')
                    battery_dc_power = self._m714_total_dcw(m714, sf_w)
                    self._record_partial_success('714')
                except Exception as e:
                    partial.append('714')
                    errors.append(e)
            
            solar_status = {}
            if '502' not in partial:
                # Model 502 - Actual solar AC output
                solar_status['ac_power_w'] = solar_ac_power
            if '714' not in partial:
                # Model 714 - Battery DC (for backward compat, but this is BATTERY not solar!)
                solar_status['dc_power_w'] = battery_dc_power
                solar_status['battery_dc_power_w'] = battery_dc_power
            
            # FranklinWH extensions (15500+) - may have total solar including remote
            ext_error = None
            try:
                ext_solar = self._read_extension_solar(raise_errors=True)
                if ext_solar:
                    solar_status['extension'] = ext_solar
                    # If extension has total solar, use it
                    if ext_solar.get('total_solar', 0) > 0:
                        solar_status['total_solar_w'] = ext_solar['total_solar']
                        # Also update ac_power_w if Model 502 was 0 or failed
                        if solar_status.get('ac_power_w', 0) == 0:
                            solar_status['ac_power_w'] = ext_solar['total_solar']
            except Exception as e:
                ext_error = e
            
            if attempted and len(errors) == attempted and not ext_solar:
                # Nothing answered: a failed read, not a partial one (#150)
                raise errors[-1]
            for model, e in zip(partial, errors):
                self._record_partial_failure(model, e)
            if ext_error is not None:
                # Listed and warned, not dropped silently (#89)
                self._record_partial_failure('extension', ext_error)
                partial.append('extension')
            else:
                self._record_partial_success('extension')
            if partial:
                solar_status['partial'] = partial
            return solar_status
        
        try:
            return self._with_retry(_do_read, max_retries=2)
        except Exception as e:
            self._record_read_failure('solar status', e)
            return {}
    
    def _read_extension_solar(self, raise_errors: bool = False) -> Optional[dict]:
        """Read FranklinWH extension registers for solar (15500-15513).
        
        Reads through read_registers() on the shared connection (#134).
        
        Home load is sourced from undocumented register 16000 which provides
        ~1W precision vs ~100W quantization at 15506. Falls back to 15506
        if 16000 read fails. Discovered 2026-03-15 by accidental typo.
        """
        try:
            regs = self.read_registers(15500, 14)
            
            pv_total = regs[2] if len(regs) > 2 else 0
            pv_proximal = regs[3] if len(regs) > 3 else 0
            pv_remote1 = regs[4] if len(regs) > 4 else 0
            pv_remote2 = regs[5] if len(regs) > 5 else 0
            home_load_quantized = regs[6] if len(regs) > 6 else 0  # ~100W steps
            ongrid_mode = regs[7] if len(regs) > 7 else -1
            self_reserve = regs[8] if len(regs) > 8 else 0
            tou_reserve = regs[9] if len(regs) > 9 else 0
            
            # Read high-res home load from undocumented register 16000 (~1W precision)
            # [approved workaround #114 B4: 16000 instead of 15506]
            home_load = home_load_quantized  # fallback
            source = 15506
            try:
                hires = self.read_registers(self.EXT_HOME_LOAD_HIRES, 1)[0]
                if hires > 0 or home_load_quantized == 0:
                    home_load = hires  # Use high-res value
                    source = 16000
            except Exception as e:
                logger.warning(f"Home load: 16000 read failed ({e}); using 15506 "
                               f"[approved workaround #114 B4: 16000 instead of 15506]")
            logger.info(f"Home load {home_load}W from {source} (15506 read {home_load_quantized}W) "
                        f"[approved workaround #114 B4: 16000 instead of 15506]")
            
            individual_sum = pv_proximal + pv_remote1 + pv_remote2
            if pv_total > 0 and abs(pv_total - individual_sum) < 100:
                total_solar = pv_total
            elif individual_sum > 0:
                total_solar = individual_sum
            else:
                total_solar = pv_total
            
            return {
                'pv_total': pv_total,
                'pv_proximal': pv_proximal,
                'pv_remote1': pv_remote1,
                'pv_remote2': pv_remote2,
                'total_solar': total_solar,
                'home_load_ext': home_load,
                'home_load_ext_quantized': home_load_quantized,  # Original ~100W value
                'ongrid_mode': ongrid_mode,
                'self_reserve': self_reserve,
                'tou_reserve': tou_reserve,
            }
        except Exception as e:
            if raise_errors:
                raise
            logger.debug(f"Extension solar read failed: {e}")
            return None
    
    @_io
    def read_nameplate(self) -> dict:
        """Read device nameplate information from Model 1 (Common).
        
        Returns:
            Dict with manufacturer, model, serial, version as strings.
        """
        m1 = self.get_model(1)
        if not m1:
            return {}
        
        def _get_point_str(model, point_name):
            """Resolve a SunSpec point to a clean string value."""
            pt = getattr(model, point_name, None)
            if pt is None:
                return ''
            if hasattr(pt, 'value'):
                val = pt.value
                if isinstance(val, bytes):
                    return val.decode('utf-8', errors='ignore').strip('\x00').strip()
                return str(val).strip() if val else ''
            return str(pt).strip() if pt else ''
        
        try:
            m1.read()
            return {
                'manufacturer': _get_point_str(m1, 'Mn'),
                'model': _get_point_str(m1, 'Md'),
                'serial': _get_point_str(m1, 'SN'),
                'version': _get_point_str(m1, 'Vr'),
                'options': _get_point_str(m1, 'Opt'),
            }
        except Exception as e:
            logger.debug(f"Could not read Model 1 nameplate: {e}")
            return {}
    
    @_io
    def read_control_status(self) -> dict:
        """Read current control settings from Model 704."""
        def _do_read():
            m704 = self.get_model(704)
            if not m704:
                raise ConnectionError("Model 704 not available")
            
            m704.read()
            
            sf_w = self._get_scale_factor(m704, 'WSet_SF')
            sf_pct = self._get_scale_factor(m704, 'WSetPct_SF')
            
            # Read M715 LocRemCtl (Local/Remote control state)
            loc_rem_ctl = None
            m715 = self.get_model(715)
            if m715:
                try:
                    m715.read()
                    loc_rem_ctl = m715.LocRemCtl.value if hasattr(m715, 'LocRemCtl') and m715.LocRemCtl.value is not None else None
                except Exception:
                    pass
            
            LOC_REM_LABELS = {0: 'Remote', 1: 'Local'}
            
            return {
                'wset_enabled': m704.WSetEna.value,
                'wset_mode': m704.WSetMod.value,
                'wset_watts': m704.WSet.value * (10 ** sf_w),
                'wset_pct': m704.WSetPct.value * (10 ** sf_pct),
                'wset_pct_raw': m704.WSetPct.value,
                'wset_revert_watts': m704.WSetRvrt.value * (10 ** sf_w) if m704.WSetRvrt.value != -0x80000000 else None,
                'wset_revert_time_s': m704.WSetRvrtTms.value,
                'wset_revert_remain_s': m704.WSetRvrtRem.value,
                'loc_rem_ctl': loc_rem_ctl,
                'loc_rem_ctl_name': LOC_REM_LABELS.get(loc_rem_ctl, f'Unknown({loc_rem_ctl})') if loc_rem_ctl is not None else 'N/A',
            }
        
        try:
            return self._with_retry(_do_read, max_retries=2)
        except Exception as e:
            self._record_read_failure('control status', e)
            return {}
    
    @_io
    def read_native_mode(self) -> dict:
        """Read FranklinWH native operating mode (15507-15509) and the active reserve (16001)."""
        try:
            vals = self.read_registers(15507, 3)
            if vals:
                # Active reserve from undocumented 16001; None if unreadable or out of range
                active = None
                try:
                    v = self.read_registers(self.EXT_ACTIVE_RESERVE, 1)[0]
                    if v <= 100:
                        active = v
                except ModbusIOError as e:
                    logger.debug(f"Active reserve (16001) read failed: {e}")
                return {
                    'mode_raw': vals[0],
                    'mode_name': self.NATIVE_MODES.get(vals[0], f'Unknown({vals[0]})'),
                    'self_reserve_pct': vals[1],
                    'tou_reserve_pct': vals[2],
                    'active_reserve_pct': active,
                }
        except Exception as e:
            logger.debug(f"Native mode read failed: {e}")
        return {}

    @_io
    def set_native_mode(self, mode: int, dry_run: bool = False) -> Tuple[bool, str]:
        """
        Set FranklinWH native operating mode via Modbus Register 15507.
        
        Args:
            mode: Mode index (1: Backup, 2: Self-Consumption, 3: TOU)
            dry_run: If True, report what would happen without writing
            
        Returns:
            Tuple of (success, message)
            
        NOTE: Extension register writes are accepted at the protocol level
        but are not applied on the firmware tested, so this may report failure
        after a successful-looking write. The cause is undetermined.
        """
        if mode not in self.NATIVE_MODES:
            return False, f"Invalid mode index: {mode}. Must be 1-3."
        
        mode_name = self.NATIVE_MODES[mode]
        
        if dry_run:
            return True, f"Dry Run: Would set native mode to {mode_name} (Reg 15507 = {mode})"
            
        try:
            client = self.dev.client
            client.connect()
            sock = client.socket
            if not sock:
                return False, "No active Modbus TCP connection"
            
            # Modbus TCP write request (FC06)
            # transaction_id(2), protocol(2), length(2), unit(1), function(1), addr(2), value(2)
            resp = self._fc06(sock, self.EXT_ONGRID_MODE, mode)
            
            if len(resp) >= 9:
                fc = resp[7]
                if fc == 0x86:
                    err_code = resp[8]
                    errors = {1: "Illegal Function", 2: "Illegal Data Address", 3: "Illegal Data Value", 4: "Server Failure"}
                    err_msg = errors.get(err_code, f"Unknown error {err_code}")
                    self._log_ext_write(self.EXT_ONGRID_MODE, mode, exc_code=err_code)
                    return False, f"Modbus Exception: {err_msg} (0x86, {err_code})"
                
                if len(resp) >= 12 and fc == 6:
                    # FC06 response is just an echo. 
                    # We MUST perform a separate read to verify the write actually STUCK in hardware.
                    # This catches cases where the device is read-only but echoes success.
                    logger.debug("Write ACK received, verifying with read-back...")
                    time.sleep(0.5) # Wait for firmware to apply
                    
                    # Perform read-back
                    verify_req = struct.pack('>HHHBBHH', 0, 0, 6, self.unit_id, 3, self.EXT_ONGRID_MODE, 1)
                    sock.sendall(verify_req)
                    verify_resp = sock.recv(256)
                    
                    if len(verify_resp) >= 11:
                        actual_val = struct.unpack('>H', verify_resp[9:11])[0]
                        self._log_ext_write(self.EXT_ONGRID_MODE, mode, read_back=actual_val)
                        if actual_val == mode:
                            logger.info(f"Native mode verified: {mode_name} (index {mode})")
                            return True, f"Native mode changed to {mode_name}"
                        else:
                            return False, (
                                f"Write failed (Read-Only?): Hardware ignored write to {mode_name}. "
                                f"Register stayed at {self.NATIVE_MODES.get(actual_val, f'Unknown({actual_val})')}. "
                                "Extension register writes are accepted but not applied "
                                "on this firmware."
                            )
                    else:
                        self._log_ext_write(self.EXT_ONGRID_MODE, mode, resp_len=len(verify_resp))
            
            return False, f"Invalid or short response from aGate (len={len(resp)})"
                
        except Exception as e:
            logger.error(f"Failed to set native mode: {e}")
            return False, str(e)

    @_io
    def set_self_consumption_reserve(self, pct: int, dry_run: bool = False) -> Tuple[bool, str]:
        """
        Set FranklinWH native Self-Consumption reserve SOC percentage via Modbus Register 15508.
        
        Args:
            pct: Reserve SOC percentage (0-100)
            dry_run: If True, report what would happen without writing
            
        Returns:
            Tuple of (success, message)
        """
        if not (0 <= pct <= 100):
            return False, f"Invalid reserve percentage: {pct}. Must be 0-100."
            
        if dry_run:
            return True, f"Dry Run: Would set Self-Consumption reserve to {pct}% (Reg 15508 = {pct})"
            
        try:
            client = self.dev.client
            client.connect()
            sock = client.socket
            if not sock:
                return False, "No active Modbus TCP connection"
                
            # Modbus TCP write request (FC06)
            resp = self._fc06(sock, self.EXT_SELF_RESERVE, pct)
            
            if len(resp) >= 9:
                fc = resp[7]
                if fc == 0x86:
                    err_code = resp[8]
                    errors = {1: "Illegal Function", 2: "Illegal Data Address", 3: "Illegal Data Value", 4: "Server Failure"}
                    err_msg = errors.get(err_code, f"Unknown error {err_code}")
                    self._log_ext_write(self.EXT_SELF_RESERVE, pct, exc_code=err_code)
                    return False, f"Modbus Exception: {err_msg} (0x86, {err_code})"
                    
                if len(resp) >= 12 and fc == 6:
                    logger.debug("Write ACK received, verifying with read-back...")
                    time.sleep(0.5) # Wait for firmware to apply
                    
                    # Perform read-back
                    verify_req = struct.pack('>HHHBBHH', 0, 0, 6, self.unit_id, 3, self.EXT_SELF_RESERVE, 1)
                    sock.sendall(verify_req)
                    verify_resp = sock.recv(256)
                    
                    if len(verify_resp) >= 11:
                        actual_val = struct.unpack('>H', verify_resp[9:11])[0]
                        self._log_ext_write(self.EXT_SELF_RESERVE, pct, read_back=actual_val)
                        if actual_val == pct:
                            logger.info(f"Self-Consumption reserve verified: {pct}%")
                            return True, f"Self-Consumption reserve changed to {pct}%"
                        else:
                            return False, (
                                f"Write failed (Read-Only?): Hardware ignored write to Self-Consumption reserve {pct}%. "
                                f"Register stayed at {actual_val}%. "
                                "Extension register writes are accepted but not applied "
                                "on this firmware."
                            )
                    else:
                        self._log_ext_write(self.EXT_SELF_RESERVE, pct, resp_len=len(verify_resp))
                            
            return False, f"Invalid or short response from aGate (len={len(resp)})"
            
        except Exception as e:
            logger.error(f"Failed to set Self-Consumption reserve: {e}")
            return False, str(e)

    @_io
    def set_tou_reserve(self, pct: int, dry_run: bool = False) -> Tuple[bool, str]:
        """
        Set FranklinWH native TOU reserve SOC percentage via Modbus Register 15509.
        
        Args:
            pct: Reserve SOC percentage (0-100)
            dry_run: If True, report what would happen without writing
            
        Returns:
            Tuple of (success, message)
        """
        if not (0 <= pct <= 100):
            return False, f"Invalid reserve percentage: {pct}. Must be 0-100."
            
        if dry_run:
            return True, f"Dry Run: Would set TOU reserve to {pct}% (Reg 15509 = {pct})"
            
        try:
            client = self.dev.client
            client.connect()
            sock = client.socket
            if not sock:
                return False, "No active Modbus TCP connection"
                
            # Modbus TCP write request (FC06)
            resp = self._fc06(sock, self.EXT_TOU_RESERVE, pct)
            
            if len(resp) >= 9:
                fc = resp[7]
                if fc == 0x86:
                    err_code = resp[8]
                    errors = {1: "Illegal Function", 2: "Illegal Data Address", 3: "Illegal Data Value", 4: "Server Failure"}
                    err_msg = errors.get(err_code, f"Unknown error {err_code}")
                    self._log_ext_write(self.EXT_TOU_RESERVE, pct, exc_code=err_code)
                    return False, f"Modbus Exception: {err_msg} (0x86, {err_code})"
                    
                if len(resp) >= 12 and fc == 6:
                    logger.debug("Write ACK received, verifying with read-back...")
                    time.sleep(0.5) # Wait for firmware to apply
                    
                    # Perform read-back
                    verify_req = struct.pack('>HHHBBHH', 0, 0, 6, self.unit_id, 3, self.EXT_TOU_RESERVE, 1)
                    sock.sendall(verify_req)
                    verify_resp = sock.recv(256)
                    
                    if len(verify_resp) >= 11:
                        actual_val = struct.unpack('>H', verify_resp[9:11])[0]
                        self._log_ext_write(self.EXT_TOU_RESERVE, pct, read_back=actual_val)
                        if actual_val == pct:
                            logger.info(f"TOU reserve verified: {pct}%")
                            return True, f"TOU reserve changed to {pct}%"
                        else:
                            return False, (
                                f"Write failed (Read-Only?): Hardware ignored write to TOU reserve {pct}%. "
                                f"Register stayed at {actual_val}%. "
                                "Extension register writes are accepted but not applied "
                                "on this firmware."
                            )
                    else:
                        self._log_ext_write(self.EXT_TOU_RESERVE, pct, resp_len=len(verify_resp))
                            
            return False, f"Invalid or short response from aGate (len={len(resp)})"
            
        except Exception as e:
            logger.error(f"Failed to set TOU reserve: {e}")
            return False, str(e)
    
    # =========================================================================
    # RESERVE SOC VALIDATION (GAP-1, GAP-2 SAFETY FEATURES)
    # =========================================================================
    
    SAFETY_MARGIN_PCT = 5  # Minimum 5% buffer above reserve level
    ABSOLUTE_MIN_SOC = 5   # Absolute minimum SoC for any operation
    ABSOLUTE_MAX_SOC = 99  # Absolute maximum SoC for any operation
    
    def get_effective_reserve_level(self) -> Tuple[Optional[int], str]:
        """Get the effective reserve level based on current aGate mode.
        
        The mode's own reserve (Emergency Backup = 100, Self-Consumption =
        15508, TOU = 15509) is compared with the active reserve in 16001,
        and the higher one is used. 16001 is undocumented and was measured
        on V12R02B60D00 only, so it can raise the reserve but never lower it.

        Returns:
            Tuple of (reserve_pct, source) where source is 'backup', 'self',
            'tou', 'active' (16001 was higher) or 'unknown' (mode not read or
            not recognised; reserve is None and discharge is refused).
        """
        native = self.read_native_mode()
        if not native:
            return None, 'unknown'
        
        mode_raw = native.get('mode_raw', -1)
        
        # Mode mapping: 1=Emergency Backup, 2=Self-Consumption, 3=TOU
        if mode_raw == 1:  # Emergency Backup
            reserve, source = self.EB_RESERVE_PCT, 'backup'
        elif mode_raw == 2:  # Self-Consumption
            reserve, source = native.get('self_reserve_pct', 20), 'self'
        elif mode_raw == 3:  # TOU
            reserve, source = native.get('tou_reserve_pct', 20), 'tou'
        else:
            return None, 'unknown'
        
        active = native.get('active_reserve_pct')
        if active is not None and active > reserve:
            return active, 'active'
        return reserve, source
    
    def validate_target_soc(
        self,
        target_soc: float,
        operation: str  # 'charge' or 'discharge'
    ) -> Tuple[bool, str, dict]:
        """Validate target SoC against reserve levels and safety margins.
        
        Implements GAP-1 (reserve conflict detection) and GAP-2 (safety margin).
        
        Args:
            target_soc: Target SoC percentage (0-100)
            operation: 'charge' or 'discharge'
            
        Returns:
            Tuple of (is_valid, message, details) where details contains:
            - target_soc: The requested target
            - effective_reserve: Current reserve level (if applicable)
            - min_allowed: Minimum allowed SoC for this operation
            - max_allowed: Maximum allowed SoC for this operation
            - safety_margin: Applied safety margin
        """
        details = {
            'target_soc': target_soc,
            'operation': operation,
            'effective_reserve': None,
            'reserve_source': 'unknown',
            'min_allowed': self.ABSOLUTE_MIN_SOC,
            'max_allowed': self.ABSOLUTE_MAX_SOC,
            'safety_margin': self.SAFETY_MARGIN_PCT,
        }
        
        # Basic range check
        if not (self.ABSOLUTE_MIN_SOC <= target_soc <= self.ABSOLUTE_MAX_SOC):
            return (
                False,
                f"E001: Target SoC {target_soc:.1f}% outside absolute safe range "
                f"({self.ABSOLUTE_MIN_SOC}-{self.ABSOLUTE_MAX_SOC}%)",
                details
            )
        
        # Get effective reserve level
        reserve, source = self.get_effective_reserve_level()
        details['effective_reserve'] = reserve
        details['reserve_source'] = source
        
        if reserve is None and operation == 'discharge':
            # Unknown mode or failed read: refuse rather than skip the reserve check (#90)
            return (
                False,
                "E007: Reserve level unknown (aGate mode not read or not recognised). "
                "Discharge refused.",
                details
            )
        
        if reserve is not None:
            # GAP-2: Apply safety margin above reserve
            min_with_margin = reserve + self.SAFETY_MARGIN_PCT
            details['min_allowed'] = max(min_with_margin, self.ABSOLUTE_MIN_SOC)
            
            # GAP-1: Check for reserve conflicts
            if operation == 'discharge':
                # Discharging: target must not go below reserve + margin
                if target_soc < min_with_margin:
                    return (
                        False,
                        f"E002: Target SoC {target_soc:.1f}% conflicts with reserve "
                        f"({reserve}% from {source}) + safety margin ({self.SAFETY_MARGIN_PCT}%). "
                        f"Minimum allowed: {min_with_margin:.1f}%",
                        details
                    )
            elif operation == 'charge':
                # Charging: target should not be below reserve (warn, don't block)
                if target_soc < reserve:
                    details['warning'] = (
                        f"W001: Target SoC {target_soc:.1f}% below configured reserve "
                        f"({reserve}% from {source}). Battery may not charge as expected."
                    )
        
        # Operation-specific validation
        if operation == 'discharge':
            # For discharge, target must be below current SoC (checked elsewhere)
            pass
        elif operation == 'charge':
            # For charge, target must be above current SoC (checked elsewhere)
            pass
        
        return True, "Target SoC validated successfully", details
    
    def validate_soc_safety(
        self,
        target_soc: float,
        current_soc: float,
        operation: str
    ) -> Tuple[bool, str, dict]:
        """Comprehensive SoC safety validation before operation.
        
        Combines reserve validation with current SoC sanity checks.
        
        Args:
            target_soc: Target SoC to reach
            current_soc: Current battery SoC
            operation: 'charge' or 'discharge'
            
        Returns:
            Tuple of (is_safe, message, details)
        """
        # First, validate target against reserves
        is_valid, msg, details = self.validate_target_soc(target_soc, operation)
        
        if not is_valid:
            return is_valid, msg, details
        
        # Add current SoC to details
        details['current_soc'] = current_soc
        
        # Validate target vs current based on operation
        if operation == 'discharge':
            # Target must be below current for discharge
            if target_soc >= current_soc:
                return (
                    False,
                    f"E003: Discharge target {target_soc:.1f}% must be below "
                    f"current SoC {current_soc:.1f}%",
                    details
                )
            # Check if we're already at or below target
            if current_soc <= target_soc:
                return (
                    False,
                    f"E004: Already at or below target SoC (current: {current_soc:.1f}%, "
                    f"target: {target_soc:.1f}%)",
                    details
                )
                
        elif operation == 'charge':
            # Target must be above current for charge
            if target_soc <= current_soc:
                return (
                    False,
                    f"E005: Charge target {target_soc:.1f}% must be above "
                    f"current SoC {current_soc:.1f}%",
                    details
                )
            # Check if we're already at or above target
            if current_soc >= target_soc:
                return (
                    False,
                    f"E006: Already at or above target SoC (current: {current_soc:.1f}%, "
                    f"target: {target_soc:.1f}%)",
                    details
                )
        
        # Check reserve boundary proximity (warning only for discharge)
        reserve, source = self.get_effective_reserve_level()
        if reserve is not None and operation == 'discharge':
            reserve_distance = current_soc - reserve
            if reserve_distance <= self.SAFETY_MARGIN_PCT + 2:
                details['proximity_warning'] = (
                    f"W002: Current SoC {current_soc:.1f}% is only {reserve_distance:.1f}% "
                    f"above reserve ({reserve}% from {source}). "
                    f"Discharge will stop with minimal margin."
                )
        
        return True, "SoC safety validation passed", details
    
    # Default fallback ratings
    RATED_MAX_W = 5000
    RATED_MAX_CHARGE_W = 5000
    RATED_MAX_DISCHARGE_W = 5000
    
    @_io
    def discover_ratings(self):
        """Read M702 nameplate ratings to replace hardcoded limits, applying user overrides if specified."""
        # 1. Apply user-specified overrides first if available
        if self._override_max_charge_w is not None:
            self.RATED_MAX_CHARGE_W = self._override_max_charge_w
            logger.info(f"Using custom charge rate override: {self.RATED_MAX_CHARGE_W}W")
        
        if self._override_max_discharge_w is not None:
            self.RATED_MAX_DISCHARGE_W = self._override_max_discharge_w
            logger.info(f"Using custom discharge rate override: {self.RATED_MAX_DISCHARGE_W}W")
            
        # If both are overridden, we can set RATED_MAX_W and return early
        if self._override_max_charge_w is not None and self._override_max_discharge_w is not None:
            self.RATED_MAX_W = max(self.RATED_MAX_CHARGE_W, self.RATED_MAX_DISCHARGE_W)
            return

        m702 = self.get_model(702)
        if not m702:
            logger.warning("Model 702 not found; using default 5000W ratings "
                           "[approved workaround #114 B3: rating fallback]")
            return
        try:
            m702.read()
            sf = self._get_scale_factor(m702, 'W_SF')
            
            def read_rating(attr, default):
                pt = getattr(m702, attr, None)
                if pt is None or pt.value is None or pt.value == 0:
                    raw = None if pt is None else pt.value
                    logger.warning(f"M702 {attr} reads {raw}; using {default}W "
                                   f"[approved workaround #114 B3: rating fallback]")
                    return default
                return int(pt.value * (10 ** sf))
            
            w_max = read_rating('WMaxRtg', 5000)
            w_cha = read_rating('WChaRteMaxRtg', w_max)
            w_dis = read_rating('WDisChaRteMaxRtg', w_max)
            
            if self._override_max_charge_w is None:
                self.RATED_MAX_CHARGE_W = w_cha
            if self._override_max_discharge_w is None:
                self.RATED_MAX_DISCHARGE_W = w_dis
                
            self.RATED_MAX_W = max(self.RATED_MAX_CHARGE_W, self.RATED_MAX_DISCHARGE_W)
            
            logger.debug(f"Device ratings: Max={self.RATED_MAX_W}W, Charge={self.RATED_MAX_CHARGE_W}W, Discharge={self.RATED_MAX_DISCHARGE_W}W")
        except Exception as e:
            logger.warning(f"Failed to read M702 ratings: {e}; using defaults "
                           f"[approved workaround #114 B3: rating fallback]")

    def load_capability_schema(self) -> dict:
        """Load the modbus capability schema JSON."""
        import json
        import os
        schema_path = os.path.join(os.path.dirname(__file__), 'modbus_capability.json')
        try:
            with open(schema_path, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Failed to load modbus_capability.json: {e}")
            return {}
    
    def _validate_power(self, power_watts: float) -> float:
        """Safety clamp: ensure requested power doesn't exceed device ratings.
        
        CRITICAL: The device has NO input validation at the Modbus layer
        (PICS Issue 5). WSet=15000 (150% of WMaxRtg) is silently accepted
        without alarm or clamping. This software clamp is the ONLY
        protection against out-of-range setpoints.
        
        Args:
            power_watts: Requested power in watts
            
        Returns:
            Clamped power value within device ratings
        """
        is_charge = power_watts > 0
        limit = self.RATED_MAX_CHARGE_W if is_charge else self.RATED_MAX_DISCHARGE_W
        if abs(power_watts) > limit:
            clamped = limit if is_charge else -limit  # keep the requested direction
            logger.warning(f"SAFETY CLAMP: {power_watts}W exceeds {'charge' if is_charge else 'discharge'} "
                          f"limit {limit}W — clamped to {clamped}W "
                          f"[approved workaround #114 B3: power clamp]")
            return clamped
        return power_watts
    
    def cancel_command_timer(self) -> None:
        """Cancel any active software command timeout."""
        with self._command_timer_lock:
            if self._command_timer and self._command_timer.is_alive():
                self._command_timer.cancel()
                logger.info("Command timer cancelled")
            self._command_timer = None
    
    def get_command_timer_status(self) -> dict:
        """Return status of software command timeout timer.
        
        Returns dict with:
            active: bool - whether a timer is currently running
            remaining_s: float - approximate seconds remaining (0 if no timer)
        """
        with self._command_timer_lock:
            if self._command_timer and self._command_timer.is_alive():
                # Timer.interval is the full duration, but we don't track start time
                # Just indicate it's active
                return {'active': True, 'interval_s': self._command_timer.interval}
            return {'active': False, 'interval_s': 0}

    @_io
    def send_command(
        self,
        command: BatteryCommand,
        duration_s: Optional[int] = None,
        dry_run: bool = False,
        backend: str = 'sunspec',
        target_soc: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """Send battery control command via Model 704 (or registers 17022-17027).
        
        Args:
            command: BatteryCommand with power_watts and direction
            duration_s: Optional software timeout in seconds. After this
                duration, reset_control_state() is called automatically.
                
                SAFETY NOTE (PICS Issue 4): Hardware WSetRvrtTms is COSMETIC.
                The countdown runs but WSetEna and WSetPct are unchanged at
                expiry. Observed for 186s post-expiry with no reversion.
                This software timeout (duration_s) is the ONLY safety
                mechanism. Set this for ALL unattended VPP operations.
                
                THREADING (#54): the timeout runs reset_control_state() on
                its own threading.Timer thread, without any lock the caller
                holds, so it can interleave with the caller's reads or a new
                command on the same connection. If the controller is shared
                across threads or polled concurrently, leave duration_s unset
                and release from your own watchdog under your own lock.
            dry_run: If True, report what would happen without writing
            backend: 'sunspec' (default): Model 704. '17000': battery
                dispatch through registers 17022-17027, which
                FranklinWH does not document; measured on V12R02B60D00 and
                V12R02B65D00, where M704 refuses charge (#92, #157). See
                _send_command_17000().
            target_soc: backend='17000' only: SoC (%) at which the battery
                stops. Default: ABSOLUTE_MAX_SOC for charge; the effective
                reserve plus SAFETY_MARGIN_PCT for discharge.
        """
        if backend not in self.BACKENDS:
            return False, f"Unknown backend {backend!r}; expected one of {self.BACKENDS}"
        if backend == '17000':
            return self._send_command_17000(command, duration_s, dry_run, target_soc)
        if target_soc is not None:
            return False, "target_soc is only used with backend='17000'"
        percent = command.mode == ControlMode.W_MAX_PCT

        def _do_send():
            m704 = self.get_model(704)
            if not m704:
                raise ConnectionError("Model 704 not available")
            
            # Watts go to WSet with WSetMod=1; percent goes to WSetPct with
            # WSetMod=0 (DER v1.2 704). Neither is converted to the other
            # (#114 B1). V12R02B60D00 refuses WSetPct above 10 % and below 0
            # (exception 3, #92).
            # Hardware sign: positive = discharge, negative = charge (V12 c3/c8),
            # the opposite of the BatteryCommand convention.
            if percent:
                sf = self._get_scale_factor(m704, 'WSetPct_SF')
                mod, point, raw = 0, 'WSetPct', int(round(-command.power_pct / (10 ** sf)))
                requested = f"{command.power_pct}%"
            else:
                safe_watts = self._validate_power(command.power_watts)
                sf = self._get_scale_factor(m704, 'WSet_SF')
                mod, point, raw = 1, 'WSet', int(round(-safe_watts / (10 ** sf)))
                requested = f"{command.power_watts}W"
            
            if dry_run:
                return True, f"Dry Run: WSetMod={mod}, {point}={raw} ({requested})"
            
            # Cancel any existing timer before sending new command
            self.cancel_command_timer()
            
            # One backend at a time: release 17000 dispatch if it is on (#157)
            self._release_17000_if_active()
            
            # 1. SETPOINT - WSetMod and WSet are contiguous (319-321), so the
            # watts route is one FC16; a refusal rejects both. WSetPct (324) is
            # not contiguous with WSetMod, so the percent route is two frames.
            # No WSetEna=0 first: DER v1.2 §3.3 says the enable need not be
            # rewritten, and V12 applies changes while enabled (c1, c3).
            m704.read()
            was_enabled = m704.WSetEna.value == 1
            prev_mod = m704.WSetMod.value
            m704.WSetMod.value = mod
            getattr(m704, point).value = raw
            if percent:
                # Two frames: if WSetPct is refused after WSetMod was accepted,
                # put WSetMod back so a refused command changes nothing (#114).
                m704.WSetMod.write()
                try:
                    m704.WSetPct.write()
                except Exception:
                    if prev_mod != mod:
                        m704.WSetMod.value = prev_mod
                        m704.WSetMod.write()
                        logger.warning(f"WSetPct={raw} refused: WSetMod restored from {mod} to {prev_mod}")
                    raise
            else:
                m704.write()
            
            # 2. ENABLE only if not already enabled
            if not was_enabled:
                time.sleep(0.3)
                m704.WSetEna.value = 1
                m704.write()
            time.sleep(0.5)
            
            # 3. VERIFY - the device must read back what was written
            m704.read()
            got = (m704.WSetEna.value, m704.WSetMod.value, getattr(m704, point).value)
            if got != (1, mod, raw):
                return False, (f"Command not applied: read back WSetEna={got[0]}, "
                               f"WSetMod={got[1]}, {point}={got[2]} (expected 1, {mod}, {raw})")
            logger.debug(f"Command sent: WSetMod={mod}, {point}={raw}, WSetEna=1")
            
            # 5. START SOFTWARE TIMEOUT if requested
            if duration_s and duration_s > 0:
                self._start_command_timer(duration_s)
                return True, f"Command Sent: {requested} ({point}={raw}) [timeout: {duration_s}s]"
            
            return True, f"Command Sent: {requested} ({point}={raw})"
        
        try:
            return self._with_retry(_do_send, max_retries=2)
        except Exception as e:
            return False, str(e)
    
    def _start_command_timer(self, duration_s: float) -> None:
        """Call reset_control_state() after duration_s, on a timer thread (see send_command)."""
        def _on_timeout():
            logger.warning(f"Software timeout ({duration_s}s) expired — resetting control "
                           f"[approved workaround #114 B3: software timeout]")
            try:
                self.reset_control_state()
            except Exception as e:
                logger.error(f"Failed to reset on timeout: {e}")
        
        with self._command_timer_lock:
            self._command_timer = threading.Timer(duration_s, _on_timeout)
            self._command_timer.daemon = True  # Don't block exit
            self._command_timer.start()
        logger.info(f"Software timeout set: {duration_s}s "
                    f"[approved workaround #114 B3: software timeout]")
    
    def _write_regs(self, addr: int, values: List[int]) -> None:
        """Write raw registers through the device (FC06 for one, FC16 for more); traced (#124)."""
        self.dev.write(addr, struct.pack(f'>{len(values)}H', *values))
    
    def _write_17000_release(self) -> None:
        """Disable 17000 dispatch first, then put 17023-17027 back to their at-rest values.
        
        Tries every write even if one fails, then raises the first error.
        """
        errors = []
        for addr, values in ((self.DISP_ENA, [0]), (self.DISP_MOD, [0]), (self.DISP_W, [0]),
                             (self.DISP_TMOUT, [0xFFFF, 0xFFFF]), (self.DISP_SOC, [200])):
            try:
                self._write_regs(addr, values)
            except Exception as e:
                errors.append(e)
        if errors:
            raise errors[0]
    
    def _release_17000_if_active(self) -> bool:
        """Put 17022-17027 back at rest unless they already are (#157). True if they are.
        
        The device timeout clears only 17022 and leaves the old command in
        17023-17027 (measured, #159), so all six are checked, not just 17022.
        A Modbus exception on the read means the block isn't there (other
        firmware): nothing to release. Other read errors are raised.
        """
        try:
            regs = self.read_registers(self.DISP_ENA, 6)
        except ModbusExceptionError:
            return True
        if regs == self.DISP_AT_REST:
            return True
        logger.info(f"Releasing 17000 dispatch: 17022-17027 = {regs} -> at rest [#157]")
        self._write_17000_release()
        return self.read_registers(self.DISP_ENA, 6) == self.DISP_AT_REST
    
    def _send_command_17000(self, command: BatteryCommand, duration_s: Optional[int],
                            dry_run: bool, target_soc: Optional[float]) -> Tuple[bool, str]:
        """Battery dispatch through registers 17022-17027 (#157).
        
        FranklinWH does not document these registers. Tested on one site,
        V12R02B60D00 and V12R02B65D00, where M704 refuses charge (#92):
        charge 1000-5000 W and discharge 2000-5000 W, stopping at the target SoC.
        
        - Watts only; a percent command is refused, not converted.
        - 0 W releases the dispatch (17022 = 0).
        - M704 is released first (WSetEna = 0): one backend at a time.
        - Write order: timeout, target SoC, power, mode, then enable. Every
          value is read back; on a mismatch or a refused write the block is
          released.
        - The target SoC must be beyond the current SoC (E003/E005); the
          SoC is read first and the command refused if it can't be (E008).
        - A device timeout is always set: duration_s, or
          DISP_DEFAULT_TIMEOUT_S, capped at DISP_MAX_TIMEOUT_S. Expiry clears
          17022 (measured, #159); duration_s also starts the software
          timeout, as on the M704 path.
        """
        if command.mode == ControlMode.W_MAX_PCT:
            return False, "backend='17000' takes watts (mode WATTS); a percent command is not converted"
        if not self._disp17000_warned:
            logger.warning("Battery dispatch through registers 17022-17027: "
                           "FranklinWH does not document them; tested on V12R02B60D00 and V12R02B65D00, one site (#157)")
            self._disp17000_warned = True
        
        watts = self._validate_power(command.power_watts)
        if watts == 0:
            if dry_run:
                return True, "Dry Run: release 17000 dispatch (17022 = 0)"
            try:
                ok = self._with_retry(self._release_17000_if_active, max_retries=2)
            except Exception as e:
                return False, str(e)
            return (True, "17000 dispatch released") if ok else (False, "17000 dispatch release not applied")
        
        op, mode = ('charge', 1) if watts > 0 else ('discharge', 2)
        if target_soc is None:
            if op == 'charge':
                target_soc = self.ABSOLUTE_MAX_SOC
            else:
                reserve, _ = self.get_effective_reserve_level()
                if reserve is None:
                    return False, ("E007: Reserve level unknown (aGate mode not read or not recognised). "
                                   "Discharge refused.")
                target_soc = min(reserve + self.SAFETY_MARGIN_PCT, self.ABSOLUTE_MAX_SOC)
        # The target must be on the far side of the current SoC (#159): the
        # aGate accepts a discharge target above SoC, so check it here.
        current_soc = self.read_battery_status().get('soc')
        if current_soc is None:
            return False, "E008: Current SoC unknown (battery status not read). Command refused."
        ok, msg, _ = self.validate_soc_safety(target_soc, current_soc, op)
        if not ok:
            return False, msg
        
        timeout_s = int(duration_s) if duration_s and duration_s > 0 else self.DISP_DEFAULT_TIMEOUT_S
        if timeout_s > self.DISP_MAX_TIMEOUT_S:
            logger.warning(f"17000 device timeout {timeout_s}s capped at {self.DISP_MAX_TIMEOUT_S}s")
            timeout_s = self.DISP_MAX_TIMEOUT_S
        w_raw = int(round(abs(watts)))
        soc_raw = int(round(target_soc * 10))
        tm = [timeout_s >> 16, timeout_s & 0xFFFF]
        expected = [1, mode, w_raw] + tm + [soc_raw]
        summary = f"{op} {w_raw}W to {target_soc:g}% SoC, device timeout {timeout_s}s"
        
        if dry_run:
            return True, (f"Dry Run: 17000 dispatch {summary} (17025-26={timeout_s}, 17027={soc_raw}, "
                          f"17024={w_raw}, 17023={mode}, 17022=1)")
        
        def _do_send():
            self.cancel_command_timer()
            # One backend at a time: release M704 first (#157)
            m704 = self.get_model(704)
            if m704:
                m704.read()
                if m704.WSetEna.value == 1:
                    logger.info("Releasing M704 (WSetEna = 0) before 17000 dispatch [#157]")
                    m704.WSetEna.value = 0
                    m704.WSetEna.write()
            try:
                self._write_regs(self.DISP_TMOUT, tm)
                self._write_regs(self.DISP_SOC, [soc_raw])
                self._write_regs(self.DISP_W, [w_raw])
                self._write_regs(self.DISP_MOD, [mode])
                self._write_regs(self.DISP_ENA, [1])
            except Exception:
                self._safe_release_17000()
                raise
            time.sleep(0.5)
            got = self.read_registers(self.DISP_ENA, 6)
            if got != expected:
                self._safe_release_17000()
                return False, (f"Command not applied: read back 17022-17027 = {got} "
                               f"(expected {expected}); 17000 dispatch released")
            logger.info(f"17000 dispatch: {summary} [#157]")
            if duration_s and duration_s > 0:
                self._start_command_timer(duration_s)
            return True, f"Command Sent (17000): {summary}"
        
        try:
            return self._with_retry(_do_send, max_retries=2)
        except Exception as e:
            return False, str(e)
    
    def _safe_release_17000(self) -> None:
        """Best-effort release after a failed 17000 command; logs, never raises."""
        try:
            self._write_17000_release()
        except Exception as e:
            logger.error(f"Could not release 17000 dispatch: {e}")
    
    @_io
    def read_battery_dispatch_status(self) -> Dict[str, Any]:
        """Read the 17000 dispatch block and battery state (#157).
        
        Registers 17010-17014 and 17022-17027, which FranklinWH does not
        document (measured on V12R02B60D00 and V12R02B65D00). battery_power_w uses the device
        sign, as read_battery_status() does: positive = discharging.
        Returns {} on failure.
        """
        try:
            r = self.read_register_ranges([(17010, 5), (self.DISP_ENA, 6)])
        except Exception as e:
            self._record_read_failure('17000 dispatch status', e)
            return {}
        self._record_io_success()
        return self._dispatch_from_regs(r)

    def _dispatch_from_regs(self, r: Dict[int, int]) -> Dict[str, Any]:
        """Decode 17010-17014 and 17022-17027 (raw uint16 by address) into the dispatch status dict."""
        tm = (r[17025] << 16) | r[17026]
        return {
            'enabled': r[17022] == 1,
            'mode': r[17023],
            'mode_name': self.DISP_MODES.get(r[17023], f'Unknown({r[17023]})'),
            'power_w': r[17024],
            'timeout_s': None if tm == 0xFFFFFFFF else tm,
            'target_soc_pct': r[17027] / 10,
            'battery_power_w': r[17010] - 0x10000 if r[17010] >= 0x8000 else r[17010],
            'battery_soc_pct': r[17013] / 10,
            'battery_state': r[17014],
            'battery_state_name': self.DISP_BATTERY_STATES.get(r[17014], f'Unknown({r[17014]})'),
        }

    @_io
    def dispatch_source(self) -> Dict[str, Any]:
        """Which control path is forcing the battery: Model 704 or the 17000 block (#197).

        Read-only. Reads M704 (WSetEna, WSetMod, WSet, WSetPct), 17022-17027
        and 15016. Measured on one site (V12R02B65D00, 2026-12-14): during a
        17000 dispatch M704 reads [0, 0, 0, 0], so a WSet check alone misses
        it; after the device timeout only 17022 returns to 0, so 'enabled'
        keys on 17022 and 17023-17027 may hold the last command.

        Returns:
            kind: 'sunspec' (WSetEna = 1), '17000' (17022 = 1), 'both',
                None (both read and both off) or 'unknown' (a path that is
                off could not be read, e.g. a firmware that refuses 17000).
            mode ('charge' / 'discharge' / None), w (watts, magnitude) and
                target_soc_pct (17000 only): of the active path; of the M704
                path when both are on.
            sunspec: {enabled, mode (WSetMod raw), w, pct} in the device sign
                (positive = discharge), or None if M704 was not read.
            '17000': {enabled, mode, mode_name, w, target_soc_pct, timeout_s},
                or None if the block was not read.
            status_15016: {value, symbol, status} or None. 6 reads
                'Dispatch (inferred)'; the library does not name the sender.
            errors: what failed to read, by part.
        The library reports; naming the cause (VPP, another controller) is
        the client's decision.
        """
        from .constants import EXTENSION_REGISTRY
        errors: Dict[str, str] = {}
        sunspec = None
        try:
            m704 = self.get_model(704)
            if not m704:
                raise ConnectionError("Model 704 not available")
            m704.read()
            w_sf = self._get_scale_factor(m704, 'WSet_SF')
            pct_sf = self._get_scale_factor(m704, 'WSetPct_SF')
            sunspec = {
                'enabled': m704.WSetEna.value == 1,
                'mode': m704.WSetMod.value,
                'w': (m704.WSet.value or 0) * 10 ** w_sf,
                'pct': (m704.WSetPct.value or 0) * 10 ** pct_sf,
            }
        except Exception as e:
            errors['m704'] = str(e)
        disp = None
        try:
            r = self.read_register_ranges([(self.DISP_ENA, 6)])
            tm = (r[17025] << 16) | r[17026]
            disp = {
                'enabled': r[17022] == 1,
                'mode': r[17023],
                'mode_name': self.DISP_MODES.get(r[17023], f'Unknown({r[17023]})'),
                'w': r[17024],
                'target_soc_pct': r[17027] / 10,
                'timeout_s': None if tm == 0xFFFFFFFF else tm,
            }
        except Exception as e:
            errors['17000'] = str(e)
        status = None
        try:
            v = self.read_registers(15016, 1)[0]
            p = EXTENSION_REGISTRY[15016]
            status = {'value': v, 'symbol': p['symbols'].get(v), 'status': p['status']}
        except Exception as e:
            errors['15016'] = str(e)

        s_on = sunspec['enabled'] if sunspec else None
        d_on = disp['enabled'] if disp else None
        if s_on and d_on:
            kind = 'both'
        elif s_on:
            kind = 'sunspec'
        elif d_on:
            kind = '17000'
        elif s_on is False and d_on is False:
            kind = None
        else:
            kind = 'unknown'
        mode = w = target = None
        if s_on:
            if sunspec['mode'] == 1:
                signed = sunspec['w']
            else:
                signed = sunspec['pct'] / 100 * (self.RATED_MAX_DISCHARGE_W if sunspec['pct'] > 0
                                                 else self.RATED_MAX_CHARGE_W)
            mode = 'discharge' if signed > 0 else 'charge' if signed < 0 else None
            w = abs(signed)
        elif d_on:
            mode = {1: 'charge', 2: 'discharge'}.get(disp['mode'])
            w, target = disp['w'], disp['target_soc_pct']
        if not errors:
            self._record_io_success()
        return {'kind': kind, 'mode': mode, 'w': w, 'target_soc_pct': target,
                'sunspec': sunspec, '17000': disp, 'status_15016': status, 'errors': errors}

    # Non-SunSpec view (#188). Blocks are read one at a time so a block the
    # firmware refuses doesn't hide the others: (name, first, end exclusive).
    NON_SUNSPEC_BLOCKS = (('extension', 15000, 15044), ('155xx', 15500, 15514),
                          ('160xx', 16000, 16003), ('17000', 17000, 17066))
    # Battery group, in display order: (address, label). Where two registers
    # carry the same quantity both are listed.
    NON_SUNSPEC_BATTERY = (
        (15021, 'aPower count'), (17001, 'Storage unit count'),
        (15035, 'State of charge'), (15036, 'State of health'),
        (17010, 'Battery power (+ = discharging)'), (17012, 'Battery DC voltage'),
        (17011, 'aPower AC voltage'), (17014, 'Battery state'),
        (15016, 'Operating status'), (17044, 'Energy rating'),
        (15018, 'Max charge rating'), (15019, 'Max discharge rating'),
        (17065, 'Active reserve'), (16001, 'Active reserve'),
    )
    NON_SUNSPEC_DISPATCH_RANGES = ((17010, 5), (DISP_ENA, 6))
    NON_SUNSPEC_NOTE = ("FranklinWH does not document these registers; values come from "
                        "measurement on one site.")
    _NS_HIDDEN = ('unknown', 'UNKNOWN', 'ZERO')

    @staticmethod
    def non_sunspec_points() -> Dict[int, Dict[str, Any]]:
        """Every Non-SunSpec point by address: EXTENSION_REGISTRY plus the 17000 map (#188).

        Pad entries of the 17000 map are left out. Each point: addr, name,
        label, type, size, sf, units, status, symbols ({int: str}), source
        ('extension' or '17000'). Data only, no I/O.
        """
        from . import codec
        from .constants import EXTENSION_REGISTRY
        from .register_maps import load_register_map
        pts: Dict[int, Dict[str, Any]] = {}
        for addr, e in EXTENSION_REGISTRY.items():
            pts[addr] = {'addr': addr, 'name': e['name'], 'label': e['name'], 'type': e['type'],
                         'size': codec.size(e['type']), 'sf': e.get('sf') or 0,
                         'units': e.get('units'), 'status': e['status'],
                         'symbols': dict(e.get('symbols') or {}), 'source': 'extension'}
        for p in load_register_map('franklinwh_17000')['points']:
            if p['type'] == 'pad':
                continue
            type_ = 'uint16' if p['type'] == 'enum16' else p['type']
            pts[p['addr']] = {'addr': p['addr'], 'name': p['name'], 'label': p['label'], 'type': type_,
                              'size': p['size'], 'sf': p.get('sf') or 0, 'units': p.get('units'),
                              'status': p['status'],
                              'symbols': {int(k): v for k, v in (p.get('symbols') or {}).items()},
                              'source': '17000'}
        return dict(sorted(pts.items()))

    def _m1_model(self) -> Optional[str]:
        """M1 Md from the last scan, e.g. "aGate X"; None when M1 hasn't been read (#194)."""
        m1 = self.get_model(1)
        md = getattr(getattr(m1, 'Md', None), 'value', None) if m1 else None
        return (str(md).strip() or None) if md is not None else None

    def _quirk_key(self, firmware: Optional[str], model: Optional[str]):
        """(firmware, model) for a quirks lookup: the scanned M1 Vr and Md unless given (#194)."""
        if firmware is None:
            firmware = self._firmware_suffix()[len(', firmware '):] or None
            if model is None:
                model = self._m1_model()
        return firmware, model

    def dispatch_support(self, firmware: Optional[str] = None,
                         model: Optional[str] = None) -> Dict[str, Any]:
        """firmware_quirks.json's record of 17000 dispatch for this firmware (#188).

        Reports, never decides: see firmware_quirks.dispatch_support(). With no
        firmware given, uses M1 Vr and Md from the last scan (None if not read).
        """
        from .firmware_quirks import dispatch_support
        return dispatch_support(*self._quirk_key(firmware, model))

    def charge_paths(self, firmware: Optional[str] = None,
                     model: Optional[str] = None) -> Dict[str, Any]:
        """firmware_quirks.json's record of each charge path for this aGate (#194).

        Reports, never decides: see firmware_quirks.charge_paths(). With no
        firmware given, uses M1 Vr and Md from the last scan.
        """
        from .firmware_quirks import charge_paths
        return charge_paths(*self._quirk_key(firmware, model))

    @_io
    def read_non_sunspec(self, include_other: bool = False,
                         include_unknown: bool = False) -> Dict[str, Any]:
        """Read the FranklinWH registers outside SunSpec, grouped for display (#188).

        Groups: 'battery' (NON_SUNSPEC_BATTERY), 'dispatch' (as
        read_battery_dispatch_status(), plus 'support' from dispatch_support();
        {} when the 17000 block failed), 'dispatch_support' (always, so a
        refused 17000 block still says where this firmware stands, #193) and,
        with include_other, 'other': every
        remaining point of EXTENSION_REGISTRY and the 17000 map. Unknown and
        ZERO points are in 'other' only with include_unknown.

        Each point: addr, name, label, value (scaled; None when its block
        failed), raw (register words), units, status (as the registry or map
        gives it), symbol (enum text or None), source. 'errors' maps each
        block that failed to its error. Read-only: writes nothing.
        """
        from . import codec
        pts = self.non_sunspec_points()
        battery_addrs = [a for a, _ in self.NON_SUNSPEC_BATTERY]
        dispatch_addrs = {a for start, n in self.NON_SUNSPEC_DISPATCH_RANGES for a in range(start, start + n)}
        other_addrs = []
        if include_other:
            other_addrs = [a for a, p in pts.items()
                           if a not in battery_addrs and a not in dispatch_addrs
                           and (include_unknown or p['status'] not in self._NS_HIDDEN)]
        regs: Dict[int, int] = {}
        errors: Dict[str, str] = {}
        failed = set()
        for block, first, end in self.NON_SUNSPEC_BLOCKS:
            ranges = [(a, pts[a]['size']) for a in battery_addrs + other_addrs if first <= a < end]
            if block == '17000':
                ranges += list(self.NON_SUNSPEC_DISPATCH_RANGES)
            if not ranges:
                continue
            try:
                # 17000-17065 answer as one block on every scan: one request
                gap = (end - first) if block == '17000' else 8
                regs.update(self.read_register_ranges(ranges, gap=gap))
            except Exception as e:
                errors[block] = str(e)
                failed.add(block)
                logger.warning(f"Non-SunSpec read of block {block} failed: {e}{self._firmware_suffix()}")

        def block_of(addr):
            return next(b for b, first, end in self.NON_SUNSPEC_BLOCKS if first <= addr < end)

        def point(addr, label=None):
            p = pts[addr]
            out = {'addr': addr, 'name': p['name'], 'label': label or p['label'], 'value': None,
                   'raw': None, 'units': p['units'], 'status': p['status'], 'symbol': None,
                   'source': p['source']}
            if block_of(addr) in failed:
                return out
            words = [regs[addr + i] for i in range(p['size'])]
            raw = codec.decode(words, p['type'])
            out['raw'] = words
            out['value'] = round(raw * 10 ** p['sf'], max(0, -p['sf'])) if p['sf'] else raw
            out['symbol'] = p['symbols'].get(raw)
            return out

        support = self.dispatch_support()
        dispatch: Dict[str, Any] = {}
        if '17000' not in failed:
            dispatch = self._dispatch_from_regs(regs)
            dispatch['support'] = support
        if not errors:
            self._record_io_success()
        result = {
            'documented_by_franklinwh': False,
            'note': self.NON_SUNSPEC_NOTE,
            'firmware': self._firmware_suffix()[len(', firmware '):] or None,
            'battery': [point(a, label) for a, label in self.NON_SUNSPEC_BATTERY],
            'dispatch': dispatch,
            'dispatch_support': support,
            'errors': errors,
        }
        if include_other:
            result['other'] = [point(a) for a in other_addrs]
        return result

    @_io
    def _read_dispatch_state(self) -> Dict[str, Any]:
        """Read back the active setpoint (M704) and battery DC power (M714).
        
        Both are returned in the BatteryCommand convention
        (positive = charge, negative = discharge).
        """
        def _do_read():
            m704 = self.get_model(704)
            if not m704:
                raise ConnectionError("Model 704 not available")
            m704.read()
            pct_sf = self._get_scale_factor(m704, 'WSetPct_SF')
            # Hardware WSetPct: positive = discharge, negative = charge
            hw_pct = (m704.WSetPct.value or 0) * (10 ** pct_sf)
            rated = self.RATED_MAX_DISCHARGE_W if hw_pct > 0 else self.RATED_MAX_CHARGE_W
            if m704.WSetMod.value == 1:
                # Watts mode: hardware WSet positive = discharge
                w_sf = self._get_scale_factor(m704, 'WSet_SF')
                commanded_w = -(m704.WSet.value or 0) * (10 ** w_sf)
            else:
                commanded_w = -hw_pct / 100 * rated
            
            m714 = self.get_model(714)
            if not m714:
                raise ConnectionError("Model 714 not available")
            m714.read()
            sf_w = self._get_scale_factor(m714, 'DCW_SF')
            # M714.DCW: positive = out of battery (discharge)
            dcw = self._m714_total_dcw(m714, sf_w)
            return {
                'enabled': m704.WSetEna.value == 1,
                'wset_pct': hw_pct,
                'commanded_w': commanded_w,
                'actual_w': -dcw,
            }
        return self._with_retry(_do_read, max_retries=2)
    
    def verify_dispatch(
        self,
        expected_w: float,
        tolerance_pct: float = 20.0,
        min_response_w: float = 50.0,
        timeout_s: float = 0.0,
        poll_interval_s: float = 2.0,
        min_tolerance_w: float = 100.0,
        min_verify_w: float = 150.0,
    ) -> Dict[str, Any]:
        """Verify that a dispatched command actually took effect.
        
        Reads back the setpoint and the battery's DC power rather than
        trusting the write. The device accepts setpoints it then ignores
        (e.g. a positive hardware WSetPct), so a successful send_command()
        is not evidence the battery moved.
        
        Args:
            expected_w: The command that was sent, BatteryCommand convention
                (positive = charge, negative = discharge, 0 = released).
            tolerance_pct: Allowed deviation of setpoint and battery power
                from expected_w, as a percentage of |expected_w|.
            min_response_w: Battery power below this counts as not moving.
            timeout_s: Keep polling up to this long for the battery to
                respond (it ramps); 0 checks once.
            poll_interval_s: Delay between polls when timeout_s > 0.
            min_tolerance_w: Floor on the allowed deviation. M714.DCW reads
                in 100 W steps, so a percentage alone fails small commands.
            min_verify_w: Below this |expected_w| only the setpoint is
                checked; battery power is too coarse to confirm it.
        
        Returns dict with:
            ok: setpoint matches and battery power is within tolerance
            dispatched: setpoint matches and the battery is moving the
                expected way (may still be outside tolerance)
            enabled, commanded_w, actual_w, expected_w, reason
        """
        deadline = time.monotonic() + max(timeout_s, 0.0)
        while True:
            result = self._evaluate_dispatch(expected_w, tolerance_pct, min_response_w,
                                             min_tolerance_w, min_verify_w)
            if result['ok'] or time.monotonic() + poll_interval_s > deadline:
                break
            time.sleep(poll_interval_s)
        
        if not result['ok']:
            logger.warning(f"Dispatch not verified: {result['reason']} "
                           f"(expected {expected_w:.0f}W, setpoint {result['commanded_w']}, "
                           f"battery {result['actual_w']})")
        return result
    
    def _evaluate_dispatch(self, expected_w: float, tolerance_pct: float,
                           min_response_w: float, min_tolerance_w: float = 100.0,
                           min_verify_w: float = 150.0) -> Dict[str, Any]:
        """Single readback for verify_dispatch()."""
        result = {
            'ok': False, 'dispatched': False, 'enabled': None,
            'commanded_w': None, 'actual_w': None, 'expected_w': expected_w,
            'reason': '',
        }
        try:
            state = self._read_dispatch_state()
        except Exception as e:
            result['reason'] = f"readback failed: {e}"
            return result
        
        enabled = state['enabled']
        commanded = state['commanded_w']
        actual = state['actual_w']
        result.update(enabled=enabled, commanded_w=round(commanded), actual_w=round(actual))
        
        if expected_w == 0:
            result['ok'] = result['dispatched'] = not enabled
            result['reason'] = 'control released' if not enabled else 'control still enabled (WSetEna=1)'
            return result
        
        tolerance_w = max(abs(expected_w) * tolerance_pct / 100, min_tolerance_w)
        same_direction = (commanded > 0) == (expected_w > 0) and commanded != 0
        
        if not enabled:
            result['reason'] = 'control not enabled (WSetEna=0)'
        elif not same_direction or abs(commanded - expected_w) > tolerance_w:
            result['reason'] = f"setpoint mismatch ({commanded:.0f}W)"
        elif abs(expected_w) < min_verify_w:
            # Too small to confirm against 100 W DCW steps; the setpoint is all we can check
            result['ok'] = result['dispatched'] = True
            result['reason'] = 'setpoint verified (below battery power resolution)'
        elif abs(actual) < min_response_w or (actual > 0) != (expected_w > 0):
            result['reason'] = f"battery not responding ({actual:.0f}W)"
        else:
            result['dispatched'] = True
            if abs(actual - expected_w) > tolerance_w:
                result['reason'] = f"battery power {actual:.0f}W outside ±{tolerance_pct:.0f}%"
            else:
                result['ok'] = True
                result['reason'] = 'verified'
        return result
            
    def dispatch(
        self,
        action: str,
        power: Optional[Union[int, float, str]] = None,
        duration: Optional[Union[int, str]] = None,
        target_soc: Optional[float] = None,
        blocking: bool = False,
        dry_run: bool = False
    ) -> Tuple[bool, str]:
        """High-level dispatch function emulating dashboard control options.
        
        This consolidates charge, discharge, standby, and stop actions, with 
        dynamic duration parsing (seconds, 'HH:MM:SS', '1h', etc.) and power 
        specifications (watts, percentages '40%', or 'max'), plus target SOC monitoring.
        
        Args:
            action: Action to perform: 'charge', 'discharge', 'standby', 'stop'
            power: Power rate. Can be numeric Watts, a string representing 
                   percentage rate (e.g. '40%'), or 'max'. Required for charge/discharge.
            duration: Optional running time. Can be numeric seconds or string 
                      duration (e.g. 'HH:MM:SS', '1h', '30m').
            target_soc: Optional target SoC percentage. The command will automatically
                        stop and release control when this SoC is reached.
            blocking: If True, blocks execution and runs an active status monitoring 
                      loop that verifies SoC and timer progress. If False, runs one-shot 
                      with asynchronous software timer reversion.
            dry_run: If True, simulates the action without sending commands.
            
        Returns:
            Tuple[bool, str]: (Success status, descriptive message)
        """
        from .types import BatteryCommand, ControlMode
        
        action = action.strip().lower()
        if action not in ('charge', 'discharge', 'standby', 'stop'):
            raise ValueError(f"Invalid dispatch action: {action}. Choose from: charge, discharge, standby, stop")
            
        # 1. Handle Stop Action
        if action == 'stop':
            if dry_run:
                return True, "Dry Run: Would release control and reset control state"
            success = self.reset_control_state()
            return success, "Control released" if success else "Failed to release control"
            
        # 2. Parse Duration
        duration_s = None
        if duration is not None:
            try:
                duration_s = self._parse_duration(duration)
            except Exception as e:
                return False, f"Failed to parse duration: {e}"
                
        # 3. Resolve Power Level. "N%" is sent as a percent (WSetPct), never
        # converted to watts (#114 B1). "max" is the rated maximum in watts.
        resolved_power = 0.0
        resolved_pct = None
        if action in ('charge', 'discharge'):
            if power is None:
                raise ValueError(f"Power parameter is required for action '{action}'")
                
            try:
                if isinstance(power, str):
                    power_str = power.strip().lower()
                    if power_str in ('max', 'max-charge', 'max-discharge'):
                        if action == 'charge':
                            resolved_power = self.RATED_MAX_CHARGE_W
                        else:
                            resolved_power = self.RATED_MAX_DISCHARGE_W
                    elif power_str.endswith('%'):
                        resolved_pct = float(power_str[:-1])
                        if resolved_pct < 0 or resolved_pct > 100:
                            raise ValueError("Power percentage must be between 0% and 100%")
                    else:
                        resolved_power = float(power_str)
                else:
                    resolved_power = float(power)
            except Exception as e:
                return False, f"Failed to parse/resolve power: {e}"
                
            # Normalize direction: charge is positive, discharge is negative
            resolved_power = abs(resolved_power)
            if action == 'discharge':
                resolved_power = -resolved_power
                if resolved_pct is not None:
                    resolved_pct = -resolved_pct
                
        # 4. Construct Command
        if resolved_pct is not None:
            cmd = BatteryCommand(mode=ControlMode.W_MAX_PCT, power_pct=resolved_pct)
            resolved_power = resolved_pct  # only its sign is used below
            amount = f"{abs(resolved_pct)}%"
        else:
            cmd = BatteryCommand(power_watts=resolved_power, mode=ControlMode.WATTS)
            amount = f"{abs(resolved_power)}W"
        
        # 5. Handle Target SOC Check and Loops (if Blocking is requested)
        if blocking:
            if dry_run:
                msg = f"Dry Run: Would start blocking loop for {action} at {amount}"
                if target_soc is not None:
                    msg += f" targeting {target_soc}%"
                if duration_s is not None:
                    msg += f" for {duration_s}s"
                return True, msg
                
            # Perform initial SoC validation
            status = self.read_battery_status()
            current_soc = status.get('soc', 0.0)
            
            if target_soc is not None:
                is_charge = resolved_power > 0
                operation = 'charge' if is_charge else 'discharge'
                
                # Run safety validation (reserve limits, margins)
                is_valid, val_msg, _ = self.validate_soc_safety(
                    target_soc=target_soc,
                    current_soc=current_soc,
                    operation=operation
                )
                if not is_valid:
                    return False, f"SoC Safety Validation Failed: {val_msg}"
                    
                # Check if already at target
                if is_charge and current_soc >= target_soc:
                    return True, f"Already at target SoC ({current_soc:.1f}% >= {target_soc:.1f}%)"
                elif not is_charge and current_soc <= target_soc:
                    return True, f"Already at target SoC ({current_soc:.1f}% <= {target_soc:.1f}%)"
                    
            # Send initial control command (without a software timer as we actively loop)
            success, msg = self.send_command(cmd, duration_s=None, dry_run=False)
            if not success:
                return False, f"Failed to send dispatch command: {msg}"
                
            # Blocking loop execution
            start_time = time.time()
            check_interval = 5.0
            try:
                while True:
                    # Check duration
                    if duration_s is not None and (time.time() - start_time) >= duration_s:
                        logger.info(f"Dispatch duration of {duration_s}s elapsed")
                        break
                        
                    # Check SoC
                    status = self.read_battery_status()
                    current_soc = status.get('soc', 0.0)
                    
                    if target_soc is not None:
                        is_charge = resolved_power > 0
                        if is_charge and current_soc >= target_soc:
                            logger.info(f"Target SoC ({target_soc}%) reached at {current_soc:.1f}%")
                            break
                        elif not is_charge and current_soc <= target_soc:
                            logger.info(f"Target SoC ({target_soc}%) reached at {current_soc:.1f}%")
                            break
                            
                    time.sleep(check_interval)
            except KeyboardInterrupt:
                logger.info("Dispatch loop interrupted by user")
            finally:
                self.reset_control_state()
                
            return True, f"Completed dispatch of {action} to target"
            
        else:
            # 6. One-shot Asynchronous Dispatch (relying on software watchdog timer)
            return self.send_command(cmd, duration_s=duration_s, dry_run=dry_run)
            
    def _parse_duration(self, duration: Union[int, float, str]) -> int:
        """Parse HH:MM:SS, time suffixes ('1h', '30m'), or raw seconds into integer seconds."""
        if isinstance(duration, (int, float)):
            return int(duration)
            
        if isinstance(duration, str):
            val_str = duration.strip().lower()
            if not val_str:
                return 0
                
            # Format: HH:MM:SS or MM:SS
            if ":" in val_str:
                parts = val_str.split(":")
                if len(parts) == 3:
                    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                elif len(parts) == 2:
                    return int(parts[0]) * 60 + int(parts[1])
                else:
                    raise ValueError(f"Invalid HH:MM:SS format: {duration}")
                    
            # Suffix formats: e.g. "1.5h", "90m", "45s"
            import re
            match = re.match(r"^^([\d.]+)\s*(h|m|s|hr|min|sec)?$", val_str)
            if match:
                value = float(match.group(1))
                unit = match.group(2)
                if unit in ('h', 'hr'):
                    return int(value * 3600)
                elif unit in ('m', 'min'):
                    return int(value * 60)
                else:
                    return int(value)
                    
        raise ValueError(f"Invalid duration value/format: {duration}")

    @_io
    def reset_control_state(self, handshake_wait_s: float = 1.0) -> bool:
        """Reset aGate to known clean state (idle)."""
        def _do_reset():
            logger.info("Resetting control state to idle...")
            
            m704 = self.get_model(704)
            if not m704:
                raise ConnectionError("Model 704 not available for reset")
            
            # Release both backends (#157)
            released_17000 = self._release_17000_if_active()
            
            m704.read()
            logger.info(f"Before reset: WSetEna={m704.WSetEna.value}, WSetPct={m704.WSetPct.value}, WSet={m704.WSet.value}")
            
            # Standby Handshake: If remote control is active, force 0W and wait for handoff
            if m704.WSetEna.value == 1 and handshake_wait_s > 0:
                logger.info(f"Performing standby handshake: forcing 0W and waiting {handshake_wait_s}s... "
                            f"[approved workaround #114 B3: standby handshake]")
                m704.WSetPct.value = 0
                m704.WSet.value = 0
                m704.write()
                time.sleep(handshake_wait_s)
                
            m704.WSetEna.value = 0
            m704.WSetPct.value = 0
            m704.WSet.value = 0
            
            m704.write()
            time.sleep(0.5)
            
            m704.read()
            success = (m704.WSetEna.value == 0 and m704.WSetPct.value == 0 and released_17000)
            
            if success:
                logger.info(f"✓ Reset successful: WSetEna={m704.WSetEna.value}, WSetPct={m704.WSetPct.value}")
            else:
                logger.warning(f"Reset verification failed: WSetEna={m704.WSetEna.value}, WSetPct={m704.WSetPct.value}")
            
            return success
        
        try:
            return self._with_retry(_do_reset, max_retries=2)
        except Exception as e:
            logger.error(f"Reset failed: {e}")
            return False
    
    @_io
    def read_alarms(self, refresh: bool = True) -> Dict[str, Any]:
        """
        Read all alarm and status points from the aGate.
        
        Reports only; deciding what to do about an alarm is up to the caller.
        
        Args:
            refresh: read models 701, 713, 714 and 502 from the device first.
                Pass False if they were read moments ago (e.g. in the same poll).
        
        Returns dict with the raw values (system_alrm = M701.Alrm,
        dc_port_alrm = M714.PrtAlrms, battery_sta = M713.Sta,
        solar_evt = M502.Evt, vendor_info = M701.MnAlrmInfo) and 'decoded',
        which names every active alarm (see _decode_alarms). vendor_info is ''
        when MnAlrmInfo holds the fixed placeholder text the aGate always
        returns; vendor_info_raw keeps the string as read (#136).
        
        If the read fails, 'error' holds the reason and the values are not
        meaningful: no alarms reported is not the same as no alarms.
        """
        alarms = {
            'system_alrm': 0,
            'dc_port_alrm': 0,
            'battery_sta': 0,
            'solar_evt': 0,
            'vendor_info': '',
            'vendor_info_raw': '',
            'decoded': {},
        }
        
        try:
            models = {mid: self.get_model(mid) for mid in (701, 713, 714, 502)}
            if refresh:
                for model in models.values():
                    if model is not None:
                        model.read()
            m701, m713, m714, m502 = (models[mid] for mid in (701, 713, 714, 502))
            
            if m701 and hasattr(m701, 'Alrm'):
                alarms['system_alrm'] = m701.Alrm.value if m701.Alrm.value else 0
                if hasattr(m701, 'MnAlrmInfo') and m701.MnAlrmInfo.value:
                    text = str(m701.MnAlrmInfo.value).strip('\x00 \t\r\n')
                    alarms['vendor_info_raw'] = text
                    if text != MNALRMINFO_PLACEHOLDER:
                        alarms['vendor_info'] = text
            
            if m714 and hasattr(m714, 'PrtAlrms'):
                alarms['dc_port_alrm'] = m714.PrtAlrms.value if m714.PrtAlrms.value else 0
            
            if m713 and hasattr(m713, 'Sta'):
                alarms['battery_sta'] = m713.Sta.value if m713.Sta.value else 0
            
            if m502 and hasattr(m502, 'Evt'):
                alarms['solar_evt'] = m502.Evt.value if m502.Evt.value else 0
            
            alarms['decoded'] = self._decode_alarms(alarms, m714)
                
        except Exception as e:
            alarms['error'] = str(e)
            self._record_read_failure('alarms', e)
        
        return alarms
    
    def _decode_alarms(self, alarms: Dict[str, Any], m714) -> Dict[str, Any]:
        """Name every active alarm using the SunSpec model definitions.

        M714.PrtAlrms flags which DC ports have an alarm (bit 0 = first port);
        the alarm itself is in that port's DCAlrm. Ports are numbered from 1,
        matching read_battery_status()['individual_batteries']. A port whose DCSta is
        WARNING or ERROR is reported even if PrtAlrms doesn't flag it.
        """
        dc_port = []
        ports = getattr(m714, 'Prt', None) or []
        port_names = _sunspec_symbols(714, 'DCAlrm', group='Prt')
        sta_names = _sunspec_symbols(714, 'DCSta', group='Prt')
        for idx in range(max(32, len(ports))):
            port = ports[idx] if idx < len(ports) else None
            port_alrm = port.DCAlrm.value if port is not None and hasattr(port, 'DCAlrm') else None
            flagged = idx < 32 and alarms['dc_port_alrm'] & (1 << idx)
            if port_alrm:
                dc_port += [f"Port {idx + 1}: {n}" for n in _bit_names(port_alrm, port_names)]
            elif flagged:
                dc_port.append(f"Port {idx + 1}")
            port_sta = port.DCSta.value if port is not None and hasattr(port, 'DCSta') else None
            if sta_names.get(port_sta) in ('WARNING', 'ERROR'):
                dc_port.append(f"Port {idx + 1}: status {sta_names[port_sta]}")
        
        sta = alarms['battery_sta']
        return {
            'system': _bit_names(alarms['system_alrm'], _sunspec_symbols(701, 'Alrm')),
            'dc_port': dc_port,
            'solar': _bit_names(alarms['solar_evt'], _sunspec_symbols(502, 'Evt')),
            'battery_status': _sunspec_symbols(713, 'Sta').get(sta, f'UNDEFINED ({sta})'),
            'vendor_info': alarms['vendor_info'],
        }
    
    def active_alarms(self, alarms: Optional[Dict[str, Any]] = None) -> List[str]:
        """
        Every active alarm by name, from read_alarms() (read now if not given).
        
        Reports only: which alarms should stop operation is for the caller to decide.
        A failed read is reported as an entry ("Alarm read failed: …"), never as
        an empty list, so it cannot pass for "no alarms".
        """
        if alarms is None:
            alarms = self.read_alarms()
        if alarms.get('error'):
            return [f"Alarm read failed: {alarms['error']}"]
        decoded = alarms.get('decoded', {})
        active = list(decoded.get('system', [])) + list(decoded.get('dc_port', []))
        active += [f"Solar: {name}" for name in decoded.get('solar', [])]
        battery = decoded.get('battery_status')
        if battery and battery != 'OK':
            active.append(f"Battery: {battery}")
        return active
    
    def check_blocking_alarms(self) -> Tuple[bool, List[str]]:
        """
        Deprecated: the library reports alarms; deciding which ones block is up
        to the client. Use read_alarms() or active_alarms() and apply your own rule.
        
        Returns (can_operate, blocking_reasons) using a fixed rule that will be
        removed in a future release. Known issue (#46): CRITICAL_BITS were chosen
        from a bit table one bit off from SunSpec model 701; kept unchanged
        until removal. A failed alarm read blocks.
        """
        warnings.warn(
            "check_blocking_alarms() is deprecated: use read_alarms() or "
            "active_alarms() and decide in the client",
            DeprecationWarning, stacklevel=2)
        alarms = self.read_alarms()
        if alarms.get('error'):
            return False, [f"ALARM_READ_FAILED: {alarms['error']}"]
        blocking = []
        
        # Critical system alarm bits
        CRITICAL_BITS = (1 << 0) | (1 << 6) | (1 << 7) | (1 << 13) | (1 << 14)
        if alarms['system_alrm'] & CRITICAL_BITS:
            blocking.append(f"System alarm: 0x{alarms['system_alrm']:08X}")
        
        # DC port electrical faults
        if alarms['dc_port_alrm'] & 0x3F:
            blocking.append(f"DC port alarm: 0x{alarms['dc_port_alrm']:08X}")
        
        # Battery status: SunSpec 713 Sta is 0 OK, 1 WARNING, 2 ERROR
        if alarms['battery_sta'] == self.M713_STA_ERROR:
            blocking.append('BATTERY_FAULT')
        elif alarms['battery_sta'] == self.M713_STA_WARNING:
            logger.warning("Battery reports WARNING (M713.Sta = 1)")
        elif alarms['battery_sta'] not in (self.M713_STA_OK, self.M713_STA_WARNING, self.M713_STA_ERROR):
            logger.warning(f"Battery status not defined by SunSpec (M713.Sta = {alarms['battery_sta']})")
        
        return len(blocking) == 0, blocking
    
    @_io
    def clear_alarms(self) -> Tuple[bool, str]:
        """
        Clear alarms by writing to AlarmReset register.
        
        Writes 1 then 0 to register 1094 (Model 715) via raw Modbus TCP FC06.
        
        Returns (success, message).
        """
        try:
            # Use raw Modbus TCP FC06 (single register write) — sunspec2 client
            # doesn't expose write_register() directly
            sock = self.dev.client.socket
            if not sock:
                return False, "No active Modbus TCP connection"
            
            # Write 1 to AlarmReset (PDU address 1094)
            resp = self._fc06(sock, 1094, 1)
            if len(resp) < 12:
                return False, "AlarmReset write failed (short response)"
            
            time.sleep(0.5)
            
            # Write 0 to clear reset bit
            resp = self._fc06(sock, 1094, 0)
            
            logger.info("Alarm reset command sent (wrote 1 then 0 to reg 1094)")
            return True, "Alarm reset command sent"
            
        except Exception as e:
            logger.error(f"Failed to clear alarms: {e}")
            return False, str(e)
    
    def check_state(self) -> Dict[str, Any]:
        """
        Check current system state and return summary.
        
        Returns dict with:
            - soc: Current state of charge
            - grid_connected: Whether grid is connected and stable
            - grid_power: Current grid power (negative = exporting)
            - grid_voltage: Grid voltage
            - battery_activity: Charging/Discharging/Idle, from measured M714 DCW
            - setpoint_w: Active Modbus setpoint in W (0 if WSetEna=0)
            - measured_dc_w: Measured battery DC power, M714 DCW
            - actual_power: Deprecated alias of setpoint_w (#114 A3)
              setpoint_w and measured_dc_w use the hardware sign:
              positive = discharge, negative = charge
            - wset_ena: Control enabled state
            - ongrid_mode: Current aGate mode
            - conflicts: List of potential conflicts
            - alarms: Active alarm summary
        """
        result = _StateDict({
            'soc': 0,
            'grid_connected': False,
            'grid_power': 0,
            'grid_voltage': 0,
            'battery_activity': 'Unknown',
            'setpoint_w': 0,
            'measured_dc_w': 0,
            'actual_power': 0,
            'wset_ena': 0,
            'ongrid_mode': 'Unknown',
            'conflicts': []
        })
        
        try:
            # Battery status
            bat = self.read_battery_status()
            result['soc'] = bat.get('soc', 0)
            
            # Grid status
            grid = self.read_grid_status()
            result['grid_power'] = grid.get('grid_power_w', 0)
            result['grid_voltage'] = grid.get('voltage_v', 0)
            result['connection_state'] = grid.get('connection_state', 'Unknown')
            # Grid is connected if ConnSt=1 AND voltage in valid range
            voltage_ok = 180 < result['grid_voltage'] < 270
            conn_st_ok = result['connection_state'] == 'Connected'
            result['grid_connected'] = voltage_ok and conn_st_ok
            
            # Control status
            ctl = self.read_control_status()
            wset_ena = ctl.get('wset_enabled', 0)
            wset_pct = ctl.get('wset_pct', 0)
            result['wset_ena'] = wset_ena
            
            # The active setpoint (what was commanded, not what the battery does)
            # Hardware sign: negative = charge, positive = discharge
            if ctl.get('wset_mode') == 1:
                actual_power = (ctl.get('wset_watts') or 0) if wset_ena == 1 else 0
            elif wset_pct < 0:
                actual_power = (wset_pct / 100.0 * self.RATED_MAX_CHARGE_W) if wset_ena == 1 else 0
            else:
                actual_power = (wset_pct / 100.0 * self.RATED_MAX_DISCHARGE_W) if wset_ena == 1 else 0
            result['setpoint_w'] = actual_power
            result['actual_power'] = actual_power
            
            # Battery activity from measured DC power
            dc_power = bat.get('battery_power_w', 0) or 0
            result['measured_dc_w'] = dc_power
            if wset_ena == 1:
                if dc_power < -50:
                    result['battery_activity'] = f'Charging ({abs(dc_power):.0f}W, setpoint {abs(actual_power):.0f}W)'
                elif dc_power > 50:
                    result['battery_activity'] = f'Discharging ({dc_power:.0f}W, setpoint {abs(actual_power):.0f}W)'
                else:
                    result['battery_activity'] = f'Idle (setpoint {actual_power:.0f}W)'
            else:
                # No Modbus control — show actual DC power from native mode
                if dc_power < -50:
                    result['battery_activity'] = f'Charging ({abs(dc_power):.0f}W, aGate native)'
                elif dc_power > 50:
                    result['battery_activity'] = f'Discharging ({dc_power:.0f}W, aGate native)'
                else:
                    result['battery_activity'] = 'Idle (no Modbus control)'
            
            # Native mode and reserve levels
            native = self.read_native_mode()
            if native:
                result['ongrid_mode'] = native.get('mode_name', 'Unknown')
                result['ongrid_mode_raw'] = native.get('mode_raw', -1)
                result['self_reserve_pct'] = native.get('self_reserve_pct', 20)
                result['tou_reserve_pct'] = native.get('tou_reserve_pct', 20)
                
                # Add effective reserve info
                reserve, source = self.get_effective_reserve_level()
                if reserve is not None:
                    result['effective_reserve'] = {
                        'level': reserve,
                        'source': source,
                        'min_operational': reserve + self.SAFETY_MARGIN_PCT,
                    }
            
            # Report alarms (deciding what they mean is up to the caller)
            alarms = self.read_alarms()
            result['alarms'] = {
                'active': self.active_alarms(alarms),
                'system_alrm': alarms.get('system_alrm', 0),
                'decoded': alarms.get('decoded', {}),
            }
            
            # Check for control conflicts
            # Check BOTH wset_ena AND native mode activity (Cloud API doesn't use WSetEna)
            native_mode = result.get('ongrid_mode', 'Unknown')
            
            # Detect if aGate is actively controlling via Cloud API (WSetEna=0 but battery active)
            # Read actual battery DC power from Model 714
            m714 = self.get_model(714)
            battery_dc_power = 0
            if m714:
                try:
                    m714.read()
                    sf_w = self._get_scale_factor(m714, 'DCW_SF')
                    battery_dc_power = m714.DCW.value * (10 ** sf_w) if m714.DCW.value else 0
                except Exception:
                    pass
            
            # Conflict: aGate native mode is actively controlling
            is_active_charging = battery_dc_power < -500 or actual_power < -100
            is_active_discharging = battery_dc_power > 500 or actual_power > 100
            
            # =========================================================================
            # BAND-AID FIX: Context-aware conflict detection (Phase 3 pre-work)
            # Reduces false positives by considering solar/load/grid context
            # Full intent-based detection (Option 2) will replace this in Phase 3
            # =========================================================================
            
            # Read energy context for smarter conflict detection
            ext = self._read_extension_solar()
            solar_power = ext.get('total_solar', 0) if ext else 0
            home_load = ext.get('home_load_ext', 0) if ext else 0
            grid_power = result.get('grid_power', 0)
            
            # Add energy context to result for display
            result['energy_context'] = {
                'solar_w': solar_power,
                'home_load_w': home_load,
                'battery_dc_w': battery_dc_power,
                'grid_w': grid_power,
            }
            
            if wset_ena == 1:
                # WSetEna=1 means WE are controlling — this is our own command, not a conflict
                if is_active_charging or is_active_discharging:
                    activity = "charging" if is_active_charging else "discharging"
                    power_val = abs(battery_dc_power or actual_power)
                    result['conflicts'].append(
                        f"INFO: Modbus control active ({activity} {power_val:.0f}W, "
                        f"SoC {result['soc']:.1f}%) - New command will override"
                    )
            elif is_active_charging or is_active_discharging:
                # WSetEna=0 but battery is active — Cloud API or native mode is controlling
                if native_mode == 'Self-Consumption':
                    if is_active_charging:
                        # Charging: Check if importing from grid (conflict) or excess solar (natural)
                        is_importing = grid_power > 500
                        is_night = solar_power < 100
                        
                        if is_importing and is_night:
                            # DEFINITE CONFLICT: Importing grid power at night to charge
                            result['conflicts'].append(
                                f"aGate importing {grid_power:.0f}W from grid to charge battery at night "
                                f"({abs(battery_dc_power or actual_power):.0f}W charge, SoC {result['soc']:.1f}%)"
                            )
                        elif is_importing:
                            # CONFLICT: Importing from grid when we might want to discharge
                            result['conflicts'].append(
                                f"aGate importing {grid_power:.0f}W to charge battery "
                                f"({abs(battery_dc_power or actual_power):.0f}W charge, solar {solar_power}W, load {home_load}W)"
                            )
                        else:
                            # Natural: Charging from excess solar - still report as info
                            result['conflicts'].append(
                                f"INFO: aGate charging {abs(battery_dc_power or actual_power):.0f}W from excess solar "
                                f"(solar {solar_power}W > load {home_load}W) - This is NORMAL Self-Consumption behavior"
                            )
                            
                    elif is_active_discharging:
                        # Discharging: Check if serving load (natural) or wasting energy (conflict)
                        if solar_power > home_load + 500:
                            # CONFLICT: Discharging despite excess solar (should be charging)
                            result['conflicts'].append(
                                f"aGate discharging {battery_dc_power or actual_power:.0f}W despite excess solar "
                                f"(solar {solar_power}W > load {home_load}W)"
                            )
                        elif home_load > solar_power + 500:
                            # Natural: Serving excess load - report as info, not conflict
                            result['conflicts'].append(
                                f"INFO: aGate discharging {battery_dc_power or actual_power:.0f}W to serve home load "
                                f"(load {home_load}W > solar {solar_power}W) - This is NORMAL Self-Consumption behavior"
                            )
                        else:
                            # Ambiguous: Balanced conditions - mild warning
                            result['conflicts'].append(
                                f"aGate Self-Consumption discharging {battery_dc_power or actual_power:.0f}W "
                                f"(solar {solar_power}W, load {home_load}W)"
                            )
                            
                elif native_mode == 'Emergency Backup' and is_active_charging:
                    result['conflicts'].append(
                        f"aGate Emergency Backup actively charging at {abs(battery_dc_power or actual_power):.0f}W"
                    )
                elif native_mode == 'Time of Use' and (is_active_charging or is_active_discharging):
                    result['conflicts'].append(
                        f"aGate TOU mode active and battery is moving ({battery_dc_power or actual_power:.0f}W)"
                    )
            
        except Exception as e:
            result['conflicts'].append(f"Could not read state: {e}")
        
        return result
    
    def healthcheck(self) -> HealthStatus:
        """Comprehensive system health check."""
        checks = {}
        recommendations = []
        
        # 1. Connection
        checks['connection'] = self.dev is not None
        if not checks['connection']:
            return HealthStatus(
                healthy=False,
                message="CONNECTION FAILED",
                details=checks,
                recommendations=["Check IP address and network connectivity"]
            )
        
        # 2. Critical models
        checks['model_704'] = 704 in self.models
        checks['model_713'] = 713 in self.models
        checks['model_701'] = 701 in self.models
        
        if not checks['model_704']:
            return HealthStatus(
                healthy=False,
                message="CRITICAL: Model 704 (Control) not available",
                details=checks,
                recommendations=["Verify aGate firmware supports SunSpec Model 704"]
            )
        
        # 3. Control state
        m704 = self.get_model(704)
        m704.read()
        
        checks['wset_ena'] = m704.WSetEna.value
        checks['wset_mode'] = m704.WSetMod.value
        checks['wset'] = m704.WSet.value
        
        # Zombie state: enabled but timer expired
        checks['zombie_state'] = (
            m704.WSetEna.value == 1 and
            m704.WSetRvrtRem.value == 0 and
            m704.WSetRvrtTms.value > 0
        )
        
        if checks['zombie_state']:
            recommendations.append(
                "ZOMBIE STATE DETECTED: Use --reset-on-start to clear"
            )
        
        # 4. Battery safety
        bat = self.read_battery_status()
        checks['soc'] = bat.get('soc', 0)
        checks['soc_safe'] = 5 < checks['soc'] < 99
        
        if not checks['soc_safe']:
            recommendations.append(
                f"WARNING: SoC {checks['soc']}% outside safe range (5-99%)"
            )
        
        # 5. Grid safety and AC info
        grid = self.read_grid_status()
        checks['grid_voltage'] = grid.get('voltage_v', 0)
        checks['grid_frequency'] = grid.get('frequency_hz', 0)
        checks['ac_type'] = grid.get('ac_type', 'Unknown')
        checks['grid_connection'] = grid.get('connection_state', 'Unknown')
        checks['grid_mode'] = grid.get('grid_mode', 'Unknown')
        checks['inverter_state'] = grid.get('inverter_state', 'Unknown')
        
        # 6. Native mode and reserve levels
        native = self.read_native_mode()
        if native:
            checks['ongrid_mode'] = native.get('mode_raw', -1)
            checks['ongrid_mode_name'] = native.get('mode_name', 'Unknown')
            checks['self_reserve_pct'] = native.get('self_reserve_pct', 20)
            checks['tou_reserve_pct'] = native.get('tou_reserve_pct', 20)
            
            # Add effective reserve with safety margin info
            reserve, source = self.get_effective_reserve_level()
            if reserve is not None:
                checks['effective_reserve'] = reserve
                checks['reserve_source'] = source
                checks['min_operational_soc'] = reserve + self.SAFETY_MARGIN_PCT
                
                # Warn if current SoC is close to reserve
                soc = checks.get('soc', 0)
                reserve_distance = soc - reserve
                if reserve_distance <= self.SAFETY_MARGIN_PCT:
                    recommendations.append(
                        f"⚠️  RESERVE WARNING: Current SoC {soc}% is only {reserve_distance:.1f}% "
                        f"above {source} reserve ({reserve}%). Discharge operations limited."
                    )
        
        # 7. Nameplate info (Model 1)
        nameplate = self.read_nameplate()
        if nameplate:
            checks['nameplate'] = nameplate
        
        # 8. Alarms: reported, not judged (the caller decides what they mean)
        checks['alarms'] = self.active_alarms()
        if checks['alarms']:
            recommendations.append(f"Active alarms: {', '.join(checks['alarms'])}")
        
        # 9. Control conflict check
        if checks['wset_ena'] == 1:
            ongrid_mode = checks.get('ongrid_mode_name', 'Unknown')
            wset_val = checks.get('wset', 0)
            
            if ongrid_mode == 'Self-Consumption' and wset_val < -100:
                recommendations.append(
                    f"⚠️  CONFLICT: aGate Self-Consumption charging at {abs(wset_val)}W. "
                    f"Use --reset-on-start or set reserve lower than current SoC."
                )
            elif ongrid_mode == 'Emergency Backup' and wset_val < -100:
                recommendations.append(
                    f"⚠️  CONFLICT: aGate Emergency Backup charging at {abs(wset_val)}W. "
                    f"Use --reset-on-start or switch mode."
                )
            elif ongrid_mode == 'Time of Use':
                recommendations.append(
                    f"⚠️  CONFLICT: aGate TOU mode active. "
                    f"Use --reset-on-start to take control."
                )
        
        # 10. Extension register write test results
        ext_write = self._extension_write_results
        checks['extension_write_test'] = ext_write.get('tested', False)
        
        if ext_write.get('tested'):
            writable_regs = []
            read_only_regs = []
            
            for reg_name in ['ongrid_mode', 'self_reserve', 'tou_reserve']:
                reg_result = ext_write.get(reg_name, {})
                if reg_result.get('writable'):
                    writable_regs.append(reg_name.replace('_', ' ').title())
                else:
                    read_only_regs.append(reg_name.replace('_', ' ').title())
            
            checks['extension_writable'] = writable_regs
            checks['extension_readonly'] = read_only_regs
            
            if writable_regs:
                writable_str = ', '.join(writable_regs)
                recommendations.append(f"✓ Extension registers writable: {writable_str}")
            if read_only_regs:
                readonly_str = ', '.join(read_only_regs)
                recommendations.append(f"ℹ Extension registers read-only: {readonly_str} (writes accepted but not applied)")
        
        # Determine overall health
        if any([not checks['connection'], not checks['model_704'], not checks['soc_safe']]):
            healthy = False
            message = "CRITICAL ISSUES DETECTED"
        elif checks.get('zombie_state', False):
            healthy = False
            message = "DEGRADED (zombie state)"
        else:
            healthy = True
            message = "HEALTHY"
        
        return HealthStatus(
            healthy=healthy,
            message=message,
            details=checks,
            recommendations=recommendations if recommendations else ["No action required"]
        )
