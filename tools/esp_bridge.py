"""PC-side USB Type-C serial bridge client and NodeTransport adapter for TrustLogic.

Single physical link: PC <-> ESP32-S3 (CH343 UART0). ESP32 routes frames to STM32-A/B
over UART1/UART2 and performs AN3155 ROM ISP flashing on command.
"""
from __future__ import annotations

import hashlib
import queue
import struct
import threading
import time
from pathlib import Path
from typing import Callable

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from compiler import constants as C  # noqa: E402
from wire.frame import encode_frame, FrameStreamParser, Frame  # noqa: E402


def _norm_node(node) -> tuple[int, int]:
    """Return (pkg_node_id, wire_addr) for node specified as 1/2, 'A'/'B', or wire addr."""
    if isinstance(node, str):
        u = node.strip().upper()
        if u in ("A", "1", "NODE_A"):
            return C.NODE_A_PKG, C.ADDR_STM32_A
        if u in ("B", "2", "NODE_B"):
            return C.NODE_B_PKG, C.ADDR_STM32_B
        if u.isdigit():
            node = int(u)
        else:
            raise ValueError(f"unknown node {node!r}")
    n = int(node)
    if n in (C.NODE_A_PKG, C.NODE_B_PKG):
        return n, (C.ADDR_STM32_A if n == C.NODE_A_PKG else C.ADDR_STM32_B)
    if n in (C.ADDR_STM32_A, C.ADDR_STM32_B):
        return (C.NODE_A_PKG if n == C.ADDR_STM32_A else C.NODE_B_PKG), n
    raise ValueError(f"node must be 1/A or 2/B, got {node!r}")


class BridgeError(RuntimeError):
    pass


class BridgeClient:
    """Thread-safe PC client for ESP32 bridge firmware.

    - Background reader thread parses COBS frames, updates telemetry cache and event log.
    - Synchronous request/response calls are serialized with a lock and matched by seq/src/type.
    """

    def __init__(self, port: str | None = None, baud: int = 921600,
                 auto_fast_baud: bool = False, fast_baud: int = 921600,
                 on_event: Callable[[dict], None] | None = None) -> None:
        import serial  # lazy import

        self._serial_mod = serial
        self.requested_port = port
        self.port = port
        self.baud = baud
        self.fast_baud = fast_baud
        self.auto_fast_baud = auto_fast_baud
        self.ser = None
        self.parser = FrameStreamParser()
        self.rx_queue: queue.Queue[Frame] = queue.Queue()
        self._write_lock = threading.Lock()
        self._req_lock = threading.RLock()
        self._seq_lock = threading.Lock()
        self._seq = 1
        self._stop = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self.telemetry_cache: dict[int, tuple[float, dict]] = {}
        # SLIR 2.0 custom user report (MSG_USER_REPORT, 0x28): node id -> latest
        # decoded {"value", "tick_ms", "active_seq", "ts", "src"}.
        self.user_reports: dict[int, dict] = {}
        self.fault_events: list[dict] = []
        self.on_event = on_event
        self._next_file_id = int(time.time()) & 0x3FFFFFFF

    # ------------------------------------------------------------------ serial
    def _open_serial(self, port: str, baud: int) -> None:
        # Configure DTR/RTS BEFORE open(): setting them after Serial(port=...) pulses
        # the CH343 auto-reset circuit and resets ESP32 (or straps into ROM download).
        ser = self._serial_mod.Serial()
        ser.port = port
        ser.baudrate = baud
        ser.bytesize = self._serial_mod.EIGHTBITS
        ser.parity = self._serial_mod.PARITY_NONE
        ser.stopbits = self._serial_mod.STOPBITS_ONE
        ser.timeout = 0.05
        ser.write_timeout = 2.0
        ser.dtr = False
        ser.rts = False
        ser.open()
        ser.dtr = False
        ser.rts = False
        self.ser = ser
        time.sleep(0.1)
        self.ser.reset_input_buffer()

    def _send_raw_locked(self, dst: int, msg_type: int, payload: bytes, seq: int, src: int = C.ADDR_HOST) -> int:
        data = encode_frame(src, dst, msg_type, seq, payload)
        with self._write_lock:
            if self.ser is None or not self.ser.is_open:
                raise BridgeError("serial port is closed")
            self.ser.write(data)
            self.ser.flush()
        return seq

    def _next_seq(self) -> int:
        with self._seq_lock:
            s = self._seq & 0xFFFF
            self._seq = (self._seq + 1) & 0xFFFF
            if self._seq == 0:
                self._seq = 1
            return s

    def _ping_once(self, timeout_s: float = 0.8) -> dict | None:
        seq = self._next_seq()
        self._send_raw_locked(C.ADDR_ESP32, C.BR_PING, b"", seq)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                f = self.ser.read(64)
            except Exception:
                return None
            # Poll raw read directly when reader thread not started yet
            raw = f
            if raw:
                for fr in self.parser.feed(raw):
                    if fr.msg_type == C.BR_PONG and len(fr.payload) >= 4:
                        bver, bcur = struct.unpack("<II", fr.payload[:8])
                        return {"bridge_ver": bver, "baud_current": bcur}
        return None

    def connect(self, timeout_s: float = 6.0) -> dict:
        candidates: list[str] = []
        if self.requested_port:
            candidates.append(self.requested_port)
        else:
            import serial.tools.list_ports as _list_ports
            ports = list(_list_ports.comports())
            def prio(p):
                desc = (p.description or "").upper()
                return 0 if ("CH343" in desc or "CH340" in desc or "USB-SERIAL" in desc or "USB SERIAL" in desc) else 1
            ports.sort(key=prio)
            candidates.extend(p.device for p in ports)

        if not candidates:
            raise BridgeError("No COM ports found. Is the ESP32 Type-C cable plugged into the COM port?")

        errors = []
        # Try configured baud first (921600 native bridge), fallback to 115200 (legacy/boot baud)
        baud_tries = [self.baud] + ([115200] if self.baud != 115200 else [])
        for cand in candidates:
            connected_here = False
            for try_baud in baud_tries:
                try:
                    self._open_serial(cand, try_baud)
                    self.parser = FrameStreamParser()
                    time.sleep(0.5)  # allow board settle on open
                    self.ser.reset_input_buffer()
                    pong = None
                    for _ in range(3):
                        pong = self._ping_once(timeout_s=1.0)
                        if pong:
                            break
                    if pong:
                        self.port = cand
                        self.baud = try_baud
                        connected_here = True
                        break
                    self.ser.close()
                    self.ser = None
                except Exception as exc:
                    errors.append(f"{cand}@{try_baud}: {exc}")
                self.ser = None
            if connected_here:
                break
        if self.ser is None:
            raise BridgeError(
                f"Could not find TrustLogic bridge firmware on ports {candidates}. "
                f"If ESP32 still runs old firmware, flash trustlogic/esp32/bridge_fw via idf.py first. Details: {errors[:3]}"
            )

        # Switch to fast baud if supported and desired
        if self.auto_fast_baud and self.fast_baud != self.baud:
            try:
                seq = self._next_seq()
                self._send_raw_locked(C.ADDR_ESP32, C.BR_SET_BAUD, struct.pack("<I", self.fast_baud), seq)
                # wait briefly for ACK on old baud
                t_end = time.time() + 1.0
                while time.time() < t_end:
                    raw = self.ser.read(128)
                    for fr in self.parser.feed(raw):
                        if fr.msg_type == C.MSG_ACK and fr.seq == seq and len(fr.payload) >= 4:
                            if fr.payload[3] == C.ST_OK:
                                t_end = 0
                                break
                    if t_end == 0:
                        break
                self.ser.close()
                time.sleep(0.35)
                self.baud = self.fast_baud
                self._open_serial(self.port, self.baud)
                self.parser = FrameStreamParser()
                time.sleep(0.4)
                self.ser.reset_input_buffer()
                pong = None
                for _try in range(3):
                    pong = self._ping_once(timeout_s=1.2)
                    if pong:
                        break
                if not pong:
                    raise BridgeError("fast baud handshake failed")
            except Exception:
                try:
                    if self.ser:
                        self.ser.close()
                except Exception:
                    pass
                self.baud = 115200
                self._open_serial(self.port, self.baud)
                self.parser = FrameStreamParser()
                time.sleep(0.4)
                self.ser.reset_input_buffer()
                for _try in range(3):
                    if self._ping_once(timeout_s=1.0):
                        break

        self.parser = FrameStreamParser()
        self._stop.clear()
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True, name="bridge-rx")
        self._reader_thread.start()
        return {"port": self.port, "baud": self.baud, "connected": True}

    def _reader_loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.ser is None:
                    break
                data = self.ser.read(1024)
            except Exception as exc:
                if not self._stop.is_set():
                    self._put_event({"kind": "serial_error", "message": str(exc)})
                time.sleep(0.1)
                continue
            if not data:
                continue
            frames = self.parser.feed(data)
            for fr in frames:
                if fr.msg_type == C.MSG_TELEMETRY and len(fr.payload) == C.TELEMETRY_STRUCT.size:
                    # Explicit field unpack from spec field list
                    from spec.abi_spec import TELEMETRY_FIELDS
                    d = {name: val for (name, _), val in zip(TELEMETRY_FIELDS, C.TELEMETRY_STRUCT.unpack(fr.payload))}
                    # Key strictly by wire source address (2=A, 3=B) to avoid
                    # collision with package node ids (1=A, 2=B).
                    self.telemetry_cache[fr.src] = (time.time(), d)
                    self._put_event({"kind": "telemetry", "src": fr.src, "data": d})
                    continue
                if fr.msg_type == C.MSG_FAULT_EVENT:
                    self.fault_events.append({"t": time.time(), "src": fr.src, "raw": fr.payload.hex()})
                    self._put_event({"kind": "fault_event", "src": fr.src, "payload_hex": fr.payload.hex()})
                    # Also deliver to rx_queue for tests listening on faults
                elif fr.msg_type == C.MSG_USER_REPORT:
                    # Cache only: the frame still reaches rx_queue below so it
                    # can never disturb PING/PONG or PACKAGE seq matching.
                    self._ingest_user_report(fr)
                self.rx_queue.put(fr)

    # ---------------------------------------------------- user reports (0x28)
    @staticmethod
    def _report_node(src: int) -> int | None:
        """Wire source address -> package node id (1 = A, 2 = B)."""
        if src == C.ADDR_STM32_A:
            return C.NODE_A_PKG
        if src == C.ADDR_STM32_B:
            return C.NODE_B_PKG
        return None

    def _ingest_user_report(self, fr: Frame) -> None:
        """Decode a 12-byte '<iII' MSG_USER_REPORT into ``self.user_reports``.

        Payload: int32 value, uint32 tick_ms (sender uptime), uint32 active_seq.
        Plain dict replacement is atomic under the GIL, exactly like the
        telemetry_cache update above, so no extra lock is needed on the hot
        receive path.
        """
        node = self._report_node(fr.src)
        if node is None or len(fr.payload) < 12:
            return
        value, tick_ms, active_seq = struct.unpack("<iII", fr.payload[:12])
        self.user_reports[node] = {
            "value": int(value),
            "tick_ms": int(tick_ms),
            "active_seq": int(active_seq),
            "ts": time.time(),
            "src": int(fr.src),
        }

    def get_user_report(self, node) -> dict | None:
        """Latest decoded MSG_USER_REPORT for node 1/'A' or 2/'B' (or None)."""
        try:
            pkg_node, _waddr = _norm_node(node)
        except (ValueError, TypeError):
            return None
        return self.user_reports.get(pkg_node)

    def _put_event(self, ev: dict) -> None:
        if self.on_event:
            try:
                self.on_event(ev)
            except Exception:
                pass

    def close(self) -> None:
        self._stop.set()
        if self._reader_thread and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=1.0)
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *a):
        self.close()

    # -------------------------------------------------------------- requests
    def request(self, dst: int, msg_type: int, payload: bytes = b"",
                expected_types: set[int] | tuple = (), timeout_s: float = 3.0,
                match_src: int | None = None, strict_seq: bool = True) -> Frame | None:
        if not expected_types:
            expected_types = (msg_type,)
        expected_types = set(expected_types)
        if C.MSG_ACK in expected_types:
            expected_types.add(C.MSG_NACK)
        with self._req_lock:
            seq = self._next_seq()
            self._send_raw_locked(dst, msg_type, payload, seq)
            deadline = time.time() + timeout_s
            deferred: list[Frame] = []
            found: Frame | None = None
            while time.time() < deadline:
                rem = deadline - time.time()
                if rem <= 0:
                    break
                try:
                    f = self.rx_queue.get(timeout=min(rem, 0.25))
                except queue.Empty:
                    continue
                if match_src is not None and f.src != match_src:
                    deferred.append(f)
                    continue
                if f.msg_type not in expected_types or (strict_seq and f.seq != seq):
                    # Don't silently eat unrelated frames; hold aside and restore after.
                    deferred.append(f)
                    continue
                found = f
                break
            for f in deferred:
                self.rx_queue.put(f)
            return found

    # ------------------------------------------------------------ file upload
    def _ack_ok(self, fr: Frame | None, expected_ack_type: int | None = None) -> bool:
        if fr is None:
            return False
        if fr.msg_type == C.MSG_ACK and len(fr.payload) >= 4:
            if expected_ack_type is not None and fr.payload[0] != expected_ack_type:
                return False
            return fr.payload[3] == C.ST_OK
        return False

    def upload_bytes(self, data: bytes, name: str = "payload.bin",
                     file_id: int | None = None, timeout_s: float = 5.0) -> dict:
        if len(data) > C.APP_MAX_BYTES and name.endswith(".bin"):
            raise ValueError(f"App binary exceeds {C.APP_MAX_BYTES} bytes: {len(data)}")
        if file_id is None:
            self._next_file_id = (self._next_file_id + 1) & 0x7FFFFFFF
            file_id = self._next_file_id
        name_ascii = "".join(ch for ch in name if ch.isalnum() or ch in ("_", "."))[:32] or "blob.bin"
        sha = hashlib.sha256(data).digest()

        # Firmware frozen rule (h_file_chunk): strict sequential offsets only; a missing
        # or out-of-order chunk aborts the whole upload on ESP32. Measured SPIFFS write
        # rate limit on this bridge: 15 ms/chunk drops data, >=25 ms/chunk is 100% clean.
        # So stream chunks at a steady 26 ms start spacing with up to 4 ACKs in flight
        # (26 ms instead of ~67 ms USB RTT per chunk -> ~4x faster), and on any failure
        # restart the entire file from BR_FILE_BEGIN.
        chunk_size = 480
        window = 4
        pace_s = 0.022  # 22 ms start-to-start period (UART RX ISR runs from IRAM during SPIFFS erase)
        t0 = time.time()
        last_err = None
        cur_fid = file_id

        for file_attempt in range(3):
            if file_attempt > 0:
                cur_fid = (cur_fid + 1) & 0x7FFFFFFF
                time.sleep(0.08)
            fr = self.request(C.ADDR_ESP32, C.BR_FILE_BEGIN,
                              struct.pack("<II", cur_fid, len(data)) + sha + name_ascii.encode("ascii"),
                              expected_types={C.MSG_ACK}, timeout_s=timeout_s, strict_seq=True)
            if not self._ack_ok(fr, C.BR_FILE_BEGIN):
                last_err = f"BR_FILE_BEGIN failed: {fr}"
                continue

            pending: dict[int, int] = {}
            deferred: list[Frame] = []
            file_ok = True
            nack_hits: list[tuple[int, str]] = []
            offsets = list(range(0, len(data), chunk_size))
            n_total = len(offsets)

            def drain_nonblocking():
                while True:
                    try:
                        f = self.rx_queue.get_nowait()
                    except queue.Empty:
                        return
                    if f.src == C.ADDR_ESP32 and f.msg_type in (C.MSG_ACK, C.MSG_NACK) and len(f.payload) >= 4 and f.payload[0] == C.BR_FILE_CHUNK:
                        off_got = pending.pop(f.seq, None)
                        if f.msg_type != C.MSG_ACK or f.payload[3] != C.ST_OK or off_got is None:
                            nack_hits.append((off_got if off_got is not None else -1, f.payload.hex()))
                    else:
                        deferred.append(f)

            try:
                with self._req_lock:
                    t_next = time.perf_counter()
                    for i, offset in enumerate(offsets):
                        payload = struct.pack("<II", cur_fid, offset) + data[offset: offset + chunk_size]
                        seq = self._next_seq()
                        self._send_raw_locked(C.ADDR_ESP32, C.BR_FILE_CHUNK, payload, seq)
                        pending[seq] = offset
                        now_pc = time.perf_counter()
                        t_next = (t_next if t_next > now_pc else now_pc) + pace_s
                        end_sleep = t_next
                        # Drain ACKs during the pacing sleep window
                        while True:
                            drain_nonblocking()
                            rem = end_sleep - time.perf_counter()
                            if rem <= 0:
                                break
                            time.sleep(min(rem, 0.004))
                        if len(pending) >= window:
                            # Wait until in-flight count drops below window
                            w_deadline = time.time() + timeout_s
                            while len(pending) >= window and time.time() < w_deadline:
                                drain_nonblocking()
                                if len(pending) >= window:
                                    time.sleep(0.003)
                            if len(pending) >= window:
                                file_ok = False
                                last_err = f"window stalled at chunk {i} pending offsets {sorted(pending.values())}"
                                break

                    # Collect remaining trailing ACKs
                    end_deadline = time.time() + timeout_s
                    while pending and time.time() < end_deadline:
                        drain_nonblocking()
                        if pending:
                            time.sleep(0.005)
                    if pending or nack_hits:
                        file_ok = False
                        last_err = f"missing ACK offsets {sorted(pending.values())}, nacks={nack_hits[:4]}"

                    if file_ok:
                        fr_end = self.request(C.ADDR_ESP32, C.BR_FILE_END, struct.pack("<I", cur_fid),
                                              expected_types={C.MSG_ACK}, timeout_s=timeout_s, strict_seq=True)
                        if not self._ack_ok(fr_end, C.BR_FILE_END):
                            file_ok = False
                            last_err = f"BR_FILE_END failed (size/sha): {fr_end}"
            finally:
                for f in deferred:
                    self.rx_queue.put(f)

            if file_ok:
                dt_ms = (time.time() - t0) * 1000.0
                return {"file_id": cur_fid, "size": len(data), "sha256": sha.hex(),
                        "upload_ms": round(dt_ms, 2), "attempts": file_attempt + 1, "chunks": n_total}

        raise BridgeError(f"upload_bytes failed after 3 full-file attempts: {last_err}")

    def upload_file(self, path: str | Path, name: str | None = None, file_id: int | None = None) -> dict:
        p = Path(path)
        return self.upload_bytes(p.read_bytes(), name=name or p.name, file_id=file_id)

    # ------------------------------------------------------------- flash STM32
    def flash_stm32(self, node, bin_path_or_bytes: str | Path | bytes,
                    opts: int = 0x02, timeout_s: float = 180.0,
                    on_progress: Callable[[dict], None] | None = None) -> dict:
        pkg_node, _waddr = _norm_node(node)
        if isinstance(bin_path_or_bytes, (str, Path)):
            data = Path(bin_path_or_bytes).read_bytes()
        else:
            data = bytes(bin_path_or_bytes)
        up = self.upload_bytes(data, name=f"app_{pkg_node}.bin")
        payload = struct.pack("<IBBH", up["file_id"], pkg_node, opts, 0)

        with self._req_lock:
            t0 = time.time()
            seq = self._next_seq()
            self._send_raw_locked(C.ADDR_ESP32, C.BR_FLASH_STM32, payload, seq)
            deadline = time.time() + timeout_s
            last_progress = None
            while time.time() < deadline:
                rem = deadline - time.time()
                try:
                    f = self.rx_queue.get(timeout=min(rem, 0.5))
                except queue.Empty:
                    continue
                if f.msg_type == C.BR_FLASH_PROGRESS:
                    d = {}
                    if len(f.payload) >= 8:
                        st, pct, nd, _r, el = struct.unpack("<BBBBI", f.payload[:8])
                        d = {"stage": st, "pct": pct, "node": nd, "elapsed_ms": el}
                    last_progress = d
                    if on_progress:
                        on_progress(d)
                    continue
                if f.msg_type == C.BR_FLASH_RESULT and len(f.payload) == C.BR_FLASH_RESULT_STRUCT.size:
                    vals = C.BR_FLASH_RESULT_STRUCT.unpack(f.payload)
                    names = ["status", "stage_done", "node", "rollback_done",
                             "sync_ms", "erase_ms", "write_ms", "verify_ms",
                             "boot_check_ms", "total_ms", "reserved"]
                    res = {k: v for k, v in zip(names, vals)}
                    res["file_id"] = up["file_id"]
                    res["upload_ms"] = up["upload_ms"]
                    res["host_total_ms"] = round((time.time() - t0) * 1000.0, 2)
                    res["last_progress"] = last_progress
                    res["bin_sha256"] = up["sha256"]
                    res["bin_size"] = len(data)
                    return res
                # Ignore MSG_ACK for BR_FLASH_STM32 if firmware sends start ACK
            raise BridgeError(f"BR_FLASH_STM32 timed out after {timeout_s}s; last_progress={last_progress}")

    # -------------------------------------------------------- NodeTransport API
    def _expect_types_for(self, msg_type: int) -> set[int]:
        mapping = {
            C.MSG_PING: {C.MSG_PONG},
            C.MSG_PKG_CHUNK: {C.MSG_ACK, C.MSG_PKG_STORED},
            C.MSG_PKG_ACTIVATE: {C.MSG_ACK},
            C.MSG_PKG_CONFIRM: {C.MSG_ACK},
            C.MSG_PKG_ROLLBACK: {C.MSG_ACK},
            C.MSG_PKG_SHADOW: {C.MSG_ACK},
            C.MSG_PKG_INFO_REQ: {C.MSG_PKG_INFO},
            C.MSG_TEST_MODE: {C.MSG_ACK},
            C.MSG_SET_EXEC_MODE: {C.MSG_ACK},
            C.MSG_VM_LOAD_RAW: {C.MSG_VM_LOAD_RAW},
            C.MSG_TEST_RUN: {C.MSG_TEST_RESULT},
            C.MSG_TEST_RUN_FULL: {C.MSG_TEST_RUN_FULL},
            C.MSG_TEST_INPUT: {C.MSG_ACK},
        }
        return mapping.get(msg_type, {C.MSG_ACK, msg_type})

    def send_to_node(self, node: int, msg_type: int, payload: bytes = b"",
                     timeout_s: float = 3.0) -> tuple[bool, bytes]:
        _pkg_id, waddr = _norm_node(node)
        exp = self._expect_types_for(msg_type)
        # ST compound ACK from firmware uses strict_seq; for info/test replies seq may differ -> flexible
        strict = (C.MSG_ACK in exp)
        fr = self.request(waddr, msg_type, payload, expected_types=exp,
                          timeout_s=timeout_s, match_src=waddr, strict_seq=strict)
        if fr is None:
            return False, b""
        if fr.msg_type == C.MSG_ACK and len(fr.payload) >= 4:
            return fr.payload[3] == C.ST_OK, fr.payload
        if fr.msg_type == C.MSG_PKG_STORED and len(fr.payload) >= 1:
            return fr.payload[0] == 0, fr.payload
        return True, fr.payload

    def query_telemetry(self, node: int, timeout_s: float = 2.0,
                        min_uptime_ms: int | None = None) -> dict | None:
        """Return a telemetry sample for node (1=A, 2=B) keyed by wire address.

        If min_uptime_ms is given, waits until a sample with uptime_ms >= that value
        arrives (up to timeout_s), preventing stale pre-activation cache reads.
        """
        _pkg_id, waddr = _norm_node(node)
        deadline = time.time() + max(0.05, timeout_s)
        while True:
            entry = self.telemetry_cache.get(waddr)
            now = time.time()
            if entry is not None:
                ts, d = entry
                fresh_enough = (min_uptime_ms is None and (now - ts) <= 1.5)
                if min_uptime_ms is not None and int(d.get("uptime_ms", 0)) >= int(min_uptime_ms):
                    fresh_enough = True
                if fresh_enough:
                    return dict(d)
            if now >= deadline:
                return dict(entry[1]) if (entry is not None and min_uptime_ms is None) else None
            time.sleep(0.01)

    def query_pkg_info(self, node: int, timeout_s: float = 2.0) -> dict | None:
        """Query MSG_PKG_INFO_REQ -> 56B MSG_PKG_INFO {slots, active_seq, max_seq}."""
        _pkg_id, waddr = _norm_node(node)
        fr = None
        for _try in range(3):
            fr = self.request(waddr, C.MSG_PKG_INFO_REQ, b"", expected_types={C.MSG_PKG_INFO},
                              timeout_s=timeout_s, match_src=waddr, strict_seq=False)
            if fr is not None and len(fr.payload) >= 56:
                break
        if fr is None or len(fr.payload) < 56:
            return None
        pl = fr.payload[:56]
        slots = []
        for i in range(4):
            b = pl[i * 12:(i + 1) * 12]
            slots.append({"slot": b[0], "committed": bool(b[1]),
                          "flags": struct.unpack_from("<H", b, 2)[0],
                          "seq": struct.unpack_from("<I", b, 4)[0]})
        active_seq, max_seq = struct.unpack_from("<II", pl, 48)
        return {"slots": slots, "active_seq": active_seq, "max_seq": max_seq}

    # ---------------------------------------------------------- script helpers
    def upload_script_package(self, pkg: bytes, node, chunk_size: int = 256,
                              pace_ms: float = 18.0, retries: int = 3,
                              per_attempt_timeout_s: float = 2.0) -> dict:
        """Upload signed script package to STM32 via bridge with bounded retry.

        Firmware only replies MSG_PKG_STORED when a complete package is staged
        (no ACK per intermediate chunk). Offset 0 resets its staging buffer and
        re-uploading an already stored monotonic_seq is idempotent on the board,
        so resending from chunk 0 on timeout is safe and absorbs rare frame loss.
        Unrelated frames popped from rx_queue are restored afterwards.
        """
        _pkg_id, waddr = _norm_node(node)
        from wire.package import unpack_pkg_header
        want_seq = int(unpack_pkg_header(pkg[:C.PKG_HDR_SIZE])["monotonic_seq"])
        t0 = time.time()
        n_chunks = (len(pkg) + chunk_size - 1) // chunk_size
        last_err = None

        with self._req_lock:
            # Drop stale MSG_PKG_STORED from earlier uploads so they can never be misread
            # as the response of a later package.
            keep0: list[Frame] = []
            while True:
                try:
                    f0 = self.rx_queue.get_nowait()
                except queue.Empty:
                    break
                if not (f0.src == waddr and f0.msg_type == C.MSG_PKG_STORED):
                    keep0.append(f0)
            for f0 in keep0:
                self.rx_queue.put(f0)

            for attempt in range(1, max(1, retries) + 1):
                deferred: list[Frame] = []
                stored_payload = None
                try:
                    last_seq = 0
                    for idx in range(n_chunks):
                        offset = idx * chunk_size
                        chunk = pkg[offset: offset + chunk_size]
                        pl = struct.pack("<HH", len(pkg), offset) + chunk
                        seq = self._next_seq()
                        last_seq = seq
                        self._send_raw_locked(waddr, C.MSG_PKG_CHUNK, pl, seq)
                        time.sleep(pace_ms / 1000.0)
                        # Non-blocking scan for early NACKs targeted at this chunk seq
                        keep_drain: list[Frame] = []
                        while True:
                            try:
                                f = self.rx_queue.get_nowait()
                            except queue.Empty:
                                break
                            if (f.src == waddr and f.seq == seq and f.msg_type == C.MSG_NACK):
                                raise BridgeError(f"chunk {idx} NACK: {f.payload.hex()}")
                            if (f.src == waddr and f.msg_type == C.MSG_PKG_STORED and len(f.payload) >= 8
                                    and struct.unpack("<I", f.payload[2:6])[0] == want_seq):
                                stored_payload = f.payload
                            else:
                                keep_drain.append(f)
                        for f in keep_drain:
                            self.rx_queue.put(f)

                    deadline = time.time() + per_attempt_timeout_s
                    while stored_payload is None and time.time() < deadline:
                        try:
                            f = self.rx_queue.get(timeout=max(0.02, min(0.1, deadline - time.time())))
                        except queue.Empty:
                            continue
                        if f.src == waddr and f.msg_type == C.MSG_PKG_STORED and len(f.payload) >= 8:
                            st_b, _slot_b, seq_u32, _err = struct.unpack("<BBIH", f.payload[:8])
                            if (st_b == 0 and seq_u32 == want_seq) or (st_b != 0 and f.seq == last_seq and seq_u32 in (0, want_seq)):
                                stored_payload = f.payload
                                break
                        elif f.src == waddr and f.msg_type == C.MSG_NACK and f.seq == last_seq:
                            last_err = f"final chunk NACK {f.payload.hex()}"
                            break
                        deferred.append(f)
                finally:
                    for f in deferred:
                        self.rx_queue.put(f)

                if stored_payload is not None:
                    st_b, slot_b, seq_u32, err_u16 = struct.unpack("<BBIH", stored_payload[:8])
                    if st_b != 0:
                        last_err = f"store failed status={st_b} err={err_u16}"
                        continue
                    return {
                        "ok": True, "status_byte": st_b, "slot": slot_b, "seq": seq_u32,
                        "err_code": err_u16, "chunks": n_chunks, "size": len(pkg),
                        "upload_ms": round((time.time() - t0) * 1000, 2),
                        "attempts": attempt,
                    }
                if last_err is None:
                    last_err = "timeout waiting for MSG_PKG_STORED"

        raise BridgeError(f"upload_script_package failed after {retries} attempts (seq={want_seq}): {last_err}")
