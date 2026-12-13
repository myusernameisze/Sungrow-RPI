"""Zero-dependency read-only Sungrow SH Modbus TCP client."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import socket
import ssl
import struct
import time
from typing import Sequence
from zoneinfo import ZoneInfo

_WS_TIMEOUT = 1.5
_PROBE_TIMEOUT = 0.35
_MODBUS_TIMEOUT = 2.0
_CANDIDATE_UNITS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 247)
_SBS_CANDIDATE_UNITS = (5, 6, 7, 8)
_SBS_SENTINELS = (65535, 32767, -32768)
_FC_INPUT_REGISTERS = 4
_TX_GAP_SECONDS = 0.012

logger = logging.getLogger(__name__)


class ModbusError(Exception):
    """Raised when a Modbus response is malformed or returns an exception code."""


@dataclass(frozen=True)
class BatteryPackMetrics:
    """Telemetry snapshot for an individual SBS050 battery module."""

    unit_id: int
    soc: float | None
    voltage: float | None
    current: float | None
    power_w: int | None
    temperature: float | None = None
    soh: int | None = None


@dataclass(frozen=True)
class SolarMetrics:
    """Normalized solar telemetry snapshot for the 8-tile dashboard and optional telemetry."""

    timestamp: float
    home_power: int | None
    solar_power: int | None
    battery_charging_power: int | None
    battery_discharging_power: int | None
    battery_soc: float | None
    home_energy_today: float | None
    solar_energy_today: float | None
    grid_import_today: float | None
    grid_export_today: float | None
    grid_export_power: int | None = None
    mppt1_voltage: float | None = None
    mppt1_current: float | None = None
    mppt2_voltage: float | None = None
    mppt2_current: float | None = None
    grid_voltage: float | None = None
    grid_frequency: float | None = None
    inverter_temp: float | None = None
    battery_voltage: float | None = None
    battery_current: float | None = None
    battery_soh: float | None = None
    battery_temp: float | None = None
    battery_charge_today: float | None = None
    battery_discharge_today: float | None = None
    total_pv_energy: float | None = None
    power_factor: float | None = None
    battery_packs: tuple[BatteryPackMetrics, ...] = ()


def _recv_exact(sock: socket.socket, n: int, buf: bytearray) -> bytes | None:
    while len(buf) < n:
        chunk = sock.recv(max(4096, n - len(buf)))
        if not chunk:
            return None
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    length = len(payload)
    mask = os.urandom(4)
    first = 0x80 | (opcode & 0x0F)
    if length < 126:
        header = struct.pack(">BB", first, 0x80 | length)
    elif length <= 65535:
        header = struct.pack(">BBH", first, 0x80 | 126, length)
    else:
        header = struct.pack(">BBQ", first, 0x80 | 127, length)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(header + mask + masked)


def _ws_recv_text(sock: socket.socket, buf: bytearray) -> str | None:
    chunks: list[bytes] = []
    while True:
        hdr = _recv_exact(sock, 2, buf)
        if hdr is None:
            return None
        b0, b1 = hdr[0], hdr[1]
        fin = (b0 & 0x80) != 0
        opcode = b0 & 0x0F
        masked = (b1 & 0x80) != 0
        length = b1 & 0x7F
        if length == 126:
            ext = _recv_exact(sock, 2, buf)
            if ext is None:
                return None
            length = struct.unpack(">H", ext)[0]
        elif length == 127:
            ext = _recv_exact(sock, 8, buf)
            if ext is None:
                return None
            length = struct.unpack(">Q", ext)[0]
        mask_key = _recv_exact(sock, 4, buf) if masked else None
        if masked and mask_key is None:
            return None
        data = _recv_exact(sock, length, buf)
        if data is None:
            return None
        if mask_key is not None:
            data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
        if opcode == 0x8:
            return None
        if opcode == 0x9:
            _ws_send_frame(sock, 0xA, data)
            continue
        if opcode == 0xA:
            continue
        if opcode in (0x0, 0x1, 0x2):
            chunks.append(data)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")


def _parse_addr(raw: object) -> int | None:
    try:
        addr = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return addr if 1 <= addr <= 247 else None


def _parse_dev_type(raw: object) -> int | None:
    try:
        return int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _discover_winet_ws_devices(host: str) -> tuple[int | None, tuple[int, ...]]:
    ctx = ssl._create_unverified_context()
    raw_sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    try:
        raw_sock = socket.create_connection((host, 443), timeout=_WS_TIMEOUT)
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        tls_sock.settimeout(_WS_TIMEOUT)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /ws/home/overview HTTP/1.1\r\n"
            f"Host: {host}:443\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        ).encode("ascii")
        tls_sock.sendall(req)

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = tls_sock.recv(4096)
            if not chunk:
                return None, ()
            buf.extend(chunk)
            if len(buf) > 16384:
                return None, ()
        hdr_end = buf.index(b"\r\n\r\n") + 4
        http_hdr = bytes(buf[:hdr_end]).decode("latin-1")
        del buf[:hdr_end]
        status_line = http_hdr.split("\r\n", 1)[0]
        if "101" not in status_line:
            return None, ()

        _ws_send_frame(
            tls_sock,
            0x1,
            json.dumps({"lang": "en_us", "token": "", "service": "connect"}).encode("utf-8"),
        )
        conn_raw = _ws_recv_text(tls_sock, buf)
        if not conn_raw:
            return None, ()
        conn_msg = json.loads(conn_raw)
        tok = (conn_msg.get("result_data") or {}).get("token")
        if not isinstance(tok, str) or not tok:
            return None, ()

        _ws_send_frame(
            tls_sock,
            0x1,
            json.dumps(
                {
                    "lang": "en_us",
                    "token": tok,
                    "service": "devicelist",
                    "type": "0",
                    "is_check_token": "0",
                }
            ).encode("utf-8"),
        )
        list_raw = _ws_recv_text(tls_sock, buf)
        if not list_raw:
            return None, ()
        list_msg = json.loads(list_raw)
        result_data = list_msg.get("result_data")
        if not isinstance(result_data, dict):
            return None, ()
        dev_list = result_data.get("list")
        if not isinstance(dev_list, list):
            return None, ()

        inv_unit: int | None = None
        fallback_inv: int | None = None
        sbs_units: list[int] = []
        for item in dev_list:
            if not isinstance(item, dict):
                continue
            addr = _parse_addr(item.get("logc_addr"))
            if addr is None:
                continue
            dev_type = _parse_dev_type(item.get("dev_type"))
            model = str(item.get("dev_model") or "").upper()
            if dev_type == 44 or "SBS" in model:
                if addr not in sbs_units:
                    sbs_units.append(addr)
                continue
            if dev_type == 35 or "SH" in model or "SG" in model:
                if inv_unit is None:
                    inv_unit = addr
            elif fallback_inv is None:
                fallback_inv = addr

        return (inv_unit if inv_unit is not None else fallback_inv), tuple(sbs_units)
    except (OSError, ValueError, KeyError, TypeError, ssl.SSLError):
        return None, ()
    finally:
        for sock in (tls_sock, raw_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def _discover_winet_ws(host: str) -> int | None:
    return _discover_winet_ws_devices(host)[0]


def _probe_modbus_unit(host: str, port: int) -> int | None:
    sock: socket.socket | None = None
    buf = bytearray()
    tx = 0
    try:
        for uid in _CANDIDATE_UNITS:
            if sock is None:
                try:
                    sock = socket.create_connection((host, port), timeout=_PROBE_TIMEOUT)
                    sock.settimeout(_PROBE_TIMEOUT)
                    buf.clear()
                except OSError:
                    return None
            tx = tx % 65535 + 1
            req = struct.pack(">HHHBBHH", tx, 0, 6, uid, _FC_INPUT_REGISTERS, 4999, 1)
            try:
                sock.sendall(req)
                hdr = _recv_exact(sock, 7, buf)
                if hdr is None:
                    sock.close()
                    sock = None
                    continue
                t, p, n, v = struct.unpack(">HHHB", hdr)
                if n < 2 or n > 260:
                    sock.close()
                    sock = None
                    continue
                rest = _recv_exact(sock, n - 1, buf)
                if rest is None:
                    sock.close()
                    sock = None
                    continue
                frame = hdr + rest
                if (
                    len(frame) == 11
                    and t == tx
                    and p == 0
                    and v == uid
                    and frame[7] == _FC_INPUT_REGISTERS
                    and frame[8] == 2
                ):
                    return uid
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
                sock = None
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def discover_devices(host: str, port: int = 502) -> tuple[int, tuple[int, ...]]:
    """Discover inverter Modbus Unit ID and SBS battery module unit IDs via WiNet-S WSS or probe."""
    if not host:
        return 1, ()
    ws_unit, ws_sbs = _discover_winet_ws_devices(host)
    if ws_unit is not None:
        return ws_unit, ws_sbs
    probed = _probe_modbus_unit(host, port)
    return (probed if probed is not None else 1), ws_sbs


def discover_unit_id(host: str, port: int = 502) -> int:
    """Discover the inverter Modbus Unit ID via WiNet-S WSS or FC04 probe, defaulting to 1."""
    return discover_devices(host, port)[0]


def parse_sbs_units(raw: Sequence[int] | str | None) -> tuple[int, ...] | None:
    """Parse SBS battery unit IDs; returns None for auto-discovery or () for 'none'."""
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or text.lower() == "auto":
            return None
        if text.lower() == "none":
            return ()
        items = [tok.strip() for tok in text.split(",") if tok.strip()]
        if not items:
            return None
        parsed: list[int] = []
        for item in items:
            uid = int(item)
            if not 1 <= uid <= 247:
                raise ValueError(f"SUNGROW_SBS_UNITS unit ID out of range 1..247: {uid}")
            if uid not in parsed:
                parsed.append(uid)
        return tuple(parsed)

    parsed_seq: list[int] = []
    for raw_uid in raw:
        uid = int(raw_uid)
        if not 1 <= uid <= 247:
            raise ValueError(f"SBS unit ID out of range 1..247: {uid}")
        if uid not in parsed_seq:
            parsed_seq.append(uid)
    return tuple(parsed_seq)


def decode_battery_pack(unit_id: int, raw: bytes) -> BatteryPackMetrics:
    """Decode SBS050 FC04 (10740, 5) 10-byte payload into BatteryPackMetrics."""
    if len(raw) != 10:
        raise ValueError(f"Expected 10 bytes for SBS050 FC04 (10740, 5), got {len(raw)}")
    v_raw, i_raw, t_raw, soc_raw, soh_raw = struct.unpack(">HhhHH", raw)
    voltage = None if v_raw in _SBS_SENTINELS else round(v_raw / 10.0, 1)
    current = None if i_raw in _SBS_SENTINELS else round(i_raw / 10.0, 1)
    temperature = None if t_raw in _SBS_SENTINELS else round(t_raw / 10.0, 1)
    soc = None if (soc_raw in _SBS_SENTINELS or soc_raw > 1000) else round(soc_raw / 10.0, 1)
    soh = None if (soh_raw in _SBS_SENTINELS or soh_raw > 100) else int(soh_raw)
    power_w = int(round(voltage * current)) if (voltage is not None and current is not None) else None
    return BatteryPackMetrics(
        unit_id=unit_id,
        soc=soc,
        voltage=voltage,
        current=current,
        power_w=power_w,
        temperature=temperature,
        soh=soh,
    )


def resolve_unit_id(host: str, port: int = 502, configured_unit_id: str | int | None = None) -> int:
    """Return configured Unit ID or auto-discover when unset/empty/'auto'."""
    if configured_unit_id is not None:
        text = str(configured_unit_id).strip()
        if text and text.lower() != "auto":
            uid = int(text)
            if not 1 <= uid <= 247:
                raise ValueError(f"SUNGROW_UNIT_ID out of range 1..247: {uid}")
            return uid
    return discover_unit_id(host, port)


def decode_register(
    raw_bytes: bytes,
    reg_type: str,
    scale: float = 1.0,
    swap: bool = False,
) -> float | int | None:
    """Decode big-endian Sungrow register bytes with word-swap and unavailable sentinel checks."""
    if reg_type not in ("uint16", "int16", "uint32", "int32"):
        raise ValueError(f"Unsupported register type: {reg_type}")
    expected_len = 2 if reg_type.endswith("16") else 4
    if len(raw_bytes) != expected_len:
        raise ValueError(f"Expected {expected_len} bytes for {reg_type}, got {len(raw_bytes)}")

    data = raw_bytes[2:] + raw_bytes[:2] if (swap and expected_len == 4) else raw_bytes
    signed = reg_type.startswith("int")
    bits = expected_len * 8
    unsigned = int.from_bytes(data, "big", signed=False)
    sentinel = (1 << (bits - int(signed))) - 1
    if unsigned == sentinel:
        return None

    raw = int.from_bytes(data, "big", signed=signed)
    if scale == 1.0:
        return int(raw)
    return round(raw * scale, 6)


def read_input_registers(
    sock: socket.socket,
    buf: bytearray,
    unit_id: int,
    address: int,
    count: int,
    tx_id: int,
) -> bytes:
    """Execute a strictly read-only Modbus TCP FC04 (Read Input Registers) request."""
    if not 1 <= unit_id <= 247:
        raise ValueError(f"Invalid Modbus unit_id: {unit_id}")
    if not 1 <= count <= 125:
        raise ValueError(f"Read-only FC04 count out of bounds 1..125: {count}")
    if not 0 <= address <= 65535:
        raise ValueError(f"Invalid Modbus register address: {address}")

    frame = struct.pack(
        ">HHHBBHH",
        tx_id & 0xFFFF,
        0,
        6,
        unit_id,
        _FC_INPUT_REGISTERS,
        address,
        count,
    )
    sock.sendall(frame)

    hdr = _recv_exact(sock, 7, buf)
    if hdr is None:
        raise ConnectionError("Connection closed while reading Modbus MBAP header")
    rx_tx, rx_proto, rx_len, rx_unit = struct.unpack(">HHHB", hdr)
    if (rx_tx, rx_proto, rx_unit) != (tx_id & 0xFFFF, 0, unit_id):
        raise ConnectionError(
            f"Unexpected Modbus MBAP header tx={rx_tx} proto={rx_proto} unit={rx_unit}"
        )
    if rx_len not in (3, 3 + 2 * count):
        raise ConnectionError(f"Unexpected Modbus MBAP length: {rx_len}")

    pdu = _recv_exact(sock, rx_len - 1, buf)
    if pdu is None:
        raise ConnectionError("Connection closed while reading Modbus PDU")
    if len(pdu) == 2 and pdu[0] == _FC_INPUT_REGISTERS + 0x80:
        raise ModbusError(f"Modbus exception code {pdu[1]} at addr {address}")
    if len(pdu) != 2 + 2 * count or pdu[0] != _FC_INPUT_REGISTERS or pdu[1] != 2 * count:
        raise ConnectionError("Malformed Modbus FC04 response payload")
    return pdu[2:]


class DailyEnergyBaseline:
    """Persist midnight baselines for cumulative grid import/export registers."""

    def __init__(self, state_path: str | Path = ".state/daily_energy.json", timezone: str = "Europe/Rome") -> None:
        self.path = Path(state_path)
        self.tz = ZoneInfo(timezone)
        self._state: dict[str, object] | None = None

    def _today_str(self, now: datetime | None = None) -> str:
        dt = now.astimezone(self.tz) if now is not None else datetime.now(self.tz)
        return dt.strftime("%Y-%m-%d")

    def _load(self) -> dict[str, object]:
        if self._state is not None:
            return self._state
        try:
            raw = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                self._state = parsed
                return self._state
        except (OSError, ValueError):
            pass
        self._state = {}
        return self._state

    def _save(self, state: dict[str, object]) -> None:
        self._state = state
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, self.path)

    def compute_daily(
        self,
        daily_imported: float | None,
        total_imported: float | None,
        daily_exported: float | None,
        total_exported: float | None,
        now: datetime | None = None,
    ) -> tuple[float | None, float | None]:
        """Compute today's grid import & export kWh using register + persistent baseline."""
        today = self._today_str(now)
        state = dict(self._load())
        changed = state.get("date") != today
        if changed:
            state = {
                "date": today,
                "import_base": total_imported,
                "export_base": total_exported,
            }

        import_base = state.get("import_base")
        if total_imported is not None:
            if not isinstance(import_base, (int, float)) or total_imported < float(import_base):
                import_base = float(total_imported)
                state["import_base"] = import_base
                changed = True

        export_base = state.get("export_base")
        if total_exported is not None:
            if not isinstance(export_base, (int, float)) or total_exported < float(export_base):
                export_base = float(total_exported)
                state["export_base"] = export_base
                changed = True

        if changed:
            self._save(state)

        grid_import: float | None
        if daily_imported is None and total_imported is None:
            grid_import = None
        else:
            delta_imp = (
                max(0.0, round(float(total_imported) - float(import_base), 2))
                if (total_imported is not None and isinstance(import_base, (int, float)))
                else 0.0
            )
            grid_import = max(float(daily_imported or 0.0), delta_imp)

        grid_export: float | None
        if daily_exported is None and total_exported is None:
            grid_export = None
        else:
            delta_exp = (
                max(0.0, round(float(total_exported) - float(export_base), 2))
                if (total_exported is not None and isinstance(export_base, (int, float)))
                else 0.0
            )
            grid_export = max(float(daily_exported or 0.0), delta_exp)

        return grid_import, grid_export


class SungrowPoller:
    """Persistent-socket read-only Modbus TCP poller with dual-cadence register scheduling."""

    def __init__(
        self,
        host: str,
        port: int = 502,
        unit_id: int | str | None = None,
        timezone: str = "Europe/Rome",
        energy_interval: float = 10.0,
        state_path: str | Path = ".state/daily_energy.json",
        timeout: float = _MODBUS_TIMEOUT,
        sbs_units: Sequence[int] | str | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.configured_unit_id = unit_id
        self.unit_id: int | None = None
        self.energy_interval = float(energy_interval)
        self.timeout = float(timeout)
        self.baseline = DailyEnergyBaseline(state_path=state_path, timezone=timezone)

        self._configured_sbs_units = parse_sbs_units(sbs_units)
        self._sbs_units: tuple[int, ...] = self._configured_sbs_units or ()
        self._sbs_resolved: bool = self._configured_sbs_units is not None
        self._discovered_sbs_units: tuple[int, ...] = ()
        self._sbs_initialized = False
        self._sbs_cache: dict[int, BatteryPackMetrics] = {}
        self._sbs_rr_idx = 0

        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._tx_id = 0
        self._last_tx_monotonic = 0.0
        self._last_energy_poll: float | None = None
        self._energy_cache: dict[str, float | None] = {
            "daily_pv_generation": None,
            "daily_battery_discharge": None,
            "daily_imported_energy": None,
            "total_imported_energy": None,
            "daily_battery_charge": None,
            "daily_exported_energy": None,
            "total_exported_energy": None,
            "inverter_temp": None,
            "grid_voltage": None,
            "grid_frequency": None,
            "power_factor": None,
            "total_pv_energy": None,
            "battery_voltage": None,
            "battery_current": None,
            "battery_soh": None,
            "battery_temp": None,
        }

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            self._buf.clear()

    def _ensure_unit_id(self) -> int:
        if self.unit_id is None:
            if self.configured_unit_id is None or str(self.configured_unit_id).strip().lower() in (
                "",
                "auto",
            ):
                inv_uid, sbs_units = discover_devices(self.host, self.port)
                self.unit_id = inv_uid
                self._discovered_sbs_units = sbs_units
            else:
                self.unit_id = resolve_unit_id(self.host, self.port, self.configured_unit_id)
        return self.unit_id

    def _ensure_sbs_units(self) -> tuple[int, ...]:
        if self._sbs_resolved:
            return self._sbs_units
        if self.unit_id is None:
            self._sbs_units = ()
            self._sbs_resolved = True
            return self._sbs_units
        if self._discovered_sbs_units:
            self._sbs_units = self._discovered_sbs_units
            self._sbs_resolved = True
            return self._sbs_units
        if self.configured_unit_id is not None and str(self.configured_unit_id).strip().lower() not in (
            "",
            "auto",
        ):
            _, ws_sbs = _discover_winet_ws_devices(self.host)
            if ws_sbs:
                self._sbs_units = ws_sbs
                self._sbs_resolved = True
                return self._sbs_units

        found: list[int] = []
        for cand in _SBS_CANDIDATE_UNITS:
            try:
                raw = self._read_raw_block(cand, 10740, 5)
                self._sbs_cache[cand] = decode_battery_pack(cand, raw)
                found.append(cand)
            except (ModbusError, ValueError, OSError, ConnectionError):
                pass
        self._sbs_units = tuple(found)
        self._sbs_resolved = True
        if found:
            self._sbs_initialized = True
        return self._sbs_units

    def _ensure_socket(self) -> socket.socket:
        if self._sock is None:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            self._sock = sock
            self._buf.clear()
        return self._sock

    def _read_raw_block(self, unit_id: int, address: int, count: int) -> bytes:
        now = time.monotonic()
        elapsed = now - self._last_tx_monotonic
        if self._last_tx_monotonic > 0.0 and elapsed < _TX_GAP_SECONDS:
            time.sleep(_TX_GAP_SECONDS - elapsed)

        sock = self._ensure_socket()
        self._tx_id = self._tx_id % 65535 + 1
        try:
            data = read_input_registers(sock, self._buf, unit_id, address, count, self._tx_id)
        except (OSError, ConnectionError):
            self.close()
            raise
        finally:
            self._last_tx_monotonic = time.monotonic()
        return data

    def _read_block(self, address: int, count: int) -> bytes:
        uid = self._ensure_unit_id()
        return self._read_raw_block(uid, address, count)

    def _try_read_block(self, address: int, count: int) -> bytes | None:
        try:
            return self._read_block(address, count)
        except ModbusError:
            return None

    def _poll_grid_detail(self) -> None:
        b_grid_v = self._try_read_block(5018, 1)
        b_pf_f = self._try_read_block(5034, 2)
        if b_pf_f is not None:
            pf = decode_register(b_pf_f[0:2], "int16", 0.001)
            freq_fb = decode_register(b_pf_f[2:4], "uint16", 0.1)
        else:
            b_pf = self._try_read_block(5034, 1)
            b_f_fb = self._try_read_block(5035, 1)
            pf = decode_register(b_pf, "int16", 0.001) if b_pf else None
            freq_fb = decode_register(b_f_fb, "uint16", 0.1) if b_f_fb else None
        b_freq_hi = self._try_read_block(5241, 1)
        freq_hi = decode_register(b_freq_hi, "uint16", 0.01) if b_freq_hi else None

        self._energy_cache["grid_voltage"] = (
            decode_register(b_grid_v, "uint16", 0.1) if b_grid_v else None
        )
        self._energy_cache["power_factor"] = pf
        self._energy_cache["grid_frequency"] = freq_hi if freq_hi is not None else freq_fb

    def _poll_sbs_unit(self, uid: int) -> None:
        try:
            raw = self._read_raw_block(uid, 10740, 5)
            self._sbs_cache[uid] = decode_battery_pack(uid, raw)
        except (ModbusError, ValueError, OSError, ConnectionError) as exc:
            logger.debug("SBS unit %d FC04 (10740,5) poll failed: %s", uid, exc)

    def poll(self, now_monotonic: float | None = None, *, active_page: int = 1) -> SolarMetrics:
        """Read fast registers (and energy / page-specific registers on dual cadence)."""
        mono = time.monotonic() if now_monotonic is None else now_monotonic

        b_mppt = self._try_read_block(5010, 4)
        b_dc = self._try_read_block(5016, 2)
        b_batt_p = self._try_read_block(5213, 2)
        b_load_ext = self._try_read_block(13007, 4)
        if b_load_ext is not None:
            b_load: bytes | None = b_load_ext[0:4]
            b_grid_p: bytes | None = b_load_ext[4:8]
        else:
            b_load = self._try_read_block(13007, 2)
            b_grid_p = None
        b_soc = self._try_read_block(13022, 1)
        if all(b is None for b in (b_mppt, b_dc, b_batt_p, b_load, b_soc)):
            self.unit_id = None
            if self._configured_sbs_units is None:
                self._sbs_resolved = False
            self.close()
            raise ConnectionError("All Modbus FC04 fast blocks failed")

        mppt1_v = decode_register(b_mppt[0:2], "uint16", 0.1) if b_mppt else None
        mppt1_i = decode_register(b_mppt[2:4], "uint16", 0.1) if b_mppt else None
        mppt2_v = decode_register(b_mppt[4:6], "uint16", 0.1) if b_mppt else None
        mppt2_i = decode_register(b_mppt[6:8], "uint16", 0.1) if b_mppt else None
        total_dc_power = decode_register(b_dc, "uint32", 1.0, swap=True) if b_dc else None
        battery_power = decode_register(b_batt_p, "int32", 1.0, swap=True) if b_batt_p else None
        load_power = decode_register(b_load, "int32", 1.0, swap=True) if b_load else None
        grid_export_power_raw = (
            decode_register(b_grid_p, "int32", 1.0, swap=True) if b_grid_p else None
        )
        battery_soc = decode_register(b_soc, "uint16", 0.1) if b_soc else None

        is_energy_due = (
            self._last_energy_poll is None
            or (mono - self._last_energy_poll) >= self.energy_interval
        )

        if active_page == 4 or is_energy_due:
            self._poll_grid_detail()

        if is_energy_due:
            b_pv = self._try_read_block(13001, 1)
            b_dis = self._try_read_block(13025, 1)
            b_imp = self._try_read_block(13035, 3)
            b_chg = self._try_read_block(13039, 1)
            b_exp = self._try_read_block(13044, 3)
            b_inv_t = self._try_read_block(5007, 1)
            b_tot_pv = self._try_read_block(13002, 2)
            b_batt_vi = self._try_read_block(13019, 2)
            b_batt_st = self._try_read_block(13023, 2)

            self._energy_cache["daily_pv_generation"] = (
                decode_register(b_pv, "uint16", 0.1) if b_pv else None
            )
            self._energy_cache["daily_battery_discharge"] = (
                decode_register(b_dis, "uint16", 0.1) if b_dis else None
            )
            self._energy_cache["daily_imported_energy"] = (
                decode_register(b_imp[0:2], "uint16", 0.1) if b_imp else None
            )
            self._energy_cache["total_imported_energy"] = (
                decode_register(b_imp[2:6], "uint32", 0.1, swap=True) if b_imp else None
            )
            self._energy_cache["daily_battery_charge"] = (
                decode_register(b_chg, "uint16", 0.1) if b_chg else None
            )
            self._energy_cache["daily_exported_energy"] = (
                decode_register(b_exp[0:2], "uint16", 0.1) if b_exp else None
            )
            self._energy_cache["total_exported_energy"] = (
                decode_register(b_exp[2:6], "uint32", 0.1, swap=True) if b_exp else None
            )
            self._energy_cache["inverter_temp"] = (
                decode_register(b_inv_t, "int16", 0.1) if b_inv_t else None
            )
            self._energy_cache["total_pv_energy"] = (
                decode_register(b_tot_pv, "uint32", 0.1, swap=True) if b_tot_pv else None
            )
            self._energy_cache["battery_voltage"] = (
                decode_register(b_batt_vi[0:2], "uint16", 0.1) if b_batt_vi else None
            )
            self._energy_cache["battery_current"] = (
                decode_register(b_batt_vi[2:4], "uint16", 0.1) if b_batt_vi else None
            )
            self._energy_cache["battery_soh"] = (
                decode_register(b_batt_st[0:2], "uint16", 0.1) if b_batt_st else None
            )
            self._energy_cache["battery_temp"] = (
                decode_register(b_batt_st[2:4], "int16", 0.1) if b_batt_st else None
            )
            self._last_energy_poll = mono

        if active_page == 3:
            sbs_units = self._ensure_sbs_units()
            for uid in sbs_units:
                self._poll_sbs_unit(uid)
            self._sbs_initialized = True
        elif is_energy_due:
            sbs_units = self._ensure_sbs_units()
            if sbs_units:
                if not self._sbs_initialized:
                    for uid in sbs_units:
                        self._poll_sbs_unit(uid)
                    self._sbs_initialized = True
                else:
                    uid = sbs_units[self._sbs_rr_idx % len(sbs_units)]
                    self._sbs_rr_idx = (self._sbs_rr_idx + 1) % len(sbs_units)
                    self._poll_sbs_unit(uid)
            else:
                self._sbs_initialized = True

        if all(v is not None for v in (mppt1_v, mppt1_i, mppt2_v, mppt2_i)):
            solar_power: int | None = int(mppt1_v * mppt1_i) + int(mppt2_v * mppt2_i)  # type: ignore[operator]
        elif total_dc_power is not None:
            solar_power = int(round(total_dc_power))
        else:
            solar_power = None

        home_power = int(round(load_power)) if load_power is not None else None
        batt_chg_p = max(-int(battery_power), 0) if battery_power is not None else None
        batt_dis_p = max(int(battery_power), 0) if battery_power is not None else None

        pv_today = self._energy_cache["daily_pv_generation"]
        batt_dis_today = self._energy_cache["daily_battery_discharge"]
        batt_chg_today = self._energy_cache["daily_battery_charge"]
        grid_import_today, grid_export_today = self.baseline.compute_daily(
            daily_imported=self._energy_cache["daily_imported_energy"],
            total_imported=self._energy_cache["total_imported_energy"],
            daily_exported=self._energy_cache["daily_exported_energy"],
            total_exported=self._energy_cache["total_exported_energy"],
        )

        if all(
            v is not None
            for v in (pv_today, grid_export_today, grid_import_today, batt_chg_today, batt_dis_today)
        ):
            home_energy_today: float | None = max(
                0.0,
                round(
                    float(pv_today)  # type: ignore[arg-type]
                    - float(grid_export_today)  # type: ignore[arg-type]
                    + float(grid_import_today)  # type: ignore[arg-type]
                    - float(batt_chg_today)  # type: ignore[arg-type]
                    + float(batt_dis_today),  # type: ignore[arg-type]
                    2,
                ),
            )
        else:
            home_energy_today = None

        battery_packs = tuple(
            self._sbs_cache[uid] for uid in self._sbs_units if uid in self._sbs_cache
        )

        return SolarMetrics(
            timestamp=time.time(),
            home_power=home_power,
            solar_power=solar_power,
            battery_charging_power=batt_chg_p,
            battery_discharging_power=batt_dis_p,
            battery_soc=float(battery_soc) if battery_soc is not None else None,
            home_energy_today=home_energy_today,
            solar_energy_today=float(pv_today) if pv_today is not None else None,
            grid_import_today=grid_import_today,
            grid_export_today=grid_export_today,
            grid_export_power=(
                int(round(grid_export_power_raw))
                if grid_export_power_raw is not None
                else None
            ),
            mppt1_voltage=float(mppt1_v) if mppt1_v is not None else None,
            mppt1_current=float(mppt1_i) if mppt1_i is not None else None,
            mppt2_voltage=float(mppt2_v) if mppt2_v is not None else None,
            mppt2_current=float(mppt2_i) if mppt2_i is not None else None,
            grid_voltage=(
                float(self._energy_cache["grid_voltage"])
                if self._energy_cache["grid_voltage"] is not None
                else None
            ),
            grid_frequency=(
                float(self._energy_cache["grid_frequency"])
                if self._energy_cache["grid_frequency"] is not None
                else None
            ),
            inverter_temp=(
                float(self._energy_cache["inverter_temp"])
                if self._energy_cache["inverter_temp"] is not None
                else None
            ),
            battery_voltage=(
                float(self._energy_cache["battery_voltage"])
                if self._energy_cache["battery_voltage"] is not None
                else None
            ),
            battery_current=(
                float(self._energy_cache["battery_current"])
                if self._energy_cache["battery_current"] is not None
                else None
            ),
            battery_soh=(
                float(self._energy_cache["battery_soh"])
                if self._energy_cache["battery_soh"] is not None
                else None
            ),
            battery_temp=(
                float(self._energy_cache["battery_temp"])
                if self._energy_cache["battery_temp"] is not None
                else None
            ),
            battery_charge_today=float(batt_chg_today) if batt_chg_today is not None else None,
            battery_discharge_today=float(batt_dis_today) if batt_dis_today is not None else None,
            total_pv_energy=(
                float(self._energy_cache["total_pv_energy"])
                if self._energy_cache["total_pv_energy"] is not None
                else None
            ),
            power_factor=(
                float(self._energy_cache["power_factor"])
                if self._energy_cache["power_factor"] is not None
                else None
            ),
            battery_packs=battery_packs,
        )
