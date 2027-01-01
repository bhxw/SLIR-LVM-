"""PC 纯软件模拟的两块 STM32 节点（无硬件时充分单测发布状态机）。

模拟内容（消息格式严格按 ``spec/wire_and_semantics.md`` §1.1–1.3）：
* 接收 ``MSG_PKG_CHUNK`` 分片 → 顺序校验 → 收齐后验签/校验 → 写 4 个脚本槽（内存模拟 Flash 页）；
* ``MSG_PKG_ACTIVATE`` / ``MSG_PKG_CONFIRM`` / ``MSG_PKG_ROLLBACK`` 的槽位与序号语义；
* ``MSG_TEST_RUN`` 用本地 VM（C DLL 或 Python 参考 VM）跑测试帧并回 ``MSG_TEST_RESULT``；
* ``MSG_TELEMETRY`` 遥测（active_seq/confirmed_seq/max_seq/故障计数），供 ``query_telemetry`` 解析；
* **故障注入**：指定版本在试运行第 N 虚拟秒报故障事件/无心跳，用于覆盖自动回滚分支；
* **分片损坏注入**：模拟传输误码，节点回 NACK 并清空暂存，逼发送方从 0 重发。

``NodeTransport`` 的 ``node`` 参数统一用 **包内节点号 1=A / 2=B**，内部映射到线地址
``ADDR_STM32_A=2`` / ``ADDR_STM32_B=3``。
"""
from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass, field
from typing import Any

from compiler import constants as C
from wire.frame import Frame, FrameStreamParser, encode_frame
from wire.package import unpack_pkg_header, verify_package

from cloud import vm_bridge
from cloud.env_utils import redact

NODE_TO_ADDR = {1: C.ADDR_STM32_A, 2: C.ADDR_STM32_B}
ADDR_TO_NODE = {C.ADDR_STM32_A: 1, C.ADDR_STM32_B: 2}

STATE_BOOT, STATE_RUN, STATE_TEST, STATE_SAFE_HOLD, STATE_SHADOW = 0, 1, 2, 3, 4

ACK_FMT = struct.Struct("<BHB")
STORED_FMT = struct.Struct("<BBIH")  # [status u8, slot u8, seq u32 LE, err u16] matches STM32 C
CHUNK_HDR_FMT = struct.Struct("<HH")
FAULT_FMT = struct.Struct("<HHII")
TEST_RUN_HDR_FMT = struct.Struct("<BBH")
TEST_RESULT_HDR_FMT = struct.Struct("<BBH")
FRAME_RESULT_FMT = C.FRAME_RESULT_STRUCT
INPUT_IMAGE_FMT = C.INPUT_IMAGE_STRUCT
TELEMETRY_FMT = C.TELEMETRY_STRUCT
PONG_FMT = struct.Struct("<BBHIII")


def ack_payload(ack_type: int, ack_seq: int, status: int = C.ST_OK) -> bytes:
    return ACK_FMT.pack(ack_type & 0xFF, ack_seq & 0xFFFF, status & 0xFF)


def parse_ack(payload: bytes) -> tuple[int, int, int]:
    if len(payload) < 4:
        return (0, 0, C.ST_ERR_BAD_PARAM)
    return ACK_FMT.unpack(payload[:4])


@dataclass
class SimSlot:
    seq: int
    pkg: bytes
    committed: bool = True
    confirmed: bool = False


@dataclass
class FaultInjection:
    """故障注入配置：对指定 seq 在试运行第 ``after_s`` 虚拟秒触发。"""
    seq: int
    mode: str = "fault_event"          # fault_event | no_heartbeat | vm_fault
    after_s: float = 0.05
    once: bool = True
    fired: bool = False


@dataclass
class SimNode:
    node: int
    slots: list[SimSlot] = field(default_factory=list)
    stage_buf: bytearray = field(default_factory=bytearray)
    stage_expected: int = 0
    active_seq: int = 0
    confirmed_seq: int = 0
    max_seq: int = 0
    state: int = STATE_BOOT
    uptime_ms: int = 0
    fault_cnt: int = 0
    safety_reject_cnt: int = 0
    rollback_cnt: int = 0
    last_err: int = 0
    reset_cause: int = 0
    mpu_pitch_cdeg: int = 0
    mpu_roll_cdeg: int = 0
    out_servo1_cdeg: int = 9000
    out_servo2_cdeg: int = 9000
    out_led_mask: int = 0
    out_alarm: int = 0
    last_heartbeat_s: float = 0.0
    activated_at_s: float = 0.0
    shadow_seq: int = 0
    vm_fault_latched: int = 0

    def find_slot(self, seq: int) -> SimSlot | None:
        for slot in self.slots:
            if slot.committed and slot.seq == seq:
                return slot
        return None

    def free_slot(self) -> int:
        if len(self.slots) < 4:
            return len(self.slots)
        # 轮换：优先覆盖"非激活且非 last_good"的槽，绝不能把当前运行槽或最高已确认槽擦掉
        last_good = self.max_confirmed_seq()
        candidates = [i for i, s in enumerate(self.slots)
                      if s.seq != self.active_seq and s.seq != last_good and not s.confirmed]
        if not candidates:
            candidates = [i for i, s in enumerate(self.slots)
                          if s.seq != self.active_seq and s.seq != last_good]
        if not candidates:
            candidates = [i for i, s in enumerate(self.slots) if s.seq != self.active_seq]
        return candidates[0] if candidates else 0

    def max_confirmed_seq(self) -> int:
        seqs = [s.seq for s in self.slots if s.committed and s.confirmed]
        return max(seqs) if seqs else 0


class SimulatedTransport:
    """两块 STM32 节点的纯软件模拟传输层（实现 NodeTransport 协议）。"""

    is_simulated = True
    mode_label_zh = "仿真模式"

    def __init__(self, *, time_scale: float = 1.0, latency_ms: float = 0.0,
                 fault_injections: list[FaultInjection] | None = None,
                 corrupt_next_chunk: bool = False, vm_enabled: bool | None = None,
                 hmac_key: bytes | None = None):
        self.time_scale = max(1e-6, float(time_scale))
        self.latency_ms = max(0.0, float(latency_ms))
        self.nodes: dict[int, SimNode] = {1: SimNode(1), 2: SimNode(2)}
        self.fault_injections: list[FaultInjection] = list(fault_injections or [])
        self.corrupt_next_chunk = bool(corrupt_next_chunk)
        self.hmac_key = hmac_key
        self.vm_enabled = vm_bridge.available() if vm_enabled is None else bool(vm_enabled)
        self._t0 = time.perf_counter()
        self._parsers: dict[int, FrameStreamParser] = {}
        self._pending: dict[int, list[Frame]] = {}
        self.telemetry_cache: dict[int, dict] = {}
        self.event_log: list[dict] = []
        self.frame_errors = 0
        self.chunks_received: dict[int, int] = {1: 0, 2: 0}
        self.activated_at: dict[int, float] = {}
        self.fault_fired: dict[int, bool] = {}

    # ------------------------------------------------------------- 虚拟时钟
    def now_virtual(self) -> float:
        return (time.perf_counter() - self._t0) * self.time_scale

    def _advance(self) -> None:
        """推进虚拟时间并检查故障注入定时器。"""
        now = self.now_virtual()
        for node in self.nodes.values():
            node.uptime_ms = int(now * 1000.0)
            node.last_heartbeat_s = now
        for inj in self.fault_injections:
            if inj.fired:
                continue
            node = self._node_with_active(inj.seq)
            if node is None:
                continue
            started = self.activated_at.get(node.node, now)
            if (now - started) >= inj.after_s:
                self._apply_fault(node, inj)
                inj.fired = True

    def _node_with_active(self, seq: int) -> SimNode | None:
        for node in self.nodes.values():
            if node.active_seq == seq and seq != 0:
                return node
        return None

    def _apply_fault(self, node: SimNode, inj: FaultInjection) -> None:
        """注入故障：故障计数+1；未确认版本立即自动回滚到已确认槽（§1.2 自动回滚规则）。"""
        node.fault_cnt += 1
        node.last_err = C.SVM_ERR_STEP_BUDGET if inj.mode == "vm_fault" else 0x11
        self.fault_fired[node.node] = True
        self.event_log.append({"t": self.now_virtual(), "node": node.node, "kind": "fault_event",
                               "mode": inj.mode, "seq": node.active_seq,
                               "fault_cnt": node.fault_cnt})
        if inj.mode == "no_heartbeat":
            # 无心跳：让遥测暂时不可读（由 query_telemetry 处理）
            return
        active_slot = node.find_slot(node.active_seq)
        if active_slot is not None and not active_slot.confirmed:
            target = self._max_confirmed_seq(node)
            node.active_seq = target
            node.rollback_cnt += 1
            node.state = STATE_RUN if target else STATE_SAFE_HOLD
            self.activated_at[node.node] = self.now_virtual()
            self.event_log.append({"t": self.now_virtual(), "node": node.node,
                                   "kind": "auto_rollback", "from_seq": inj.seq, "to_seq": target})
        elif node.active_seq == 0:
            node.state = STATE_SAFE_HOLD

    def _max_confirmed_seq(self, node: SimNode) -> int:
        seqs = [s.seq for s in node.slots if s.committed and s.confirmed]
        return max(seqs) if seqs else 0

    # ------------------------------------------------------------- 传输接口
    def send_to_node(self, node: int, msg_type: int, payload: bytes,
                     timeout_s: float = 3.0) -> tuple[bool, bytes]:
        """向节点发请求帧并等响应帧，返回 ``(成功, 响应 payload)``。"""
        if int(node) not in self.nodes:
            return False, b""
        self._advance()
        if self.latency_ms:
            # 模拟链路时延（按虚拟时间缩短，避免单测变慢）
            time.sleep(min(0.05, self.latency_ms / 1000.0 / self.time_scale))
        sim = self.nodes[int(node)]
        addr = NODE_TO_ADDR[int(node)]
        frame_bytes = encode_frame(C.ADDR_HOST, addr, int(msg_type), self._next_frame_seq(int(node)), payload)
        parser = self._parsers.setdefault(int(node), FrameStreamParser())
        frames = parser.feed(frame_bytes)
        self.frame_errors += parser.errors
        if not frames:
            return False, b""
        request = frames[0]
        try:
            resp_type, resp_payload = self._handle_message(int(node), request)
        except Exception as exc:  # 模拟节点内部异常 → NACK
            self.event_log.append({"t": self.now_virtual(), "node": int(node),
                                   "kind": "node_exception", "message": redact(str(exc))[:200]})
            resp_type, resp_payload = C.MSG_NACK, ack_payload(request.msg_type, request.seq, C.ST_ERR_UNKNOWN_TYPE)
        if resp_type is None:
            return False, b""
        resp_frame = encode_frame(addr, C.ADDR_HOST, resp_type, request.seq, resp_payload)
        _ = sim
        return True, resp_payload

    def _next_frame_seq(self, node: int) -> int:
        self._pending.setdefault(node, [])
        seq = (len(self._pending[node]) + 1) & 0xFFFF
        return seq

    def query_telemetry(self, node: int, timeout_s: float = 2.0) -> dict | None:
        """返回最近一次遥测（解析后的 dict）；无心跳注入时返回 ``None``。"""
        if int(node) not in self.nodes:
            return None
        self._advance()
        sim = self.nodes[int(node)]
        if self._no_heartbeat_active(sim):
            return None
        telemetry = self._build_telemetry(sim)
        self.telemetry_cache[int(node)] = telemetry
        return telemetry

    def _no_heartbeat_active(self, node: SimNode) -> bool:
        for inj in self.fault_injections:
            if inj.mode != "no_heartbeat" or not inj.fired:
                continue
            if self.fault_fired.get(node.node) and node.active_seq == inj.seq:
                return True
        return False

    # ------------------------------------------------------------- 消息处理
    def _handle_message(self, node_id: int, frame: Frame) -> tuple[int | None, bytes]:
        node = self.nodes[node_id]
        msg = int(frame.msg_type)
        payload = frame.payload
        if msg == C.MSG_PING:
            node.state = node.state if node.active_seq else STATE_BOOT
            return C.MSG_PONG, PONG_FMT.pack(node_id, C.PROTO_VER, C.ABI_VERSION,
                                             node.uptime_ms, 0x00010001, node.reset_cause)
        if msg == C.MSG_PKG_CHUNK:
            return self._on_pkg_chunk(node, payload, frame.seq)
        if msg == C.MSG_PKG_ACTIVATE:
            return self._on_activate(node, payload)
        if msg == C.MSG_PKG_CONFIRM:
            return self._on_confirm(node, payload)
        if msg == C.MSG_PKG_ROLLBACK:
            return self._on_rollback(node, payload)
        if msg == C.MSG_PKG_INFO_REQ:
            return C.MSG_PKG_INFO, self._pkg_info_payload(node)
        if msg == C.MSG_PKG_SHADOW:
            return self._on_shadow(node, payload)
        if msg == C.MSG_TEST_MODE:
            node.state = STATE_TEST if payload and payload[0] else STATE_RUN
            return C.MSG_ACK, ack_payload(C.MSG_TEST_MODE, frame.seq, C.ST_OK)
        if msg == C.MSG_TEST_RUN:
            return self._on_test_run(node, payload)
        if msg == C.MSG_TELEMETRY:
            return C.MSG_TELEMETRY, self._telemetry_payload(node)
        if msg == C.MSG_FAULT_EVENT:
            return C.MSG_ACK, ack_payload(C.MSG_FAULT_EVENT, frame.seq, C.ST_OK)
        if msg == C.MSG_VM_LOAD_RAW:
            return C.MSG_VM_LOAD_RAW, struct.pack("<HH", 0, 0)
        return C.MSG_NACK, ack_payload(msg, frame.seq, C.ST_ERR_UNKNOWN_TYPE)

    # ---- 包上传 ----
    def _on_pkg_chunk(self, node: SimNode, payload: bytes, frame_seq: int) -> tuple[int, bytes]:
        self.chunks_received[node.node] += 1
        if self.corrupt_next_chunk:
            # 模拟传输误码：清空暂存并回 BAD_CRC，逼发送方从 0 重发
            self.corrupt_next_chunk = False
            node.stage_buf = bytearray()
            node.stage_expected = 0
            self.event_log.append({"t": self.now_virtual(), "node": node.node,
                                   "kind": "chunk_corrupted", "seq": frame_seq})
            return C.MSG_NACK, ack_payload(C.MSG_PKG_CHUNK, frame_seq, C.ST_ERR_BAD_CRC)
        if len(payload) < 4:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_CHUNK, frame_seq, C.ST_ERR_BAD_PARAM)
        total, offset = CHUNK_HDR_FMT.unpack(payload[:4])
        data = payload[4:]
        if total == 0 or total > C.PKG_MAX_TOTAL or offset > total or len(data) == 0:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_CHUNK, frame_seq, C.ST_ERR_BAD_PARAM)
        if offset == 0:
            node.stage_buf = bytearray(total)
            node.stage_expected = total
        elif offset != len(node.stage_buf) and node.stage_expected == 0:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_CHUNK, frame_seq, C.ST_ERR_BAD_PARAM)
        if offset + len(data) > len(node.stage_buf):
            return C.MSG_NACK, ack_payload(C.MSG_PKG_CHUNK, frame_seq, C.ST_ERR_NO_SPACE)
        node.stage_buf[offset: offset + len(data)] = data
        received = max(offset + len(data), 0)
        if received < node.stage_expected:
            return C.MSG_ACK, ack_payload(C.MSG_PKG_CHUNK, frame_seq, C.ST_OK)
        # 收齐 → 验签 + 写槽
        pkg = bytes(node.stage_buf)
        ok, info = verify_package(pkg, key=self.hmac_key, expected_target=node.node)
        if not ok or not isinstance(info, dict):
            node.stage_buf = bytearray()
            node.stage_expected = 0
            return C.MSG_PKG_STORED, STORED_FMT.pack(1, 0xFF, 0, C.SVM_VAL_BAD_PKG_FIELD)
        seq = int(info["monotonic_seq"])
        node.stage_buf = bytearray()
        node.stage_expected = 0
        # RFC 9124 重放防护：序号必须严格大于板上已见最大序号（同号视为重传/幂等，允许）
        if seq < node.max_seq:
            self.event_log.append({"t": self.now_virtual(), "node": node.node,
                                   "kind": "replay_rejected", "seq": seq,
                                   "max_seq": node.max_seq})
            return C.MSG_PKG_STORED, STORED_FMT.pack(1, 0xFF, seq, C.SVM_VAL_BAD_PKG_FIELD)
        slot_idx = node.free_slot()
        slot = SimSlot(seq=seq, pkg=pkg, committed=True, confirmed=False)
        if slot_idx < len(node.slots):
            node.slots[slot_idx] = slot
        else:
            node.slots.append(slot)
        node.max_seq = max(node.max_seq, seq)
        self.event_log.append({"t": self.now_virtual(), "node": node.node, "kind": "stored",
                               "seq": seq, "slot": slot_idx, "bytes": len(pkg)})
        return C.MSG_PKG_STORED, STORED_FMT.pack(0, slot_idx, seq, 0)

    # ---- 激活 / 确认 / 回滚 ----
    def _on_activate(self, node: SimNode, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < 4:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_ACTIVATE, 0, C.ST_ERR_BAD_PARAM)
        seq = int.from_bytes(payload[:4], "little")
        slot = node.find_slot(seq)
        if slot is None:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_ACTIVATE, 0, C.ST_ERR_BAD_PARAM)
        node.active_seq = seq
        node.state = STATE_RUN
        node.vm_fault_latched = 0
        self.activated_at[node.node] = self.now_virtual()
        self.event_log.append({"t": self.now_virtual(), "node": node.node, "kind": "activate",
                               "seq": seq})
        return C.MSG_ACK, ack_payload(C.MSG_PKG_ACTIVATE, 0, C.ST_OK)

    def _on_confirm(self, node: SimNode, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < 4:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_CONFIRM, 0, C.ST_ERR_BAD_PARAM)
        seq = int.from_bytes(payload[:4], "little")
        slot = node.find_slot(seq)
        if slot is None:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_CONFIRM, 0, C.ST_ERR_BAD_PARAM)
        slot.confirmed = True
        node.confirmed_seq = max(node.confirmed_seq, seq) if node.confirmed_seq != seq else seq
        if node.active_seq == seq:
            node.confirmed_seq = seq
        self.event_log.append({"t": self.now_virtual(), "node": node.node, "kind": "confirm",
                               "seq": seq})
        return C.MSG_ACK, ack_payload(C.MSG_PKG_CONFIRM, 0, C.ST_OK)

    def _on_rollback(self, node: SimNode, payload: bytes) -> tuple[int, bytes]:
        reason = int.from_bytes(payload[:4], "little") if len(payload) >= 4 else 0
        target = self._max_confirmed_seq(node)
        node.active_seq = target
        node.rollback_cnt += 1
        node.state = STATE_RUN if target else STATE_SAFE_HOLD
        self.activated_at[node.node] = self.now_virtual()
        self.event_log.append({"t": self.now_virtual(), "node": node.node, "kind": "rollback",
                               "reason": reason, "to_seq": target})
        return C.MSG_ACK, ack_payload(C.MSG_PKG_ROLLBACK, 0, C.ST_OK)

    def _on_shadow(self, node: SimNode, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < 4:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_SHADOW, 0, C.ST_ERR_BAD_PARAM)
        seq = int.from_bytes(payload[:4], "little")
        slot = node.find_slot(seq)
        if slot is None:
            return C.MSG_NACK, ack_payload(C.MSG_PKG_SHADOW, 0, C.ST_ERR_BAD_PARAM)
        node.shadow_seq = seq
        node.state = STATE_SHADOW
        # 影子模式只做一次试跑（不改变 active_seq）
        if self.vm_enabled:
            try:
                body = self._slot_body(slot)
                frames = vm_bridge.build_generic_stimulus(10, seed=7)
                outs = vm_bridge.run_trace(body, frames)
                faults = [o for o in outs if int(o.get("ret_code", 0) or 0) >= 100]
                if faults:
                    node.state = STATE_RUN
                    return C.MSG_NACK, ack_payload(C.MSG_PKG_SHADOW, 0, C.SVM_ERR_BAD_OPCODE)
            except Exception:
                node.state = STATE_RUN
        node.state = STATE_RUN
        self.event_log.append({"t": self.now_virtual(), "node": node.node, "kind": "shadow_ok",
                               "seq": seq})
        return C.MSG_ACK, ack_payload(C.MSG_PKG_SHADOW, 0, C.ST_OK)

    def _slot_body(self, slot: SimSlot) -> bytes:
        ok, info = verify_package(slot.pkg, key=self.hmac_key)
        if ok and isinstance(info, dict):
            return info["body"]
        return b""

    # ---- 测试运行 ----
    def _on_test_run(self, node: SimNode, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < 4:
            return C.MSG_NACK, ack_payload(C.MSG_TEST_RUN, 0, C.ST_ERR_BAD_PARAM)
        period_code, n_frames, _res = TEST_RUN_HDR_FMT.unpack(payload[:4])
        n_frames = min(int(n_frames), C.TEST_RUN_MAX_FRAMES)
        body = b""
        caps_read = caps_write = 0
        active = node.find_slot(node.active_seq) if node.active_seq else None
        if active is not None:
            ok, info = verify_package(active.pkg, key=self.hmac_key)
            if ok and isinstance(info, dict):
                body = info["body"]
                caps_read = int(info.get("caps_read", 0))
                caps_write = int(info.get("caps_write", 0))
        frames = []
        offset = 4
        for _ in range(n_frames):
            if offset + INPUT_IMAGE_FMT.size > len(payload):
                break
            fields = INPUT_IMAGE_FMT.unpack(payload[offset: offset + INPUT_IMAGE_FMT.size])
            offset += INPUT_IMAGE_FMT.size
            frames.append({
                "seq": fields[0], "tick_ms": fields[1], "pitch_cdeg": fields[2],
                "roll_cdeg": fields[3], "acc_mg": fields[4], "gyro_z_dps10": fields[5],
                "ext_lux": fields[6], "flags": fields[7],
            })
        outs: list[dict] = []
        if self.vm_enabled and body:
            try:
                outs = vm_bridge.run_trace(body, frames, caps_read=caps_read,
                                           caps_write=caps_write,
                                           period_ms=C.PERIOD_CODES[period_code]
                                           if 0 <= period_code < len(C.PERIOD_CODES) else None)
            except Exception as exc:
                self.event_log.append({"t": self.now_virtual(), "node": node.node,
                                       "kind": "test_exception", "message": str(exc)[:200]})
        if not outs:
            outs = [{"ret_code": C.SVM_ERR_CORRUPT_BODY if not body else 0,
                     "safe_servo1_cdeg": node.out_servo1_cdeg, "safe_led_mask": node.out_led_mask,
                     "steps": 0} for _ in frames]
        results = []
        for out in outs:
            results.append(FRAME_RESULT_FMT.pack(
                int(out.get("ret_code", 0) or 0) & 0xFF, int(out.get("safety_modified", 0) or 0) & 0xFF,
                min(int(out.get("steps", 0) or 0), 0xFFFF),
                int(out.get("raw_servo1_cdeg", out.get("safe_servo1_cdeg", 9000)) or 9000),
                int(out.get("raw_led_mask", 0) or 0),
                int(out.get("safe_servo1_cdeg", 9000) or 9000),
                int(out.get("safe_led_mask", 0) or 0),
            ))
        resp = TEST_RESULT_HDR_FMT.pack(len(results) & 0xFF, 0, 0) + b"".join(results)
        return C.MSG_TEST_RESULT, resp

    # ---- 遥测 ----
    def _pkg_info_payload(self, node: SimNode) -> bytes:
        out = bytearray()
        for idx in range(4):
            slot = node.slots[idx] if idx < len(node.slots) else None
            flags = 0
            if slot and slot.committed:
                flags |= 0x01
            if slot and slot.confirmed:
                flags |= 0x02
            out += struct.pack("<BBHII", idx, 1 if slot else 0, flags,
                               slot.seq if slot else 0, len(slot.pkg) if slot else 0)
        out += struct.pack("<II", node.active_seq, node.max_seq)
        return bytes(out)

    def _telemetry_payload(self, node: SimNode) -> bytes:
        if node.state == STATE_TEST:
            state = STATE_TEST
        elif node.active_seq == 0 and node.state in (STATE_BOOT, STATE_SAFE_HOLD):
            state = node.state
        else:
            state = STATE_RUN
        payload = TELEMETRY_FMT.pack(
            node.node, state, 0, node.active_seq, node.confirmed_seq, node.max_seq,
            node.uptime_ms, node.mpu_pitch_cdeg, node.mpu_roll_cdeg, 0,
            node.out_servo1_cdeg, node.out_servo2_cdeg, node.out_led_mask, node.out_alarm,
            node.fault_cnt, node.safety_reject_cnt, node.rollback_cnt, node.last_err,
            node.reset_cause,
        )
        return payload

    def _build_telemetry(self, node: SimNode) -> dict:
        payload = self._telemetry_payload(node)
        values = TELEMETRY_FMT.unpack(payload)
        telemetry = {name: values[idx] for idx, (name, _fmt) in enumerate(C.TELEMETRY_FIELDS)}
        telemetry.update({
            "state_name": {0: "BOOT", 1: "RUN", 2: "TEST", 3: "SAFE_HOLD", 4: "SHADOW"}.get(
                telemetry.get("state", 0), "UNKNOWN"),
            "online": True,
            "mode": "simulated",
            "virtual_time_s": round(self.now_virtual(), 3),
        })
        if telemetry["active_seq"]:
            slot = node.find_slot(telemetry["active_seq"])
            telemetry["active_confirmed"] = bool(slot and slot.confirmed)
        else:
            telemetry["active_confirmed"] = False
        return telemetry

    # ------------------------------------------------------------- 测试辅助
    def inject_fault(self, seq: int, *, mode: str = "fault_event", after_s: float = 0.05) -> None:
        self.fault_injections.append(FaultInjection(seq=int(seq), mode=mode, after_s=float(after_s)))

    def clear_fault_injections(self) -> None:
        self.fault_injections.clear()
        self.fault_fired.clear()

    def node_online(self, node: int) -> bool:
        return int(node) in self.nodes

    def node_summary(self, node: int) -> dict:
        sim = self.nodes[int(node)]
        return {
            "node": int(node),
            "line_addr": NODE_TO_ADDR[int(node)],
            "active_seq": sim.active_seq,
            "confirmed_seq": sim.confirmed_seq,
            "max_seq": sim.max_seq,
            "slots": [{"seq": s.seq, "confirmed": s.confirmed, "bytes": len(s.pkg)} for s in sim.slots],
            "fault_cnt": sim.fault_cnt,
            "rollback_cnt": sim.rollback_cnt,
            "state": sim.state,
        }

    def reset(self) -> None:
        self.nodes = {1: SimNode(1), 2: SimNode(2)}
        self._t0 = time.perf_counter()
        self.event_log.clear()
        self.fault_injections.clear()
        self.fault_fired.clear()
        self.telemetry_cache.clear()
        self.activated_at.clear()


# 便捷构造函数（测试/API 默认用这个）
def make_simulated_transport(**kwargs) -> SimulatedTransport:
    return SimulatedTransport(**kwargs)
