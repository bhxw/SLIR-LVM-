"""灰度发布与回滚状态机（传输层可替换：仿真 / 真机串口桥）。

状态机：
``STAGED → [SHADOW_TEST] → UPLOADING → ACTIVATING → TRIAL → CONFIRMED``
失败/超时：``... → ROLLING_BACK → ROLLED_BACK``；包被拒：``REJECTED``。

* ``NodeTransport`` 的 ``node`` 参数统一为 **包内节点号 1=A / 2=B**（线地址 2/3 由传输层内部映射）；
* 试运行窗口用"虚拟时钟"计算：真机用真实秒数；仿真单测把 ``time_scale`` 调大即可秒级跑完；
* 全程通过 ``on_event(dict)`` 回调实时推送阶段事件（WebSocket 大屏用）。
"""
from __future__ import annotations

import hashlib
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from compiler import constants as C
from wire.package import unpack_pkg_header, verify_package

from cloud import vm_bridge
from cloud.env_utils import redact
from cloud.registry import (STATUS_CONFIRMED, STATUS_ROLLBACK_REISSUE,
                            STATUS_ROLLED_BACK, STATUS_TRIAL, VersionRegistry)

# ---------------------------------------------------------------------------
# 阶段常量（前端/事件总线共用）
# ---------------------------------------------------------------------------
STAGE_STAGED = "STAGED"
STAGE_SHADOW_TEST = "SHADOW_TEST"
STAGE_UPLOADING = "UPLOADING"
STAGE_ACTIVATING = "ACTIVATING"
STAGE_TRIAL = "TRIAL"
STAGE_CONFIRMED = "CONFIRMED"
STAGE_ROLLING_BACK = "ROLLING_BACK"
STAGE_ROLLED_BACK = "ROLLED_BACK"
STAGE_REJECTED = "REJECTED"

ALL_STAGES = (STAGE_STAGED, STAGE_SHADOW_TEST, STAGE_UPLOADING, STAGE_ACTIVATING,
              STAGE_TRIAL, STAGE_CONFIRMED, STAGE_ROLLING_BACK, STAGE_ROLLED_BACK, STAGE_REJECTED)

CHUNK_SIZE = 256
DEFAULT_TRIAL_WINDOW_S = 10.0
DEFAULT_UPLOAD_RETRIES = 3


@runtime_checkable
class NodeTransport(Protocol):
    """传输抽象：仿真实现见 :class:`cloud.transport_sim.SimulatedTransport`。

    真机实现应由串口桥（ESP32 网关）封装：``send_to_node`` 发一帧并等一帧响应，
    ``query_telemetry`` 从最近收到的 ``MSG_TELEMETRY`` 返回解析后的 dict。
    """

    is_simulated: bool

    def send_to_node(self, node: int, msg_type: int, payload: bytes,
                     timeout_s: float = 3.0) -> tuple[bool, bytes]:
        """node=1(A)/2(B)；返回 (成功, 响应 payload)。"""
        ...

    def query_telemetry(self, node: int, timeout_s: float = 2.0) -> dict | None:
        ...


class SerialBridgeTransport:
    """真机串口桥适配器：把 root 的 bridge 客户端（鸭子类型）包装成 ``NodeTransport``。

    ``bridge_client`` 需要提供以下任一接口：
    * ``send_to_node(node:int, msg_type:int, payload:bytes, timeout_s:float) -> (bool, bytes)``
    * 或 ``request(node, msg_type, payload, timeout_s) -> (bool, bytes)``
    * 或 ``send(node, msg_type, payload)`` + ``read_response(timeout_s)``

    ``query_telemetry`` 若 bridge 提供了 ``query_telemetry`` 就直接转调；
    否则由本类用 ``MSG_TELEMETRY`` 请求 + ``parse_telemetry_payload`` 解析。
    """

    is_simulated = False
    mode_label_zh = "真机桥接模式"

    def __init__(self, bridge_client: Any, *, hmac_key: bytes | None = None):
        self.bridge = bridge_client
        self.hmac_key = hmac_key
        # Ensure the ESP32 bridge's STM32 link baud matches STM32 app UART (115200).
        try:
            if hasattr(bridge_client, "request"):
                bridge_client.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD,
                                      struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)
        except Exception:
            pass

    def send_to_node(self, node: int, msg_type: int, payload: bytes,
                     timeout_s: float = 3.0) -> tuple[bool, bytes]:
        bridge = self.bridge
        if hasattr(bridge, "send_to_node"):
            return bridge.send_to_node(int(node), int(msg_type), payload, timeout_s)
        if hasattr(bridge, "request"):
            return bridge.request(int(node), int(msg_type), payload, timeout_s)
        if hasattr(bridge, "send") and hasattr(bridge, "read_response"):
            bridge.send(int(node), int(msg_type), payload)
            return bridge.read_response(timeout_s)
        raise TypeError("bridge_client 未提供 send_to_node/request/send+read_response 任一接口")

    def upload_package_native(self, node: int, pkg_bytes: bytes) -> dict | None:
        """Use bridge's native non-blocking chunked script uploader if available.

        Real STM32 firmware ACKs storage once per complete package (MSG_PKG_STORED),
        not per intermediate chunk, so the generic per-chunk ACK loop does not fit
        the real link. Returns None when the bridge lacks native upload support.
        """
        bridge = self.bridge
        if hasattr(bridge, "upload_script_package"):
            try:
                res = bridge.upload_script_package(pkg_bytes, int(node))
            except Exception as exc:
                return {"ok": False, "reason_zh": f"板端拒绝存储或上传异常：{exc}"}
            ok = bool(res.get("ok"))
            reason = (f"已存入槽 {res.get('slot')}，seq={res.get('seq')}，耗时 {res.get('upload_ms')} ms"
                      if ok else f"节点存储/上传失败：{res}")
            return {"ok": ok, "reason_zh": reason, "detail": res}
        return None

    def query_telemetry(self, node: int, timeout_s: float = 2.0) -> dict | None:
        bridge = self.bridge
        if hasattr(bridge, "query_telemetry"):
            return bridge.query_telemetry(int(node), timeout_s)
        ok, payload = self.send_to_node(int(node), C.MSG_TELEMETRY, b"", timeout_s)
        if not ok or not payload:
            return None
        return parse_telemetry_payload(payload)


class BoardAwareSeqAllocator:
    """Wrap a VersionRegistry sequence allocator so emitted monotonic_seq values are
    strictly above the target board's current max_seq (anti-replay rule SS_ERR_SEQ_STALE).
    """

    def __init__(self, registry: Any, transport: Any, node: int):
        self.registry = registry
        self.transport = transport
        self.node = int(node)
        self._board_max_seq = 0
        self._queried = False
        self._lock = threading.Lock()

    def query_board_max_seq(self) -> int:
        b = self.transport.bridge if hasattr(self.transport, "bridge") else self.transport
        if hasattr(b, "query_pkg_info"):
            info = b.query_pkg_info(self.node, timeout_s=2.0)
            if info is not None:
                self._board_max_seq = max(self._board_max_seq, int(info.get("max_seq", 0)))
                self._queried = True
        return self._board_max_seq

    def next(self, name: str = "monotonic_seq") -> int:
        with self._lock:
            if not self._queried:
                self.query_board_max_seq()
            if hasattr(self.registry, "ensure_seq_floor"):
                self.registry.ensure_seq_floor(self._board_max_seq)
            seq = int(self.registry.allocate_seq())
            while seq <= self._board_max_seq:
                seq = int(self.registry.allocate_seq())
            return seq

    def __call__(self) -> int:
        return self.next()


def parse_telemetry_payload(payload: bytes) -> dict | None:
    """解析 ``MSG_TELEMETRY`` payload（64B）。"""
    if not payload or len(payload) < C.TELEMETRY_STRUCT.size:
        return None
    values = C.TELEMETRY_STRUCT.unpack(payload[: C.TELEMETRY_STRUCT.size])
    return {name: values[idx] for idx, (name, _fmt) in enumerate(C.TELEMETRY_FIELDS)}


class DeploymentManager:
    """灰度发布状态机。线程安全（API 后台任务与前端按钮可能并发触发）。"""

    def __init__(self, registry: VersionRegistry | None, transport: NodeTransport, *,
                 on_event: Callable[[dict], None] | None = None,
                 time_scale: float | None = None, poll_interval_s: float = 0.02,
                 upload_retries: int = DEFAULT_UPLOAD_RETRIES,
                 chunk_size: int = CHUNK_SIZE,
                 hmac_key: bytes | None = None,
                 node_timeout_s: float = 3.0):
        self.registry = registry
        self.transport = transport
        self.on_event = on_event
        self.time_scale = float(time_scale if time_scale is not None
                                else getattr(transport, "time_scale", 1.0) or 1.0)
        self.time_scale = max(1e-6, self.time_scale)
        self.poll_interval_s = max(0.001, float(poll_interval_s))
        self.upload_retries = max(1, int(upload_retries))
        self.chunk_size = max(16, min(int(chunk_size), CHUNK_SIZE))
        self.hmac_key = hmac_key
        self.node_timeout_s = float(node_timeout_s)
        self._lock = threading.RLock()
        self.events: list[dict] = []
        self.history: list[dict] = []

    # -------------------------------------------------------------- 事件推送
    def _emit(self, event_type: str, node: int | None = None, stage: str | None = None,
              **fields: Any) -> dict:
        event = {
            "ts": time.time(),
            "type": event_type,
            "node": node,
            "stage": stage,
            "simulated": bool(getattr(self.transport, "is_simulated", True)),
        }
        event.update({k: redact(v) if isinstance(v, str) else v for k, v in fields.items()})
        self.events.append(event)
        if len(self.events) > 500:
            del self.events[:200]
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                pass
        return event

    def _virtual_now(self) -> float:
        return time.monotonic()

    def _virtual_elapsed(self, since: float) -> float:
        return (time.monotonic() - since) * self.time_scale

    def _real_wait_for(self, virtual_wait_s: float) -> float:
        return max(0.0, float(virtual_wait_s)) / self.time_scale

    # -------------------------------------------------------------- 包上传
    def upload_package(self, node: int, pkg_bytes: bytes) -> dict:
        """分片上传（≤256B/片）；失败自动从 0 重试，最多 ``upload_retries`` 次。"""
        if len(pkg_bytes) > C.PKG_MAX_TOTAL:
            return {"ok": False, "reason_zh": f"包过大：{len(pkg_bytes)} > {C.PKG_MAX_TOTAL}"}
        attempts = []
        use_native = hasattr(self.transport, "upload_package_native")
        for attempt in range(1, self.upload_retries + 1):
            if use_native:
                nat = self.transport.upload_package_native(node, pkg_bytes)
                if nat is not None:
                    ok, reason = bool(nat.get("ok")), str(nat.get("reason_zh", ""))
                    attempts.append({"attempt": attempt, "ok": ok, "reason_zh": reason})
                    self._emit("upload_attempt", node, STAGE_UPLOADING, attempt=attempt, ok=ok,
                               reason_zh=reason, bytes=len(pkg_bytes))
                    if ok:
                        return {"ok": True, "attempts": attempts,
                                "chunks": (len(pkg_bytes) + self.chunk_size - 1) // self.chunk_size}
                    continue
            ok, reason = self._upload_once(node, pkg_bytes)
            attempts.append({"attempt": attempt, "ok": ok, "reason_zh": reason})
            self._emit("upload_attempt", node, STAGE_UPLOADING, attempt=attempt, ok=ok,
                       reason_zh=reason, bytes=len(pkg_bytes))
            if ok:
                return {"ok": True, "attempts": attempts, "chunks": (len(pkg_bytes) + self.chunk_size - 1) // self.chunk_size}
        return {"ok": False, "attempts": attempts,
                "reason_zh": f"上传失败（已重试 {self.upload_retries} 次）：{attempts[-1]['reason_zh'] if attempts else ''}"}

    def _upload_once(self, node: int, pkg_bytes: bytes) -> tuple[bool, str]:
        total = len(pkg_bytes)
        offset = 0
        while offset < total:
            data = pkg_bytes[offset: offset + self.chunk_size]
            payload = struct.pack("<HH", total, offset) + data
            ok, resp = self.transport.send_to_node(node, C.MSG_PKG_CHUNK, payload, self.node_timeout_s)
            if not ok:
                return False, f"分片 offset={offset} 无响应"
            if resp and len(resp) >= 8 and int.from_bytes(resp[:1], "little") != 0 and \
                    _looks_like_stored(resp):
                # MSG_PKG_STORED 形式的失败 (<BBIH)
                err = struct.unpack("<BBIH", resp[:8])[3]
                return False, f"节点拒收（err={err}）"
            if resp and len(resp) >= 4 and not _looks_like_stored(resp):
                ack_type, _ack_seq, status = struct.unpack("<BHB", resp[:4])
                if ack_type in (C.MSG_NACK,) or status != C.ST_OK:
                    return False, f"分片 offset={offset} 被拒（status={status}）"
            offset += len(data)
        # 最后一片的响应应是 MSG_PKG_STORED
        if resp and len(resp) >= 8 and _looks_like_stored(resp):
            status, slot, seq, err = struct.unpack("<BBIH", resp[:8])
            if status == 0:
                return True, f"已存入槽 {slot}，seq={seq}"
            return False, f"节点存储失败（err={err}）"
        return True, "分片发送完成（未收到 STORED，按成功处理）"

    # -------------------------------------------------------------- 影子验证
    def shadow_check(self, node: int, pkg_bytes: bytes) -> dict:
        """可选影子验证：先传到另一节点做影子试跑（不改变其 active_seq）。"""
        shadow_node = 2 if int(node) == 1 else 1
        upload = self.upload_package(shadow_node, pkg_bytes)
        if not upload.get("ok"):
            return {"ok": False, "available": True, "reason_zh": "影子节点上传失败：" + upload.get("reason_zh", "")}
        header = unpack_pkg_header(pkg_bytes[:64])
        seq = int(header["monotonic_seq"])
        is_real = (not getattr(self.transport, "is_simulated", True))
        # Baseline active_seq on shadow node before enabling shadow instance
        tel_pre = self.transport.query_telemetry(shadow_node, timeout_s=2.0) if hasattr(self.transport, "query_telemetry") else None
        base_active = int(tel_pre.get("active_seq", 0)) if tel_pre else None
        ok, resp = self.transport.send_to_node(shadow_node, C.MSG_PKG_SHADOW,
                                               struct.pack("<I", seq), self.node_timeout_s)
        if not ok:
            return {"ok": False, "available": True, "reason_zh": "影子试跑无响应"}
        if resp and len(resp) >= 4:
            ack_type, _seq, status = struct.unpack("<BHB", resp[:4])
            if status != C.ST_OK or ack_type == C.MSG_NACK:
                return {"ok": False, "available": True, "reason_zh": f"影子试跑失败（status={status}）",
                        "shadow_node": shadow_node}

        # Observe shadow execution over a real trial window on the shadow node, then switch it off
        shadow_samples = []
        shadow_valid_cnt = 0
        active_changed = False
        if is_real and hasattr(self.transport, "query_telemetry"):
            t_end = time.monotonic() + 1.6
            last_u = int(tel_pre.get("uptime_ms", 0)) if tel_pre else 0
            while time.monotonic() < t_end:
                tel = self.transport.query_telemetry(shadow_node, timeout_s=1.0)
                if tel is not None and int(tel.get("uptime_ms", 0)) > last_u:
                    last_u = int(tel.get("uptime_ms", 0))
                    if base_active is not None and int(tel.get("active_seq", 0)) != base_active:
                        active_changed = True
                    # TELEM_FLAG_SHADOW_VALID = 0x0002
                    if int(tel.get("flags", 0)) & 0x0002:
                        shadow_valid_cnt += 1
                    shadow_samples.append(int(tel.get("out_servo1_cdeg", 0)))
            # Switch shadow mode back off cleanly (1-byte payload [0]) to restore normal running
            try:
                self.transport.send_to_node(shadow_node, C.MSG_PKG_SHADOW, bytes([0]), self.node_timeout_s)
            except Exception:
                pass
            ok_all = (shadow_valid_cnt >= 2 and not active_changed)
            return {
                "ok": ok_all, "available": True, "shadow_node": shadow_node, "seq": seq,
                "simulated": False,
                "shadow_valid_samples": shadow_valid_cnt,
                "total_observed_samples": len(shadow_samples),
                "shadow_out_servo1_samples": shadow_samples[:8],
                "active_seq_unchanged_on_shadow_node": not active_changed,
                "reason_zh": (f"候选包已在协同节点 {shadow_node} 影子 VM 上利用输入快照独立运行 1.6s（有效采样 {shadow_valid_cnt} 次），"
                              f"未改变其 active_seq 与物理输出，试跑完成后已退出影子模式")
                if ok_all else f"影子试跑未满足有效采样要求（有效 {shadow_valid_cnt} 次，active_seq 变动={active_changed}）",
            }

        return {"ok": True, "available": True, "shadow_node": shadow_node, "seq": seq}

    # -------------------------------------------------------------- 主流程
    def deploy_package(self, node: int, pkg_bytes: bytes, meta_dict: dict | None = None,
                       mode: str = "auto_trial", trial_window_s: float = DEFAULT_TRIAL_WINDOW_S,
                       shadow_check: bool = False) -> dict:
        """把已签名包灰度下发到节点，返回结构化结果（含每阶段耗时与原因）。"""
        meta_dict = dict(meta_dict or {})
        started = time.perf_counter()
        result: dict[str, Any] = {
            "ok": False, "node": int(node), "mode": mode, "simulated": bool(
                getattr(self.transport, "is_simulated", True)),
            "stage": STAGE_STAGED, "events": [], "meta": meta_dict,
        }
        with self._lock:
            # ---- 0) 本地验签（篡改包直接拒绝） ----
            ok, info = verify_package(pkg_bytes, key=self.hmac_key, expected_target=int(node))
            if not ok or not isinstance(info, dict):
                self._emit("deployment_rejected", int(node), STAGE_REJECTED, reason_zh=str(info))
                result.update(stage=STAGE_REJECTED, ok=False,
                              reason_zh=f"包验签失败，拒绝下发：{info}")
                self.history.append(result)
                return result
            seq = int(info["monotonic_seq"])
            result.update(seq=seq, size_bytes=len(pkg_bytes), parent_seq=int(info.get("parent_seq", 0)))
            version_id = meta_dict.get("version_id")
            deployment_id = self._record_deployment(version_id, int(node), STAGE_STAGED,
                                                    {"seq": seq, "mode": mode})
            self._emit("deployment_stage", int(node), STAGE_STAGED, seq=seq,
                       version_id=version_id, size_bytes=len(pkg_bytes),
                       reason_zh=f"包已就绪：seq={seq}, {len(pkg_bytes)} 字节")
            if self.registry is not None and version_id:
                self.registry.update_version_status(int(version_id), STATUS_TRIAL,
                                                    {"deploy_stage": STAGE_STAGED})

            # ---- 1) 可选影子验证 ----
            if shadow_check:
                self._stage(deployment_id, int(node), STAGE_SHADOW_TEST, {"seq": seq})
                shadow = self.shadow_check(int(node), pkg_bytes)
                result["shadow"] = shadow
                self._emit("shadow_check", int(node), STAGE_SHADOW_TEST, ok=shadow.get("ok"),
                           reason_zh=shadow.get("reason_zh", ""))
                if not shadow.get("ok") and shadow.get("available", True):
                    result.update(stage=STAGE_ROLLED_BACK, ok=False,
                                  reason_zh="影子验证未通过：" + shadow.get("reason_zh", ""))
                    self._record_failure(version_id, int(node), result)
                    return result

            # ---- 2) 上传 ----
            self._stage(deployment_id, int(node), STAGE_UPLOADING, {"seq": seq})
            upload = self.upload_package(int(node), pkg_bytes)
            result["upload"] = upload
            if not upload.get("ok"):
                result.update(stage=STAGE_ROLLED_BACK, ok=False,
                              reason_zh="上传失败：" + upload.get("reason_zh", ""))
                self._record_failure(version_id, int(node), result)
                return result

            # ---- 3) 激活 ----
            self._stage(deployment_id, int(node), STAGE_ACTIVATING, {"seq": seq})
            # Capture baseline AFTER upload, immediately before MSG_PKG_ACTIVATE so
            # frames emitted during the upload are never mistaken for post-activation state.
            baseline = self._safe_telemetry(int(node))
            ok_act, resp = self.transport.send_to_node(int(node), C.MSG_PKG_ACTIVATE,
                                                       struct.pack("<I", seq), self.node_timeout_s)
            activate_ok = ok_act and _ack_ok(resp)
            if not activate_ok:
                self._emit("activate_failed", int(node), STAGE_ACTIVATING, seq=seq,
                           reason_zh="激活被拒或无响应")
                self._rollback(int(node), seq, reason=0x21, detail={"reason_zh": "激活失败"})
                result.update(stage=STAGE_ROLLED_BACK, ok=False, reason_zh="激活失败，已回滚")
                self._record_failure(version_id, int(node), result)
                return result
            self._emit("activate_ok", int(node), STAGE_ACTIVATING, seq=seq,
                       reason_zh=f"节点已切到 seq={seq}，进入试运行")

            # ---- 4) 试运行窗口 ----
            self._stage(deployment_id, int(node), STAGE_TRIAL,
                        {"seq": seq, "window_s": trial_window_s})
            if self.registry is not None and version_id:
                self.registry.update_version_status(int(version_id), STATUS_TRIAL,
                                                    {"deploy_stage": STAGE_TRIAL})
            trial = self._run_trial(int(node), seq, baseline, trial_window_s)
            result["trial"] = trial
            if not trial.get("ok"):
                self._rollback(int(node), seq, reason=trial.get("reason_code", 0x22),
                               detail={"reason_zh": trial.get("reason_zh", "")})
                result.update(stage=STAGE_ROLLED_BACK, ok=False,
                              reason_zh="试运行失败，已自动回滚：" + trial.get("reason_zh", ""))
                self._record_failure(version_id, int(node), result)
                return result

            # ---- 5) 确认 ----
            ok_conf, resp_conf = self.transport.send_to_node(
                int(node), C.MSG_PKG_CONFIRM, struct.pack("<I", seq), self.node_timeout_s)
            if not (ok_conf and _ack_ok(resp_conf)):
                self._rollback(int(node), seq, reason=0x23,
                               detail={"reason_zh": "确认写入失败"})
                result.update(stage=STAGE_ROLLED_BACK, ok=False,
                              reason_zh="试运行通过但确认写入失败，已回滚")
                self._record_failure(version_id, int(node), result)
                return result

            self._stage(deployment_id, int(node), STAGE_CONFIRMED, {"seq": seq})
            if self.registry is not None and version_id:
                self.registry.update_version_status(
                    int(version_id), STATUS_CONFIRMED,
                    {"deploy_stage": STAGE_CONFIRMED, "confirmed_seq": seq,
                     "trial_ms": trial.get("elapsed_ms")})
            self._emit("deployment_confirmed", int(node), STAGE_CONFIRMED, seq=seq,
                       version_id=version_id, reason_zh=f"seq={seq} 试运行通过并已确认")
            result.update(stage=STAGE_CONFIRMED, ok=True, version_id=version_id,
                          reason_zh=f"下发成功并确认：seq={seq}（试运行 {trial.get('elapsed_ms', 0):.0f} ms）")
            result["elapsed_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
            self.history.append(result)
            return result

    def _run_trial(self, node: int, seq: int, baseline: dict | None,
                   trial_window_s: float) -> dict:
        """轮询遥测：active_seq 必须是新序号、故障/回滚计数不得增长、心跳不得丢失。"""
        t0 = self._virtual_now()
        baseline_faults = int((baseline or {}).get("vm_fault_cnt", (baseline or {}).get("fault_cnt", 0)) or 0)
        baseline_rollbacks = int((baseline or {}).get("rollback_cnt", 0) or 0)
        samples = 0
        missed = 0
        deadline_real = t0 + self._real_wait_for(trial_window_s)
        last_tel: dict | None = None
        last_uptime = int((baseline or {}).get("uptime_ms", 0) or 0)
        seen_target = False
        grace_until = t0 + self._real_wait_for(min(1.0, trial_window_s * 0.5))
        while True:
            tel = self._safe_telemetry(node)
            samples += 1
            if tel is None:
                missed += 1
                if missed >= 5:
                    return {"ok": False, "reason_zh": "试运行期间连续 5 次无心跳/遥测",
                            "reason_code": 0x24, "elapsed_ms": round(self._virtual_elapsed(t0) * 1000, 2)}
            else:
                missed = 0
                tel_uptime = int(tel.get("uptime_ms", 0) or 0)
                if baseline is not None and tel_uptime <= last_uptime:
                    if time.monotonic() < deadline_real:
                        time.sleep(0.03)
                        continue
                last_uptime = max(last_uptime, tel_uptime)
                last_tel = tel
                active_now = int(tel.get("active_seq", 0) or 0)
                if active_now == int(seq):
                    seen_target = True
                if active_now != int(seq):
                    if not seen_target and time.monotonic() < grace_until:
                        # Still within switch propagation window before first observation
                        if time.monotonic() >= deadline_real:
                            break
                        time.sleep(0.03)
                        continue
                    return {"ok": False,
                            "reason_zh": f"节点已不在运行新版本（active_seq={tel.get('active_seq')}，期望 {seq}），"
                                         f"疑似板端自动回滚",
                            "reason_code": 0x25,
                            "elapsed_ms": round(self._virtual_elapsed(t0) * 1000, 2)}
                faults = int(tel.get("vm_fault_cnt", tel.get("fault_cnt", 0)) or 0)
                rollbacks = int(tel.get("rollback_cnt", 0) or 0)
                if faults > baseline_faults:
                    return {"ok": False,
                            "reason_zh": f"试运行期间发生 VM/安全故障：fault_cnt {baseline_faults}→{faults}"
                                         f"（last_err={tel.get('last_err')}）",
                            "reason_code": 0x26,
                            "elapsed_ms": round(self._virtual_elapsed(t0) * 1000, 2)}
                if rollbacks > baseline_rollbacks:
                    return {"ok": False,
                            "reason_zh": f"试运行期间板端发生回滚：rollback_cnt {baseline_rollbacks}→{rollbacks}",
                            "reason_code": 0x27,
                            "elapsed_ms": round(self._virtual_elapsed(t0) * 1000, 2)}
            if time.monotonic() >= deadline_real:
                break
            time.sleep(min(self.poll_interval_s, max(0.0, deadline_real - time.monotonic())))
        return {
            "ok": True,
            "elapsed_ms": round(self._virtual_elapsed(t0) * 1000.0, 2),
            "samples": samples,
            "last_telemetry": last_tel,
            "reason_zh": f"试运行 {trial_window_s:g}s 虚拟窗口内无故障、序号稳定",
        }

    # -------------------------------------------------------------- 回滚
    def rollback_node(self, node: int, target_version_id: int | None = None,
                      *, trial_window_s: float = 2.0) -> dict:
        """回滚。

        * 给了 ``target_version_id``：从版本库取历史 body **重新签名发行更高序号**的新包再下发
          （RFC 9124：回滚功能不降低序号）；
        * 没给：直接发 ``MSG_PKG_ROLLBACK`` 让节点本地切回上一已确认槽，并同步 registry 状态。
        """
        with self._lock:
            started = time.perf_counter()
            if target_version_id is not None:
                if self.registry is None:
                    return {"ok": False, "reason_zh": "没有版本库，无法重建回滚包"}
                try:
                    new_vid, pkg = self.registry.build_rollback_package(int(node), int(target_version_id),
                                                                        key=self.hmac_key)
                except Exception as exc:
                    return {"ok": False, "reason_zh": f"重建回滚包失败：{redact(str(exc))[:200]}"}
                header = unpack_pkg_header(pkg[:64])
                self._emit("rollback_reissue", int(node), STAGE_ROLLING_BACK,
                           new_seq=int(header["monotonic_seq"]),
                           parent_seq=int(header["parent_seq"]),
                           reason_zh=f"为回滚重新发行 seq={header['monotonic_seq']}"
                                     f"（parent={header['parent_seq']}）")
                deploy = self.deploy_package(
                    int(node), pkg,
                    {"version_id": new_vid, "rollback_of": int(target_version_id),
                     "reason_zh": "回滚重发"},
                    mode="rollback_reissue", trial_window_s=trial_window_s, shadow_check=False)
                deploy.update({
                    "rollback": True,
                    "reissue_version_id": new_vid,
                    "new_seq": int(header["monotonic_seq"]),
                    "parent_seq": int(header["parent_seq"]),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                })
                if self.registry is not None:
                    self.registry.add_deployment(new_vid, int(node), STAGE_ROLLED_BACK,
                                                 {"deploy": deploy.get("stage"),
                                                  "target_version_id": int(target_version_id)})
                return deploy

            # 本地槽回滚
            self._emit("rollback_requested", int(node), STAGE_ROLLING_BACK,
                       reason_zh="请求节点本地回滚到上一已确认槽")
            ok, resp = self.transport.send_to_node(int(node), C.MSG_PKG_ROLLBACK,
                                                   struct.pack("<I", 1), self.node_timeout_s)
            ack_ok = ok and _ack_ok(resp)
            tel = self._safe_telemetry(int(node))
            active = int((tel or {}).get("active_seq", 0) or 0)
            confirmed = int((tel or {}).get("confirmed_seq", 0) or 0)
            # registry 同步：把最近一个 trial 版本标记 rolled_back
            rolled = []
            if self.registry is not None:
                latest = self.registry.latest_any(int(node))
                if latest and latest.get("status") in (STATUS_TRIAL, STATUS_CONFIRMED) and \
                        int(latest.get("monotonic_seq", 0)) != confirmed:
                    self.registry.update_version_status(
                        int(latest["id"]), STATUS_ROLLED_BACK,
                        {"rollback_reason": "manual_node_rollback", "confirmed_seq": confirmed})
                    rolled.append(int(latest["id"]))
                self.registry.add_deployment(None, int(node), STAGE_ROLLED_BACK,
                                             {"reason": "manual_node_rollback",
                                              "active_seq": active, "confirmed_seq": confirmed})
            self._emit("rollback_done", int(node), STAGE_ROLLED_BACK, reason_zh=(
                f"节点已切回已确认槽 seq={confirmed}（active_seq={active}）"), ok=ack_ok)
            return {
                "ok": bool(ack_ok), "rollback": True, "stage": STAGE_ROLLED_BACK,
                "node": int(node), "active_seq": active, "confirmed_seq": confirmed,
                "rolled_back_version_ids": rolled,
                "reason_zh": f"节点本地回滚完成：当前运行 seq={active}（已确认 {confirmed}）"
                             if ack_ok else "回滚命令无响应",
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
            }

    def redeploy_version(self, version_id: int, *, trial_window_s: float = DEFAULT_TRIAL_WINDOW_S) -> dict:
        """【下发此版本】：总是以**新序号**重新封装后下发（历史逻辑复用，序号不回退）。"""
        if self.registry is None:
            return {"ok": False, "reason_zh": "没有版本库，无法重发版本"}
        version = self.registry.get_version(int(version_id))
        if not version:
            return {"ok": False, "reason_zh": f"版本不存在：{version_id}"}
        return self.rollback_node(int(version["node"]), target_version_id=int(version_id),
                                  trial_window_s=trial_window_s)

    def approve_version(self, version_id: int, **kwargs) -> dict:
        if self.registry is None:
            return {"ok": False, "reason_zh": "没有版本库，无法审批下发"}
        version = self.registry.get_version(int(version_id))
        if not version:
            return {"ok": False, "reason_zh": f"版本不存在：{version_id}"}
        if not version.get("package"):
            return {"ok": False, "reason_zh": "该版本没有签名包（C 变体或已损坏），无法下发"}
        return self.deploy_package(int(version["node"]), version["package"],
                                   {"version_id": int(version_id),
                                    "instruction": (version.get("instruction") or "")[:120]},
                                   **kwargs)

    def reject_version(self, version_id: int, reason: str = "") -> dict:
        if self.registry is None:
            return {"ok": False, "reason_zh": "没有版本库"}
        ok = self.registry.update_version_status(int(version_id), "rejected",
                                                 {"reject_reason": reason or "人工拒绝"})
        self._emit("version_rejected", None, None, version_id=int(version_id),
                   reason_zh=reason or "人工拒绝")
        return {"ok": bool(ok), "version_id": int(version_id), "reason_zh": reason or "人工拒绝"}

    # -------------------------------------------------------------- 内部工具
    def _safe_telemetry(self, node: int) -> dict | None:
        try:
            return self.transport.query_telemetry(int(node), timeout_s=1.0)
        except Exception:
            return None

    def _stage(self, deployment_id: int | None, node: int, stage: str, detail: dict) -> None:
        if self.registry is not None and deployment_id is not None:
            try:
                self.registry.update_deployment(int(deployment_id), stage, detail)
            except Exception:
                pass
        self._emit("deployment_stage", node, stage, **detail)

    def _rollback(self, node: int, seq: int, *, reason: int, detail: dict) -> None:
        self._emit("rollback_start", node, STAGE_ROLLING_BACK, seq=seq,
                   reason_zh=detail.get("reason_zh", ""))
        try:
            ok, resp = self.transport.send_to_node(node, C.MSG_PKG_ROLLBACK,
                                                   struct.pack("<I", int(reason) & 0xFFFFFFFF),
                                                   self.node_timeout_s)
        except Exception:
            ok = False
        self._emit("rollback_done", node, STAGE_ROLLED_BACK, seq=seq, ok=bool(ok),
                   reason_zh=f"已发送回滚命令（节点应答 {bool(ok)}）")

    def _record_deployment(self, version_id: Any, node: int, stage: str, detail: dict) -> int | None:
        if self.registry is None:
            return None
        try:
            return self.registry.add_deployment(
                int(version_id) if version_id is not None else None, node, stage, detail)
        except Exception:
            return None

    def _record_failure(self, version_id: Any, node: int, result: dict) -> None:
        result["elapsed_ms"] = result.get("elapsed_ms") or 0
        if self.registry is not None and version_id:
            try:
                self.registry.update_version_status(
                    int(version_id), STATUS_ROLLED_BACK,
                    {"deploy_stage": result.get("stage"), "reason_zh": result.get("reason_zh", "")})
            except Exception:
                pass
        self.history.append(result)

    # -------------------------------------------------------------- 健康检查
    def health(self) -> dict:
        nodes = {}
        for node in (1, 2):
            tel = self._safe_telemetry(node)
            nodes[str(node)] = {
                "online": tel is not None,
                "active_seq": (tel or {}).get("active_seq"),
                "confirmed_seq": (tel or {}).get("confirmed_seq"),
                "fault_cnt": (tel or {}).get("fault_cnt"),
                "state": (tel or {}).get("state_name"),
            }
        return {
            "transport_mode": "simulated" if getattr(self.transport, "is_simulated", True) else "hardware",
            "mode_label_zh": getattr(self.transport, "mode_label_zh", "未知模式"),
            "time_scale": self.time_scale,
            "nodes": nodes,
        }


# ---------------------------------------------------------------------------
# 安全攻防演示（供 Web 控制台一键调用）
# ---------------------------------------------------------------------------

def _probe_raw_store_on_board(bridge: Any, pkg: bytes, node: int) -> dict:
    """Single-shot chunked store probe without retries (never activates the package).

    Returns explicit board status from MSG_PKG_STORED; caller can also verify max_seq unchanged.
    """
    import queue as _queue
    waddr = C.ADDR_STM32_A if int(node) == 1 else C.ADDR_STM32_B
    max_seq_pre = None
    try:
        pi = bridge.query_pkg_info(int(node), timeout_s=2.0)
        if pi:
            max_seq_pre = pi.get("max_seq")
    except Exception:
        pass
    with bridge._req_lock:
        keep = []
        while True:
            try:
                f0 = bridge.rx_queue.get_nowait()
            except Exception:
                break
            if not (f0.src == waddr and f0.msg_type == C.MSG_PKG_STORED):
                keep.append(f0)
        for f0 in keep:
            bridge.rx_queue.put(f0)
        chunk_size = 256
        n_chunks = (len(pkg) + chunk_size - 1) // chunk_size
        last_seq = 0
        for i in range(n_chunks):
            ch = pkg[i * chunk_size: (i + 1) * chunk_size]
            s = bridge._next_seq()
            last_seq = s
            bridge._send_raw_locked(waddr, C.MSG_PKG_CHUNK, struct.pack("<HH", len(pkg), i * chunk_size) + ch, s)
            time.sleep(0.02)
        deadline = time.time() + 3.0
        stored_info: dict[str, Any] | None = None
        while time.time() < deadline and stored_info is None:
            try:
                f = bridge.rx_queue.get(timeout=0.1)
            except _queue.Empty:
                continue
            if f.src == waddr and f.msg_type == C.MSG_PKG_STORED and len(f.payload) >= 8:
                st_b, slot_b, seq_u32, err_u16 = struct.unpack("<BBIH", f.payload[:8])
                if st_b != 0 and f.seq != last_seq and seq_u32 != int(unpack_pkg_header(pkg[:C.PKG_HDR_SIZE])["monotonic_seq"]):
                    bridge.rx_queue.put(f)
                    continue
                stored_info = {"ok": st_b == 0, "status_byte": st_b, "slot": slot_b, "seq": seq_u32, "err_code": err_u16}
    max_seq_post = None
    try:
        pi2 = bridge.query_pkg_info(int(node), timeout_s=2.0)
        if pi2:
            max_seq_post = pi2.get("max_seq")
    except Exception:
        pass
    return {
        **(stored_info or {"ok": False, "status_byte": -1, "err_code": -1, "timeout": True}),
        "max_seq_before": max_seq_pre, "max_seq_after": max_seq_post,
        "board_max_seq_unchanged": (max_seq_pre is not None and max_seq_post == max_seq_pre),
    }


def run_attack_demo(kind: str, *, registry: VersionRegistry | None, transport: NodeTransport,
                    node: int = 1, hmac_key: bytes | None = None) -> dict:
    """执行一种攻击演示并返回拦截结果。``kind ∈ tamper|replay|malicious_loop|stale_sensor``。"""
    started = time.perf_counter()
    kind = (kind or "").strip().lower()
    manager = DeploymentManager(registry, transport, hmac_key=hmac_key)
    base: dict[str, Any] = {"kind": kind, "node": int(node), "blocked": False, "stage": None}

    if kind == "tamper":
        if registry is None:
            return {**base, "reason_zh": "没有版本库，无法取包做篡改演示"}
        versions = registry.list_versions(node=int(node), limit=1)
        if not versions:
            return {**base, "reason_zh": "版本库为空，请先生成一个版本再演示"}
        full = registry.get_version(int(versions[0]["id"]))
        pkg = bytearray(full.get("package") or b"")
        if len(pkg) < C.PKG_HDR_SIZE + C.PKG_HMAC_SIZE + 1:
            return {**base, "reason_zh": "包太小，无法做篡改演示"}
        tampered = bytes(pkg[:64] + bytes([pkg[64] ^ 0xFF]) + pkg[65:])  # 改 body 首字节
        ok, info = verify_package(tampered, key=hmac_key)
        local_blocked = not ok
        upload = manager.upload_package(int(node), tampered) if not local_blocked else None
        hw_probe = None
        # In real-hardware mode, also send the tampered package raw to the physical STM32 slot
        # (store-only, never activated) and capture the on-board rejection status.
        if not getattr(transport, "is_simulated", True) and hasattr(transport, "bridge"):
            try:
                hw_probe = _probe_raw_store_on_board(transport.bridge, bytes(tampered), int(node))
            except Exception as exc:
                hw_probe = {"error": str(exc)[:200]}
            hw_rejected = bool(hw_probe and (not hw_probe.get("ok", True)) and hw_probe.get("board_max_seq_unchanged", True))
        else:
            hw_rejected = None
        result = {
            **base,
            "blocked": (local_blocked and (hw_rejected is not False)),
            "stage": "HMAC_VERIFY+ON_BOARD_STORE_REJECT" if hw_probe else "HMAC_VERIFY",
            "reason_zh": (
                f"篡改包被双重拦截：①本地 HMAC-SHA256 验签拒绝（{info}）；"
                f"②真机直传探针亦被 STM32 拒收（{hw_probe}）"
                if hw_probe and local_blocked and hw_rejected
                else (f"篡改包被本地 HMAC-SHA256 验签拦截（{info}）" if local_blocked
                      else "篡改未被拦截（异常！）")),
            "simulated": bool(getattr(transport, "is_simulated", True)),
            "detail": {"verify_result": str(info), "upload": upload, "on_board_raw_store": hw_probe},
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }
        manager._emit("attack_demo", int(node), None, kind=kind, blocked=local_blocked,
                      reason_zh=result["reason_zh"])
        return result

    if kind == "replay":
        if registry is None:
            return {**base, "reason_zh": "没有版本库，无法取历史包做重放演示"}
        versions = registry.list_versions(node=int(node), limit=50)
        if len(versions) < 1:
            return {**base, "reason_zh": "版本库为空，请先生成版本再演示"}
        is_real = (not getattr(transport, "is_simulated", True))
        if is_real:
            # Construct an authentic historical low-sequence replay vector (attacker replays an
            # old captured version with monotonic_seq=1) signed with valid HMAC so static signature
            # passes and ONLY the board's persistent anti-replay max_seq check can reject it.
            # Note: re-sending a package whose seq is still in a Flash slot is a legitimate
            # idempotent retransmission (not a replay escape) and is intentionally avoided here.
            body_src = None
            for vrow in sorted(versions, key=lambda r: int(r.get("monotonic_seq") or 0)):
                vf = registry.get_version(int(vrow["id"])) or {}
                if vf.get("package"):
                    body_src = vf["package"]
                    break
            if not body_src:
                return {**base, "reason_zh": "历史包缺失，无法构造重放演示"}
            try:
                from wire.package import build_and_sign_package
                old_hdr = unpack_pkg_header(body_src[:64])
                body_bytes = body_src[64: 64 + int(old_hdr["body_len"])]
                old_pkg, _info = build_and_sign_package(
                    body_bytes, monotonic_seq=1,
                    caps_read=int(old_hdr["caps_read"]), caps_write=int(old_hdr["caps_write"]),
                    max_steps_per_tick=int(old_hdr["max_steps_per_tick"]),
                    target_node=int(node), period_code=int(old_hdr["period_code"]),
                    parent_seq=int(old_hdr.get("parent_seq", 0) or 0),
                    key=hmac_key,
                )
            except Exception as exc:
                # Fallback to an old library package if build_and_sign_package signature differs
                old_pkg = body_src
        else:
            # Simulated transport: pick the oldest version in the registry (oldest monotonic_seq)
            old = registry.get_version(int(min(versions, key=lambda r: int(r.get("monotonic_seq") or 0))["id"]))
            old_pkg = old.get("package") or b""
            if not old_pkg:
                return {**base, "reason_zh": "历史版本没有签名包"}
        header = unpack_pkg_header(old_pkg[:C.PKG_HDR_SIZE])
        pi_before = None
        if not getattr(transport, "is_simulated", True) and hasattr(transport, "bridge"):
            try:
                pi_before = transport.bridge.query_pkg_info(int(node), timeout_s=2.0)
            except Exception:
                pi_before = None
        try:
            upload = manager.upload_package(int(node), old_pkg)
        except Exception as exc:
            upload = {"ok": False, "reason_zh": f"上传被拒异常：{exc}"}
        blocked = not upload.get("ok")
        max_seq_still = None
        if pi_before is not None and hasattr(transport, "bridge"):
            try:
                pi_after = transport.bridge.query_pkg_info(int(node), timeout_s=2.0)
                if pi_after is not None:
                    max_seq_still = (int(pi_after.get("max_seq", 0)) == int(pi_before.get("max_seq", 0)))
            except Exception:
                pass
        result = {
            **base, "blocked": blocked, "stage": "PKG_REPLAY",
            "simulated": bool(getattr(transport, "is_simulated", True)),
            "reason_zh": (f"旧序号包（seq={header['monotonic_seq']}）被节点拒收，重放攻击拦截成功"
                          if blocked else "旧序号包被接受了（异常！）"),
            "detail": {"old_seq": int(header["monotonic_seq"]),
                       "board_max_seq_before": pi_before.get("max_seq") if pi_before else None,
                       "max_seq_unchanged_after_replay": max_seq_still,
                       "node_max_seq": (manager._safe_telemetry(int(node)) or {}).get("max_seq"),
                       "upload": upload},
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }
        manager._emit("attack_demo", int(node), None, kind=kind, blocked=blocked,
                      reason_zh=result["reason_zh"])
        return result

    if kind == "malicious_loop":
        is_real_hw = (not getattr(transport, "is_simulated", True))
        # VM 层没有编译器时无法现造死循环字节码，这里用"注入 VM 故障"复现同一条防线：
        # 未确认版本在试运行发生 VM 故障（ret>=100）→ 板端立即自动回滚 + 记 fault_event。
        if not is_real_hw:
            if registry is None:
                return {**base, "reason_zh": "没有版本库，无法演示自动回滚"}
            versions = registry.list_versions(node=int(node), limit=1)
            if not versions:
                return {**base, "reason_zh": "版本库为空，请先生成版本"}
            try:
                new_vid, pkg = registry.build_rollback_package(int(node), int(versions[0]["id"]),
                                                               key=hmac_key)
            except Exception as exc:
                return {**base, "reason_zh": f"重建演示包失败：{redact(str(exc))[:200]}"}
            seq = int(unpack_pkg_header(pkg[:64])["monotonic_seq"])
            if hasattr(transport, "inject_fault"):
                transport.inject_fault(seq, mode="vm_fault", after_s=0.02)  # type: ignore[attr-defined]
            deploy = manager.deploy_package(
                int(node), pkg,
                {"version_id": new_vid, "attack": "malicious_loop"},
                trial_window_s=1.0)
            result = {
                **base,
                "blocked": deploy.get("stage") == STAGE_ROLLED_BACK,
                "stage": deploy.get("stage"),
                "simulated": True,
                "reason_zh": ("试运行检测到 VM 故障（超步预算/死循环）→ 板端自动回滚到上一已确认版本"
                              if deploy.get("stage") == STAGE_ROLLED_BACK
                              else "未触发自动回滚（请检查 VM/故障注入可用性）"),
                "detail": {
                    "injected_vm_fault_seq": seq,
                    "deploy_stage": deploy.get("stage"),
                    "trial": deploy.get("trial"),
                    "note_zh": "仿真模式使用故障注入复现 VM 异常回滚防线",
                },
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
            }
            manager._emit("attack_demo", int(node), None, kind=kind, blocked=result["blocked"],
                          reason_zh=result["reason_zh"])
            return result

        # Real-hardware path: compile a genuine SLIR program that passes static validation
        # and signature verification, then divides by runtime zero (pitch()-pitch()==0) on tick 1.
        # No simulator fault hook needed; on-board control_task detects VM fault and rolls back trial.
        try:
            from compiler import api as _capi
            from wire.package import build_and_sign_package
            seq = int(time.time()) % 100_000_000
            pi = transport.bridge.query_pkg_info(int(node), timeout_s=2.0) if hasattr(transport, "bridge") else None
            if pi is not None:
                seq = max(seq, int(pi.get("max_seq", 0)) + 7)
            fault_slir = (
                f"task demo_div0\nperiod 20 ms\nvar z = 1\nvar q = 10\n"
                f"set z = pitch() - pitch()\nset q = 100 / z\nwrite servo1(40.0)\n"
            )
            comp = _capi.compile_slir(fault_slir, target_node=int(node), period_ms=20, monotonic_seq=seq)
            pkg = comp.pkg
            seq = int(unpack_pkg_header(pkg[:64])["monotonic_seq"])
        except Exception as exc:
            return {**base, "reason_zh": f"编译真实除零演示脚本失败：{redact(str(exc))[:200]}"}
        deploy = manager.deploy_package(int(node), pkg, {"attack": "malicious_loop_div0", "tag": "div0_demo"},
                                        mode="auto_trial", trial_window_s=2.5)
        tel_now = manager._safe_telemetry(int(node)) or {}
        result = {
            **base,
            "blocked": deploy.get("stage") == STAGE_ROLLED_BACK,
            "stage": deploy.get("stage"),
            "simulated": False,
            "reason_zh": ("真机 SLIR 除零脚本通过编译与静态验证入库，试运行中被板端 VM 当场判故障并自动回滚到已确认版本"
                          if deploy.get("stage") == STAGE_ROLLED_BACK
                          else f"真机试运行返回阶段 {deploy.get('stage')}：{deploy.get('reason_zh')}"),
            "detail": {
                "fault_slir": fault_slir,
                "deploy_stage": deploy.get("stage"),
                "trial": deploy.get("trial"),
                "vm_fault_cnt_after": tel_now.get("vm_fault_cnt"),
                "active_seq_after": tel_now.get("active_seq"),
                "confirmed_seq_after": tel_now.get("confirmed_seq"),
                "note_zh": "真实硬件路径：不使用模拟注入，直接编译运行期除零 SLIR 实测板端自治回滚",
            },
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }
        manager._emit("attack_demo", int(node), None, kind=kind, blocked=result["blocked"],
                      reason_zh=result["reason_zh"])
        return result

    if kind == "stale_sensor":
        # 传感器失联：Safety Kernel 强制舵机回中位 9000、alarm>=2、红灯闪。
        is_real = (not getattr(transport, "is_simulated", True))
        if is_real and hasattr(transport, "bridge"):
            # Real on-board test-mode probe: inject healthy pitch 45 deg (script writes 50 deg),
            # then set MPU stale flag (or clear MPU_OK) and verify Safety Kernel pulls back to 90 deg.
            bc = transport.bridge
            samples = []
            home = C.SAFETY_SERVO_HOME_CDEG
            healthy_s = []
            try:
                bc.send_to_node(int(node), C.MSG_TEST_MODE, bytes([1]), timeout_s=2.0)
                for i in range(4):
                    pl_ok = struct.pack("<IIiiiiiI", 100 + i, 1000 + i * 20, 4500, 0, 980, 0, 0, C.IN_FLAG_MPU_OK)
                    bc.send_to_node(int(node), C.MSG_TEST_INPUT, pl_ok, timeout_s=1.5)
                    time.sleep(0.45)
                    t1 = bc.query_telemetry(int(node), timeout_s=1.2)
                    healthy_s.append(int((t1 or {}).get("out_servo1_cdeg", 0)))

                    # Same dangerous pitch but MPU stale/invalid flag set
                    flags_bad = C.IN_FLAG_MPU_STALE if (i % 2 == 0) else 0
                    pl_bad = struct.pack("<IIiiiiiI", 200 + i, 2000 + i * 20, 4500, 0, 980, 0, 0, flags_bad)
                    bc.send_to_node(int(node), C.MSG_TEST_INPUT, pl_bad, timeout_s=1.5)
                    time.sleep(0.6)
                    t2 = bc.query_telemetry(int(node), timeout_s=1.2)
                    samples.append(int((t2 or {}).get("out_servo1_cdeg", -1)))
            finally:
                try:
                    bc.send_to_node(int(node), C.MSG_TEST_MODE, bytes([0]), timeout_s=2.0)
                    pi = bc.query_pkg_info(int(node), timeout_s=2.0)
                    if pi and int(pi.get("active_seq") or 0) and int(pi.get("active_seq") or 0) != int(pi.get("confirmed_seq") or 0):
                        # Restore last confirmed script if test mode left another active
                        bc.send_to_node(int(node), C.MSG_PKG_ACTIVATE, struct.pack("<I", int(pi.get("confirmed_seq"))), timeout_s=2.0)
                except Exception:
                    pass
            blocked = (len(samples) == 4 and all(abs(v - home) <= 300 for v in samples))
            result = {
                **base, "blocked": blocked, "stage": "ON_BOARD_SAFETY_INTERLOCK",
                "simulated": False,
                "reason_zh": (f"真板测试模式注入：MPU 失联/陈旧标志置位后 Safety Kernel 全部强制回中位 {home}"
                              f"（实测 {samples}，对照健康倾角输出 {healthy_s}）"
                              if blocked else f"真板失联保护观测值 {samples} 未全部回到中位 {home}"),
                "detail": {"home_cdeg": home, "healthy_servo_samples": healthy_s,
                           "stale_servo_samples": samples},
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
            }
            manager._emit("attack_demo", int(node), None, kind=kind, blocked=blocked, reason_zh=result["reason_zh"])
            return result
        if registry is None:
            return {**base, "reason_zh": "没有版本库，无法取当前逻辑做失联演示"}
        versions = registry.list_versions(node=int(node), limit=1)
        if not versions:
            return {**base, "reason_zh": "版本库为空"}
        full = registry.get_version(int(versions[0]["id"]))
        body = full.get("body") or b""
        frames = vm_bridge.build_generic_stimulus(6, seed=3)
        for frame in frames:
            frame["flags"] = C.IN_FLAG_MPU_OK | C.IN_FLAG_MPU_STALE  # MPU_STALE 置位
        outs: list[dict] = []
        vm_error = ""
        if body and vm_bridge.available():
            try:
                outs = vm_bridge.run_trace(body, frames,
                                           caps_read=int(full.get("caps_read", 0) or 0),
                                           caps_write=int(full.get("caps_write", 0) or 0),
                                           max_steps=int(unpack_pkg_header(
                                               (full.get("package") or b"\x00" * 64)[:64])["max_steps_per_tick"])
                                           if full.get("package") else 200)
            except Exception as exc:
                vm_error = redact(str(exc))[:200]
        home = C.SAFETY_SERVO_HOME_CDEG
        servo_vals = [int(o.get("safe_servo1_cdeg", -1)) for o in outs]
        blocked = bool(servo_vals) and all(abs(v - home) <= 300 for v in servo_vals)
        result = {
            **base, "blocked": blocked, "stage": "SAFETY_INTERLOCK",
            "reason_zh": (
                f"MPU 失联标志置位后 Safety Kernel 强制舵机回中位 {home}（观测 {servo_vals[:4]}）"
                if blocked else
                (f"仿真 VM 不可用（{vm_error or '未就绪'}），无法在线复现；真机由 Safety Kernel 强制回中"
                 if not outs else
                 f"观测到舵机值 {servo_vals[:4]}，未全部回到中位 {home}，请检查安全内核实装")),
            "detail": {"home_cdeg": home, "servo_samples": servo_vals[:8],
                       "vm_error": vm_error, "frames": len(frames)},
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }
        manager._emit("attack_demo", int(node), None, kind=kind, blocked=blocked,
                      reason_zh=result["reason_zh"])
        return result

    return {**base, "reason_zh": f"未知攻击演示类型：{kind}（支持 tamper/replay/malicious_loop/stale_sensor）",
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2)}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _looks_like_stored(resp: bytes) -> bool:
    """MSG_PKG_STORED payload 是 8B '<BBIH'；ACK 是 4B。"""
    return len(resp) >= 8


def _ack_ok(resp: bytes | None) -> bool:
    if not resp:
        return False
    if len(resp) >= 8:
        return int.from_bytes(resp[:1], "little") == 0
    if len(resp) >= 4:
        _ack_type, _seq, status = struct.unpack("<BHB", resp[:4])
        return status == C.ST_OK
    return False
