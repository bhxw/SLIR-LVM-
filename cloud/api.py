"""TrustLogic 云端 REST / WebSocket 服务（FastAPI，惰性导入）。

设计约定：
* :func:`create_app` 在**没有 FastAPI 的环境里也能 import 本模块**（fastapi 只在函数内导入），
  这样标准库单测可以先跑非 Web 部分；
* 未注入真机桥时默认使用 :class:`cloud.transport_sim.SimulatedTransport`，并在
  ``/api/v1/health`` 与前端顶部徽标里**明确标注「仿真模式」**，绝不把仿真冒充真机；
* ``set_transport(app, transport, bridge_client=None)`` 供 root 引入真实串口桥 transport；
* 所有下发给前端的字段都经过脱敏，前端只看到模型名/端点/费用，看不到 API Key。
"""
from __future__ import annotations

# Expose WebSocket / WebSocketDisconnect in module globals so PEP 563 string
# annotations on endpoints resolve as WebSocket connection params, not query params.
from starlette.websockets import WebSocket, WebSocketDisconnect

import asyncio
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from cloud import pipeline, vm_bridge, voice
from cloud.deploy import (DeploymentManager, STAGE_ROLLED_BACK, run_attack_demo)
from cloud.env_utils import redact
from cloud.llm import default_provider, provider_status, resolve_model
from cloud.registry import VersionRegistry
from cloud.transport_sim import SimulatedTransport

STATIC_DIR = Path(__file__).resolve().parent / "static"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
METRICS_DIR = PROJECT_ROOT / "artifacts" / "metrics"
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "trustlogic_versions.db"

SERVICE_NAME = "TrustLogic 云端编排服务"
SERVICE_VERSION = "1.0.0"


# ---------------------------------------------------------------------------
# 广播中心（线程安全 → asyncio 事件循环）
# ---------------------------------------------------------------------------

class BroadcastHub:
    """收集任意线程的事件，投递到 asyncio 事件循环并广播给所有 WebSocket 客户端。"""

    def __init__(self) -> None:
        self._clients: set = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: list[dict] = []
        self._queue_lock = threading.Lock()
        self.events: list[dict] = []

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    def queue(self) -> list[dict]:
        with self._queue_lock:
            out = list(self._queue)
            self._queue.clear()
            return out

    def pending(self) -> int:
        with self._queue_lock:
            return len(self._queue)

    def add(self, websocket: Any) -> None:
        with self._lock:
            self._clients.add(websocket)

    def remove(self, websocket: Any) -> None:
        with self._lock:
            self._clients.discard(websocket)

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def record(self, event: dict) -> None:
        self.events.append(event)
        if len(self.events) > 300:
            del self.events[:100]

    def broadcast(self, event: dict) -> None:
        """线程安全入口：任意线程可调；事件先入队，再由事件循环里的泵任务发出。"""
        safe = _json_safe(event)
        self.record(safe)
        with self._queue_lock:
            self._queue.append(safe)
            if len(self._queue) > 2000:
                del self._queue[:1000]
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._pump_once)
            except RuntimeError:
                pass

    def _pump_once(self) -> None:
        """在事件循环线程里执行：把队列投递给所有客户端。"""
        for event in self.queue():
            self._send_now(event)

    def _send_now(self, event: dict) -> None:
        with self._lock:
            clients = list(self._clients)
        if not clients:
            return
        text = json.dumps(event, ensure_ascii=False)
        for client in clients:
            try:
                asyncio.ensure_future(client.send_text(text))
            except Exception:
                self.remove(client)


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return str(value)


# ---------------------------------------------------------------------------
# 服务状态容器
# ---------------------------------------------------------------------------

class ServiceState:
    def __init__(self, registry: VersionRegistry, transport: Any,
                 bridge_client: Any = None) -> None:
        self.registry = registry
        self.transport = transport
        self.bridge_client = bridge_client
        self.hub = BroadcastHub()
        self.manager = DeploymentManager(registry, transport, on_event=self._on_deploy_event)
        self.jobs: dict[str, dict] = {}
        self.jobs_lock = threading.RLock()
        self.telemetry_cache: dict[str, dict] = {}
        self.started_at = time.time()
        self.poller_stop = threading.Event()
        self.poller_thread: threading.Thread | None = None

    # ---- 事件 ----
    def _on_deploy_event(self, event: dict) -> None:
        payload = dict(event)
        payload["type"] = "deployment_event"
        self.hub.broadcast(payload)

    def set_transport(self, transport: Any, bridge_client: Any = None) -> None:
        """热替换传输层（仿真 ↔ 真机桥）。"""
        self.transport = transport
        self.bridge_client = bridge_client
        self.manager = DeploymentManager(self.registry, transport,
                                         on_event=self._on_deploy_event)
        self.hub.broadcast({"type": "transport_changed",
                            "mode": "simulated" if getattr(transport, "is_simulated", True) else "hardware",
                            "label": getattr(transport, "mode_label_zh", "")})

    # ---- jobs ----
    def new_job(self, kind: str, params: dict) -> dict:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "job_id": job_id, "kind": kind, "status": "queued",
            "created_at": time.time(), "updated_at": time.time(),
            "params": _json_safe(params), "events": [], "progress": [],
            "result": None, "error": None,
        }
        with self.jobs_lock:
            self.jobs[job_id] = job
        return job

    def update_job(self, job_id: str, **fields: Any) -> dict | None:
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            job.update(fields)
            job["updated_at"] = time.time()
            snapshot = dict(job)
        self.hub.broadcast({"type": "job_update", "job": _job_view(snapshot)})
        return snapshot

    def append_job_event(self, job_id: str, stage: str, message: str, **extra: Any) -> None:
        event = {"ts": time.time(), "stage": stage, "message": redact(message)}
        event.update({k: _json_safe(v) for k, v in extra.items()})
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            job["events"].append(event)
            job["progress"].append({"stage": stage, "message": redact(message), "ts": event["ts"]})
            job["updated_at"] = event["ts"]
        self.hub.broadcast({"type": "job_progress", "job_id": job_id, "event": event})

    def list_jobs(self, limit: int = 30) -> list[dict]:
        with self.jobs_lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j["created_at"], reverse=True)
            return [_job_view(j) for j in jobs[:limit]]

    def get_job(self, job_id: str) -> dict | None:
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            return _job_view(job) if job else None

    # ---- 遥测 ----
    def poll_telemetry(self) -> dict:
        cache: dict[str, dict] = {}
        for node in (1, 2):
            try:
                tel = self.transport.query_telemetry(node, timeout_s=1.0)
            except Exception:
                tel = None
            if tel is not None:
                tel = _json_safe(tel)
                tel["online"] = True
            else:
                tel = {"node": node, "online": False, "mode": "simulated"
                       if getattr(self.transport, "is_simulated", True) else "hardware"}
            cache[str(node)] = tel
        self.telemetry_cache = cache
        return cache

    def start_poller(self, interval_s: float = 1.0) -> None:
        if self.poller_thread is not None:
            return

        def loop() -> None:
            while not self.poller_stop.is_set():
                try:
                    telemetry = self.poll_telemetry()
                    self.hub.broadcast({"type": "telemetry", "ts": time.time(),
                                        "nodes": telemetry})
                except Exception:
                    pass
                self.poller_stop.wait(interval_s)

        self.poller_thread = threading.Thread(target=loop, name="telemetry-poller", daemon=True)
        self.poller_thread.start()

    def stop_poller(self) -> None:
        self.poller_stop.set()

    def health(self) -> dict:
        nodes = self.telemetry_cache or self.poll_telemetry()
        bridge_connected = bool(self.bridge_client is not None)
        deps = pipeline.dependencies_status()
        return {
            "ok": True,
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "uptime_s": round(time.time() - self.started_at, 1),
            "mode": "hardware" if not getattr(self.transport, "is_simulated", True) else "simulated",
            "mode_label_zh": getattr(self.transport, "mode_label_zh",
                                     "真机桥接模式" if bridge_connected else "仿真模式"),
            "bridge_connected": bridge_connected,
            "simulated": bool(getattr(self.transport, "is_simulated", True)),
            "models": provider_status(),
            "dependencies": deps,
            "vm": vm_bridge.info(),
            "registry": self.registry.stats(),
            "nodes": {
                str(n): {"online": bool((nodes.get(str(n)) or {}).get("online")),
                         "active_seq": (nodes.get(str(n)) or {}).get("active_seq"),
                         "confirmed_seq": (nodes.get(str(n)) or {}).get("confirmed_seq"),
                         "fault_cnt": (nodes.get(str(n)) or {}).get("fault_cnt"),
                         "state": (nodes.get(str(n)) or {}).get("state_name")}
                for n in (1, 2)
            },
            "ws_clients": self.hub.client_count(),
            "time_scale": getattr(self.transport, "time_scale", 1.0),
            "timestamp": time.time(),
        }


def _job_view(job: dict) -> dict:
    return {
        "job_id": job["job_id"], "kind": job.get("kind"), "status": job.get("status"),
        "created_at": job.get("created_at"), "updated_at": job.get("updated_at"),
        "params": job.get("params"), "progress": job.get("progress", [])[-40:],
        "result": _job_result_view(job.get("result")),
        "error": job.get("error"),
    }


def _job_result_view(result: Any) -> Any:
    """job 结果里去掉大字段（package hex 等），只保留前端需要的摘要。"""
    if not isinstance(result, dict):
        return result
    view = {k: v for k, v in result.items() if k not in ("attempts",)}
    view["attempts"] = [
        {k: v for k, v in (a or {}).items()
         if k in ("attempt", "schema_ok", "sim_ok", "semantic_ok", "tokens_in", "tokens_out",
                  "latency_ms", "cost_usd", "cost_cny", "monotonic_seq", "version_id",
                  "summary_zh", "errors", "sim_reason_zh", "feedback_zh")}
        for a in (result.get("attempts") or [])
    ]
    view.pop("package_hex", None)
    return _json_safe(view)


# ---------------------------------------------------------------------------
# App 工厂
# ---------------------------------------------------------------------------

def create_app(*, registry: VersionRegistry | None = None, transport: Any = None,
               bridge_client: Any = None, db_path: str | Path | None = None,
               start_poller: bool = True):
    """创建 FastAPI 应用。**FastAPI 缺失时抛 ImportError**（调用方据此降级）。"""
    from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    registry = registry or VersionRegistry(db_path or DEFAULT_DB_PATH)
    transport = transport or SimulatedTransport(time_scale=1.0)
    state = ServiceState(registry, transport, bridge_client)

    app = FastAPI(title=SERVICE_NAME, version=SERVICE_VERSION)
    app.state.service = state
    app.state.broadcast_hub = state.hub

    # ---------------- 生命周期 ----------------
    @app.on_event("startup")
    async def _on_startup() -> None:
        state.hub.bind_loop(asyncio.get_running_loop())
        if start_poller:
            state.start_poller()
        state.hub.broadcast({"type": "service_started", "mode": state.health()["mode"],
                             "mode_label_zh": state.health()["mode_label_zh"]})

    @app.on_event("shutdown")
    async def _on_shutdown() -> None:
        state.stop_poller()

    # ---------------- 页面 ----------------
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        index_file = STATIC_DIR / "index.html"
        if not index_file.is_file():
            return JSONResponse({"error": "前端文件缺失", "expected": str(index_file)}, status_code=500)
        return FileResponse(str(index_file), headers={"Cache-Control": "no-cache"})

    @app.get("/favicon.ico")
    async def favicon():
        icon = STATIC_DIR / "favicon.svg"
        if icon.is_file():
            return FileResponse(str(icon), media_type="image/svg+xml")
        return JSONResponse({}, status_code=204)

    # ---------------- 健康/配置 ----------------
    @app.get("/api/v1/health")
    async def health():
        return state.health()

    @app.get("/api/v1/config")
    async def config():
        from cloud.llm import load_model_config, price_table
        return {
            "models": provider_status(),
            "model_config": load_model_config(),
            "prices": price_table(),
            "dependencies": pipeline.dependencies_status(),
            "mode": "hardware" if not getattr(state.transport, "is_simulated", True) else "simulated",
        }

    # ---------------- 生成 ----------------
    @app.post("/api/v1/scenes/generate")
    async def scenes_generate(payload: dict = Body(...)):
        instruction = str(payload.get("instruction") or "").strip()
        if not instruction:
            raise HTTPException(status_code=400, detail="instruction 不能为空")
        level = str(payload.get("level") or "L3").upper()
        target_node = int(payload.get("target_node") or 1)
        provider = str(payload.get("provider") or default_provider())
        strategy = str(payload.get("strategy") or "S3").upper()
        auto_deploy = bool(payload.get("auto_deploy"))
        mode = str(payload.get("mode") or "auto_trial")
        params = {
            "instruction": instruction, "level": level, "target_node": target_node,
            "provider": provider, "model": payload.get("model"),
            "strategy": strategy, "auto_deploy": auto_deploy, "mode": mode,
            "period_ms": int(payload.get("period_ms") or 50),
            "max_repairs": int(payload.get("max_repairs") if payload.get("max_repairs") is not None else 2),
            "simulate_check": bool(payload.get("simulate_check", True)),
            "trial_window_s": float(payload.get("trial_window_s") or 10.0),
        }
        job = state.new_job("scene_generate", params)
        state.update_job(job["job_id"], status="running",
                         started_at=time.time())
        thread = threading.Thread(target=_run_scene_job, args=(state, job["job_id"], params),
                                  name=f"job-{job['job_id']}", daemon=True)
        thread.start()
        return {"job_id": job["job_id"], "status": "running", "params": _json_safe(params)}

    @app.get("/api/v1/jobs/{job_id}")
    async def job_detail(job_id: str):
        job = state.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"job 不存在：{job_id}")
        return job

    @app.get("/api/v1/jobs")
    async def job_list(limit: int = 30):
        return {"jobs": state.list_jobs(limit=max(1, min(int(limit), 100)))}

    # ---------------- 版本库 ----------------
    @app.get("/api/v1/versions")
    async def versions(node: int | None = None, limit: int = 50):
        return {
            "versions": state.registry.list_versions(node=node, limit=max(1, min(int(limit), 200))),
            "stats": state.registry.stats(),
        }

    @app.get("/api/v1/versions/{vid}")
    async def version_detail(vid: int):
        version = state.registry.get_version(int(vid))
        if version is None:
            raise HTTPException(status_code=404, detail=f"版本不存在：{vid}")
        return _version_view(version)

    @app.get("/api/v1/versions/{vid}/disasm")
    async def version_disasm(vid: int):
        version = state.registry.get_version(int(vid))
        if version is None:
            raise HTTPException(status_code=404, detail=f"版本不存在：{vid}")
        body = version.get("body") or b""
        text = ""
        try:
            from compiler.api import disassemble
            if body:
                text = disassemble(body)
        except Exception as exc:
            text = f"反汇编不可用：{redact(str(exc))[:200]}"
        return {"version_id": int(vid), "disasm": text}

    @app.post("/api/v1/versions/{vid}/approve")
    async def version_approve(vid: int, payload: dict = Body(default={})):
        result = state.manager.approve_version(int(vid),
                                              trial_window_s=float((payload or {}).get("trial_window_s") or 10.0))
        state.hub.broadcast({"type": "version_approved", "version_id": int(vid),
                             "ok": bool(result.get("ok")), "stage": result.get("stage"),
                             "reason_zh": result.get("reason_zh")})
        return result

    @app.post("/api/v1/versions/{vid}/reject")
    async def version_reject(vid: int, payload: dict = Body(default={})):
        result = state.manager.reject_version(int(vid), str((payload or {}).get("reason") or ""))
        return result

    @app.post("/api/v1/versions/{vid}/redeploy")
    async def version_redeploy(vid: int, payload: dict = Body(default={})):
        result = state.manager.redeploy_version(
            int(vid), trial_window_s=float((payload or {}).get("trial_window_s") or 10.0))
        return result

    # ---------------- 节点回滚 ----------------
    @app.post("/api/v1/nodes/{node}/rollback")
    async def node_rollback(node: int, payload: dict = Body(default={})):
        if node not in (1, 2):
            raise HTTPException(status_code=400, detail="node 只能是 1(A) 或 2(B)")
        target = (payload or {}).get("target_version_id")
        target_id = int(target) if target is not None else None
        result = state.manager.rollback_node(node, target_version_id=target_id)
        state.hub.broadcast({"type": "node_rollback", "node": node, "result": _json_safe(result)})
        return result

    # ---------------- 遥测 ----------------
    @app.get("/api/v1/telemetry")
    async def telemetry():
        ur: dict = {}
        bc = state.bridge_client
        if bc is not None:
            try:
                if hasattr(bc, "user_reports") and isinstance(bc.user_reports, dict):
                    ur = {str(k): v for k, v in bc.user_reports.items()}
            except Exception:
                ur = {}
        return {"ts": time.time(), "nodes": state.poll_telemetry(), "user_reports": ur,
                "mode": "hardware" if not getattr(state.transport, "is_simulated", True) else "simulated",
                "history": list(state.hub.events[-20:])}

    @app.get("/api/v1/user-reports")
    async def user_reports():
        bc = state.bridge_client
        ur = {}
        if bc is not None and isinstance(getattr(bc, "user_reports", None), dict):
            ur = {str(k): v for k, v in bc.user_reports.items()}
        return {"ts": time.time(), "user_reports": ur}

    # ---------------- 指标中心 ----------------
    @app.get("/api/v1/metrics")
    async def metrics():
        return {"files": _read_metrics_files(), "dir": str(METRICS_DIR)}

    # ---------------- 语音链路 ----------------
    @app.post("/api/v1/test/audio")
    async def test_audio(payload: dict = Body(...)):
        wav_path = str(payload.get("wav_path") or "").strip()
        if not wav_path:
            raise HTTPException(status_code=400, detail="wav_path 不能为空")
        asr = voice.transcribe_wav(wav_path)
        if not asr.get("ok"):
            return {"ok": False, "asr": asr, "reason_zh": asr.get("reason_zh", "ASR 失败")}
        instruction = asr.get("text") or ""
        params = {
            "instruction": instruction,
            "level": str(payload.get("level") or "L3").upper(),
            "target_node": int(payload.get("target_node") or 1),
            "provider": str(payload.get("provider") or default_provider()),
            "auto_deploy": bool(payload.get("auto_deploy")),
            "mode": str(payload.get("mode") or "auto_trial"),
        }
        job = state.new_job("audio_scene", params)
        state.update_job(job["job_id"], status="running")
        thread = threading.Thread(target=_run_scene_job, args=(state, job["job_id"], params),
                                  name=f"job-{job['job_id']}", daemon=True)
        thread.start()
        return {"ok": True, "asr": asr, "instruction": instruction, "job_id": job["job_id"]}

    # ---------------- 安全攻防演示 ----------------
    @app.post("/api/v1/safety/attack_demo")
    async def safety_attack_demo(payload: dict = Body(...)):
        kind = str(payload.get("kind") or "").strip().lower()
        if kind not in ("tamper", "replay", "malicious_loop", "stale_sensor"):
            raise HTTPException(status_code=400,
                                detail="kind 只支持 tamper/replay/malicious_loop/stale_sensor")
        node = int(payload.get("node") or 1)
        result = run_attack_demo(kind, registry=state.registry, transport=state.transport,
                                 node=node, hmac_key=state.manager.hmac_key)
        state.hub.broadcast({"type": "attack_demo", "kind": kind, "node": node,
                             "blocked": result.get("blocked"),
                             "reason_zh": result.get("reason_zh")})
        return result

    # ---------------- WebSocket ----------------
    @app.websocket("/ws/hub")
    async def ws_hub(websocket: WebSocket):
        await websocket.accept()
        state.hub.bind_loop(asyncio.get_running_loop())
        state.hub.add(websocket)
        try:
            await websocket.send_text(json.dumps({
                "type": "hello", "service": SERVICE_NAME,
                "mode": "hardware" if not getattr(state.transport, "is_simulated", True) else "simulated",
                "mode_label_zh": getattr(state.transport, "mode_label_zh", "仿真模式"),
                "ts": time.time(),
            }, ensure_ascii=False))
            while True:
                msg = await websocket.receive_text()
                try:
                    data = json.loads(msg)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("type") == "ping":
                    await websocket.send_text(json.dumps({"type": "pong", "ts": time.time()}))
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            state.hub.remove(websocket)

    # xiaozhi-esp32 compatible WebSocket endpoints (device arrival ready; default safe non-deploy mode)
    from cloud.xiaozhi_ws import make_xiaozhi_bridge_from_env
    xz_bridge = make_xiaozhi_bridge_from_env()
    state.xiaozhi_bridge = xz_bridge
    app.state.xiaozhi_bridge = xz_bridge

    @app.websocket("/ws/xiaozhi")
    async def ws_xiaozhi_main(websocket: WebSocket):
        await websocket.app.state.xiaozhi_bridge.handle_websocket(websocket)

    @app.websocket("/xiaozhi/v1/")
    async def ws_xiaozhi_alias(websocket: WebSocket):
        await websocket.app.state.xiaozhi_bridge.handle_websocket(websocket)

    @app.get("/api/v1/events")
    async def events(limit: int = 100):
        return {"events": state.hub.events[-max(1, min(int(limit), 300)):]}

    global _LAST_APP
    _LAST_APP = app
    return app


# ---------------------------------------------------------------------------
# 后台任务：生成（+ 可选自动下发）
# ---------------------------------------------------------------------------

def _run_scene_job(state: ServiceState, job_id: str, params: dict) -> None:
    started = time.time()
    instruction = params.get("instruction", "")
    level = str(params.get("level") or "L3").upper()
    node = int(params.get("target_node") or 1)
    try:
        state.append_job_event(job_id, "PROMPT", "构造 Prompt（S2/S3 策略 + 防泄漏检查）")
        if level in ("L0", "L1"):
            from cloud import c_variants
            state.append_job_event(job_id, "GENERATE", f"生成 {level} C 代码（走 C 编译烧录链路）")
            result = c_variants.generate_c_variant(
                instruction, level=level, node=node,
                provider=params.get("provider") or default_provider(),
                period_ms=int(params.get("period_ms") or 50),
                max_repairs=int(params.get("max_repairs") or 2),
                registry=state.registry, link=True)
        else:
            state.append_job_event(job_id, "GENERATE", "调用 LLM 生成受限 SLIR 并闭环修复")
            result = pipeline.generate_scene(
                instruction, target_node=node, level=level,
                provider=params.get("provider") or default_provider(),
                model=params.get("model"),
                strategy=params.get("strategy") or "S3",
                period_ms=int(params.get("period_ms") or 50),
                registry=state.registry,
                max_repairs=int(params.get("max_repairs") if params.get("max_repairs") is not None else 2),
                simulate_check=bool(params.get("simulate_check", True)),
            )
        state.append_job_event(job_id, "GENERATED",
                               f"编译成功={result.get('success_compile')} "
                               f"尝试次数={result.get('total_attempts')}",
                               success_compile=result.get("success_compile"))
        deploy_result = None
        if params.get("auto_deploy") and result.get("package_b64"):
            state.append_job_event(job_id, "DEPLOY", "自动下发并进入试运行窗口")
            import base64
            pkg = base64.b64decode(result["package_b64"])
            version_id = (result.get("attempts") or [{}])[-1].get("version_id")
            deploy_result = state.manager.deploy_package(
                node, pkg,
                {"version_id": version_id, "level": level,
                 "instruction": instruction[:160],
                 "summary_zh": result.get("summary_zh", "")},
                mode=params.get("mode") or "auto_trial",
                trial_window_s=float(params.get("trial_window_s") or 10.0))
            result["deploy"] = _json_safe(deploy_result)
        if params.get("speak_feedback"):
            try:
                from cloud.voice import run_voice_feedback_tts
                vfb = run_voice_feedback_tts(result, deploy_result)
                result["voice_feedback"] = _json_safe(vfb)
                state.append_job_event(job_id, "TTS_FEEDBACK",
                                       "PC 扬声器播报：" + str(vfb.get("text", "")),
                                       ok=vfb.get("ok"))
            except Exception as exc:
                result["voice_feedback"] = {"ok": False, "reason_zh": redact(str(exc))[:200]}
        status = "completed" if result.get("success_compile") else "failed"
        if deploy_result is not None and not deploy_result.get("ok"):
            status = "failed"
        state.update_job(job_id, status=status, result=result,
                         elapsed_ms=round((time.time() - started) * 1000.0, 1))
        state.hub.broadcast({"type": "job_done", "job_id": job_id, "status": status})
    except Exception as exc:
        error = redact(str(exc))[:1000]
        state.append_job_event(job_id, "ERROR", error)
        state.update_job(job_id, status="failed", error=error,
                         elapsed_ms=round((time.time() - started) * 1000.0, 1))
        state.hub.broadcast({"type": "job_done", "job_id": job_id, "status": "failed",
                             "error": error})


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _version_view(version: dict) -> dict:
    """把版本详情转成前端友好结构（package 只给长度/摘要 + disasm）。"""
    body = version.get("body") or b""
    package = version.get("package") or b""
    disasm = ""
    slir = version.get("slir_text") or ""
    try:
        if body and version.get("level") in ("L2", "L3"):
            from compiler.api import disassemble
            disasm = disassemble(body)
    except Exception:
        disasm = ""
    summary = (version.get("metrics") or {}).get("summary_zh", "") if isinstance(
        version.get("metrics"), dict) else ""
    return {
        "id": version.get("id"),
        "node": version.get("node"),
        "monotonic_seq": version.get("monotonic_seq"),
        "parent_seq": version.get("parent_seq"),
        "semver": version.get("semver"),
        "level": version.get("level"),
        "provider": version.get("provider"),
        "model": version.get("model"),
        "instruction": version.get("instruction"),
        "slir_text": slir,
        "summary_zh": summary or _slir_summary_fallback(slir),
        "disasm": disasm,
        "sha256": version.get("sha256"),
        "size_bytes": version.get("size_bytes"),
        "package_len": len(package),
        "body_len": len(body),
        "caps_read": version.get("caps_read"),
        "caps_write": version.get("caps_write"),
        "period_ms": version.get("period_ms"),
        "template_id": version.get("template_id"),
        "status": version.get("status"),
        "created_at": version.get("created_at"),
        "metrics": version.get("metrics") or {},
    }


def _slir_summary_fallback(slir_text: str) -> str:
    lines = [line.strip() for line in (slir_text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return "；".join(lines[1:5]) if len(lines) > 1 else lines[0]


def _read_metrics_files() -> list[dict]:
    """读取 ``artifacts/metrics/*.json`` 原始落盘文件（前端"数据直接来自实测落盘"）。"""
    out: list[dict] = []
    if not METRICS_DIR.is_dir():
        return out
    for path in sorted(METRICS_DIR.glob("*.json")):
        item = {"file": path.name, "path": str(path)}
        try:
            stat = path.stat()
            item.update({"size_bytes": stat.st_size,
                         "mtime": stat.st_mtime,
                         "modified_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                                      time.localtime(stat.st_mtime))})
            item["data"] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            item["error"] = redact(str(exc))[:200]
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 对外便捷函数（root 启动真机桥时使用）
# ---------------------------------------------------------------------------

_LAST_APP: Any = None


def set_transport(app_or_transport: Any, transport: Any = None,
                  bridge_client: Any = None) -> Any:
    """把真实串口桥 transport 注入正在运行的 app（替代默认 SimulatedTransport）。

    支持两种调用方式（root 用哪种都行）：

    * ``set_transport(app, transport, bridge_client=None)`` —— 显式指定 app；
    * ``set_transport(transport, bridge_client=None)`` —— 注入到最近一次 ``create_app`` 的实例
      （未创建 app 时抛 RuntimeError，提示先 create_app）。
    """
    global _LAST_APP
    is_app = hasattr(app_or_transport, "state") and \
        getattr(app_or_transport.state, "service", None) is not None
    if is_app:
        if transport is None:
            raise TypeError("set_transport(app, transport) 缺少 transport 参数")
        target_app, real_transport = app_or_transport, transport
    else:
        if _LAST_APP is None:
            raise RuntimeError("尚未创建 app：请先调用 create_app(...)，或使用 set_transport(app, transport)")
        target_app = _LAST_APP
        real_transport = app_or_transport
        if bridge_client is None and transport is not None:
            bridge_client = transport
    state: ServiceState = target_app.state.service
    state.set_transport(real_transport, bridge_client)
    return target_app


def get_state(app: Any) -> ServiceState:
    return app.state.service


def create_default_app(*, db_path: str | Path | None = None):
    """root 默认入口：仿真传输 + 本地 SQLite 版本库。"""
    return create_app(db_path=db_path)


def main() -> int:
    """``python -m cloud.api`` 启动（默认 127.0.0.1:8770，仿真模式）。"""
    import argparse

    import uvicorn  # 惰性导入：只在真正启动服务时需要

    parser = argparse.ArgumentParser(description="TrustLogic 云端服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    app = create_app(db_path=args.db)
    print(redact(f"[cloud.api] 启动 {SERVICE_NAME} http://{args.host}:{args.port} "
                 f"（仿真模式：未注入真机桥 transport）"))
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
