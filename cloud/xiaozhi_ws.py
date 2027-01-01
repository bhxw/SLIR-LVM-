"""xiaozhi-esp32 compatible WebSocket front-end for TrustLogic (clean-room implementation).

Implements the public xiaozhi-esp32 WebSocket JSON + audio transport protocol so an
ESP32 running xiaozhi firmware can connect to TrustLogic after the I2S microphone /
amplifier module arrives (no PC keyboard needed on device).

Supported flow:
  Client -> Server:  {"type":"hello","version":1,"transport":"websocket","audio_params":{...}}
  Server -> Client:  {"type":"hello","transport":"websocket","session_id":...,"audio_params":{...}}
  Client -> Server:  {"type":"listen","state":"start","mode":"auto"} + binary audio chunks
  Client -> Server:  {"type":"listen","state":"stop"}  (or {"type":"listen","state":"detect","text":"..."})
  Server -> Client:  {"type":"stt","text":...}
  Server -> Client:  {"type":"tts","state":"start"} -> {"type":"tts","state":"sentence_start","text":...}
                     -> binary audio frames -> {"type":"tts","state":"stop"}
  Client -> Server:  {"type":"abort"}  -> Server stops TTS and emits tts stop
  MCP JSON-RPC over {"type":"mcp","payload":{...}} (initialize / tools/list / tools/call)

Safety defaults (important):
  - enable_llm defaults to False: by default the server does local echo/helpful text replies
    without calling paid cloud LLM.
  - deploy_fn defaults to None: generated packages are NEVER pushed to STM32 hardware unless
    the caller explicitly supplies a deployment callback.
  - Incoming audio buffer is bounded (max_audio_bytes) to prevent memory exhaustion.

This is an independent implementation of protocol message conventions; no external code copied.
"""
from __future__ import annotations

import json
import struct
import time
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from starlette.websockets import WebSocket, WebSocketDisconnect

ProtocolFn = Callable[..., Awaitable[Any]] | Callable[..., Any]

HELLO_TYPE = "hello"


@dataclass
class XiaozhiSession:
    session_id: str
    device_id: str = ""
    client_id: str = ""
    version: int = 1
    transport: str = "websocket"
    audio_format: str = "pcm"         # negotiated format ("pcm" = 16-bit little-endian mono s16le)
    client_audio_format: str = "opus"
    sample_rate: int = 16000
    channels: int = 1
    frame_duration_ms: int = 60
    mcp_enabled: bool = False
    listening: bool = False
    listen_mode: str = "auto"
    audio_chunks: list[bytes] = field(default_factory=list)
    audio_bytes: int = 0
    aborted: bool = False
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)

    def touch(self) -> None:
        self.last_active = time.time()

    def clear_audio(self) -> None:
        self.audio_chunks.clear()
        self.audio_bytes = 0


def pcm_from_wav_bytes(wav_bytes: bytes) -> bytes:
    """Extract raw s16le mono PCM frames from WAV bytes using stdlib wave."""
    import io
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        nch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    # Convert to 16-bit mono if needed (minimal integer conversion)
    if sw != 2:
        # 8-bit unsigned PCM conversion
        out = bytearray()
        for b in raw:
            v = int((b - 128) << 8)
            out += struct.pack("<h", v)
        raw = bytes(out)
    if nch > 1:
        samples = struct.unpack(f"<{len(raw)//2}h", raw)
        mono = []
        for i in range(0, len(samples), nch):
            grp = samples[i: i + nch]
            mono.append(int(sum(grp) / len(grp)))
        raw = struct.pack(f"<{len(mono)}h", *mono)
    return raw


def default_tts_pcm(text: str, work_dir: str | Path | None = None) -> tuple[bytes, dict]:
    """Synthesize text via cloud TTS and return (raw s16le PCM bytes, info dict)."""
    from cloud.voice import synthesize_tts
    out_dir = Path(work_dir) if work_dir else (Path(__file__).resolve().parents[1] / "artifacts" / "xiaozhi_tts")
    out_dir.mkdir(parents=True, exist_ok=True)
    wav_path = out_dir / f"xz_{uuid.uuid4().hex[:12]}.wav"
    r = synthesize_tts(text, wav_path)
    if not r.get("ok") or not wav_path.is_file():
        return b"", {"ok": False, "reason_zh": r.get("reason_zh", "TTS failed")}
    pcm = pcm_from_wav_bytes(wav_path.read_bytes())
    return pcm, {"ok": True, "wav_path": str(wav_path), "pcm_bytes": len(pcm), "synthesis": r}


def default_asr_from_pcm(pcm_bytes: bytes, sample_rate: int = 16000) -> dict:
    """Transcribe raw s16le PCM bytes via cloud ASR (wrap into temporary WAV file)."""
    from cloud.voice import pcm_to_wav, transcribe_wav
    wav_path = Path(__file__).resolve().parents[1] / "artifacts" / "xiaozhi_tts" / f"asr_{uuid.uuid4().hex[:12]}.wav"
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    pcm_to_wav(pcm_bytes, wav_path, channels=1, framerate=sample_rate)
    return transcribe_wav(wav_path)


async def _maybe_await(val: Any) -> Any:
    import inspect
    if inspect.isawaitable(val):
        return await val
    return val


class XiaozhiBridge:
    def __init__(
        self,
        *,
        bearer_token: str | None = None,
        enable_llm: bool = False,
        asr_fn: Any | None = None,
        tts_pcm_fn: Any | None = None,
        reply_fn: Any | None = None,
        deploy_fn: Any | None = None,
        max_audio_bytes: int = 4 * 1024 * 1024,
        work_dir: str | Path | None = None,
        tools: dict[str, Any] | None = None,
    ):
        self.bearer_token = bearer_token
        self.enable_llm = bool(enable_llm)
        self.asr_fn = asr_fn or default_asr_from_pcm
        self.tts_pcm_fn = tts_pcm_fn or default_tts_pcm
        self.reply_fn = reply_fn
        self.deploy_fn = deploy_fn
        self.max_audio_bytes = max(65536, int(max_audio_bytes))
        self.work_dir = work_dir
        self.sessions: dict[str, XiaozhiSession] = {}
        # Built-in safe MCP tools (no raw memory / arbitrary code execution)
        self._extra_tools = tools or {}

    def _mcp_tools_list(self) -> list[dict]:
        tools = [
            {
                "name": "self.device.info",
                "description": "Query TrustLogic xiaozhi bridge session and mode information",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "self.logic.generate",
                "description": "Generate constrained SLIR control logic from a Chinese instruction (compile-only unless deploy enabled)",
                "inputSchema": {
                    "type": "object",
                    "properties": {"instruction": {"type": "string"}},
                    "required": ["instruction"],
                },
            },
        ]
        for name in self._extra_tools:
            tools.append({"name": name, "description": f"Custom bridge tool {name}",
                          "inputSchema": {"type": "object", "properties": {}}})
        return tools

    async def _handle_mcp(self, ws: WebSocket, sess: XiaozhiSession, payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        method = payload.get("method")
        mid = payload.get("id")
        resp: dict[str, Any] = {"jsonrpc": "2.0", "id": mid}
        if method == "initialize":
            sess.mcp_enabled = True
            resp["result"] = {
                "protocolVersion": payload.get("params", {}).get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "trustlogic-xiaozhi-bridge", "version": "1.0.0"},
            }
        elif method == "tools/list":
            resp["result"] = {"tools": self._mcp_tools_list()}
        elif method == "tools/call":
            params = payload.get("params") or {}
            tname = str(params.get("name") or "")
            targs = params.get("arguments") or {}
            try:
                if tname == "self.device.info":
                    resp["result"] = {"content": [{"type": "text", "text": json.dumps({
                        "session_id": sess.session_id, "device_id": sess.device_id,
                        "audio_format": sess.audio_format, "llm_enabled": self.enable_llm,
                        "deploy_enabled": self.deploy_fn is not None,
                    }, ensure_ascii=False)}], "isError": False}
                elif tname == "self.logic.generate":
                    gen_res = await self._generate(text=str(targs.get("instruction") or ""))
                    resp["result"] = {"content": [{"type": "text", "text": json.dumps({
                        "reply_text": gen_res["reply_text"], "has_package": bool(gen_res.get("package_b64")),
                        "deployed": bool(gen_res.get("deploy_result")),
                    }, ensure_ascii=False)}], "isError": False}
                elif tname in self._extra_tools:
                    val = await _maybe_await(self._extra_tools[tname](targs, sess))
                    resp["result"] = val if isinstance(val, dict) else {"content": [{"type": "text", "text": str(val)}]}
                else:
                    resp["error"] = {"code": -32601, "message": f"Tool not found: {tname}"}
            except Exception as exc:
                resp["result"] = {"content": [{"type": "text", "text": f"工具执行失败：{str(exc)[:200]}"}], "isError": True}
        else:
            resp["error"] = {"code": -32601, "message": f"Method not supported: {method}"}
        await ws.send_text(json.dumps({"type": "mcp", "session_id": sess.session_id, "payload": resp}, ensure_ascii=False))

    async def _generate(self, text: str, session: XiaozhiSession | None = None) -> dict:
        """Produce reply text + optional package via injected reply_fn or LLM pipeline (safe default: offline echo).

        Hardware deployment is ONLY invoked when BOTH a package is produced AND an explicit
        ``deploy_fn`` callback was supplied by the caller. Default deploy_fn=None never touches hardware.
        """
        gen: dict[str, Any] = {}
        if self.reply_fn is not None:
            val = await _maybe_await(self.reply_fn(text, session))
            if isinstance(val, str):
                gen = {"reply_text": val}
            elif isinstance(val, dict):
                gen = dict(val)
                gen.setdefault("reply_text", str(val.get("summary_zh") or "已完成处理"))
            else:
                gen = {"reply_text": "已完成处理"}
        elif not self.enable_llm:
            gen = {"reply_text": f"收到指令：{text}。小智语音桥已就绪，接入音频模块与开启 LLM 后可自动生成动作逻辑。"}
        else:
            from cloud.pipeline import generate_scene
            scene = await _maybe_await(generate_scene(
                text, target_node=1, level="L3", strategy="S3", max_repairs=2, simulate_check=True,
            ) or {})
            if not isinstance(scene, dict):
                scene = {}
            reply = scene.get("summary_zh") or ("逻辑已生成并通过检查" if scene.get("success_compile") else "这次没听懂规则，请换个说法")
            pkg_b64 = scene.get("package_b64") if scene.get("success_compile") else None
            gen = {"reply_text": str(reply)[:120], "package_b64": pkg_b64}

        pkg_b64 = gen.get("package_b64")
        deploy_res = None
        if pkg_b64 and self.deploy_fn is not None:
            try:
                deploy_res = await _maybe_await(self.deploy_fn(pkg_b64, session))
            except Exception as exc:
                deploy_res = {"ok": False, "reason_zh": str(exc)[:160]}
        gen["deploy_result"] = deploy_res
        return gen

    async def _send_tts_reply(self, ws: WebSocket, sess: XiaozhiSession, text: str) -> None:
        sess.aborted = False
        sid = sess.session_id
        # Split long reply into sentences to match xiaozhi sentence_start protocol behaviour
        sentences = [s for s in [seg.strip() for seg in text.replace("；", "。").split("。")] if s]
        if not sentences:
            sentences = [text]
        await ws.send_text(json.dumps({"type": "tts", "state": "start", "session_id": sid}, ensure_ascii=False))
        for sent in sentences:
            if sess.aborted:
                break
            await ws.send_text(json.dumps({"type": "tts", "state": "sentence_start", "session_id": sid, "text": sent}, ensure_ascii=False))
            try:
                if self.tts_pcm_fn is default_tts_pcm:
                    pcm, info = await _maybe_await(self.tts_pcm_fn(sent, self.work_dir))
                else:
                    out = await _maybe_await(self.tts_pcm_fn(sent))
                    pcm = out[0] if isinstance(out, tuple) else out
            except Exception:
                pcm = b""
            if not pcm:
                # Silence fallback (120ms of zero PCM) so protocol frame sequence stays complete and truthful
                pcm = b"\x00\x00" * int(sess.sample_rate * 0.12)
            frame_bytes = max(64, int(sess.sample_rate * 2 * (sess.frame_duration_ms / 1000.0)))
            for off in range(0, len(pcm), frame_bytes):
                if sess.aborted:
                    break
                await ws.send_bytes(pcm[off: off + frame_bytes])
        await ws.send_text(json.dumps({"type": "tts", "state": "stop", "session_id": sid}, ensure_ascii=False))
        sess.clear_audio()

    async def _on_listen_stop_or_detect(self, ws: WebSocket, sess: XiaozhiSession, msg: dict) -> None:
        state = str(msg.get("state") or "")
        sess.listening = False
        text = str(msg.get("text") or "").strip()
        if not text and state == "stop" and sess.audio_chunks:
            try:
                asr_res = await _maybe_await(self.asr_fn(b"".join(sess.audio_chunks), sess.sample_rate))
                if isinstance(asr_res, dict):
                    text = str(asr_res.get("text") or "").strip()
                else:
                    text = str(asr_res or "").strip()
            except Exception:
                text = ""

        sid = sess.session_id
        if text:
            await ws.send_text(json.dumps({"type": "stt", "text": text, "session_id": sid}, ensure_ascii=False))
            gen = await self._generate(text, sess)
            await self._send_tts_reply(ws, sess, gen["reply_text"])
        else:
            await self._send_tts_reply(ws, sess, "没有听清您的指令，请靠近麦克风再说一次。")

    async def handle_websocket(self, ws: WebSocket) -> None:
        # Optional Bearer token check (checked before accept so HTTP 403 returned on mismatch)
        auth = ws.headers.get("authorization") or ""
        if self.bearer_token:
            expected = f"Bearer {self.bearer_token}"
            if auth.strip() != expected:
                await ws.close(code=1008)
                return

        await ws.accept()
        sess = XiaozhiSession(
            session_id=uuid.uuid4().hex,
            device_id=ws.headers.get("device-id", ""),
            client_id=ws.headers.get("client-id", ""),
        )
        self.sessions[sess.session_id] = sess
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                sess.touch()
                data_bytes = msg.get("bytes")
                if data_bytes is not None:
                    if sess.listening and sess.audio_bytes < self.max_audio_bytes:
                        sess.audio_chunks.append(data_bytes)
                        sess.audio_bytes += len(data_bytes)
                    continue
                txt = msg.get("text")
                if not txt:
                    continue
                try:
                    data = json.loads(txt)
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue
                mtype = str(data.get("type") or "").strip()

                if mtype == "hello":
                    ap = data.get("audio_params") or {}
                    sess.version = int(data.get("version") or 1)
                    sess.client_audio_format = str(ap.get("format") or "opus").lower()
                    sess.sample_rate = int(ap.get("sample_rate") or 16000) or 16000
                    sess.channels = 1
                    sess.frame_duration_ms = int(ap.get("frame_duration") or 60) or 60
                    # Negotiate s16le PCM output unless caller injected opus-capable tts_pcm_fn with format="opus"
                    sess.audio_format = "pcm"
                    hello_resp = {
                        "type": "hello",
                        "transport": "websocket",
                        "session_id": sess.session_id,
                        "version": sess.version,
                        "audio_params": {
                            "format": sess.audio_format,
                            "sample_rate": sess.sample_rate,
                            "channels": 1,
                            "frame_duration": sess.frame_duration_ms,
                        },
                    }
                    if data.get("features", {}).get("mcp"):
                        hello_resp["features"] = {"mcp": True}
                    await ws.send_text(json.dumps(hello_resp, ensure_ascii=False))

                elif mtype == "listen":
                    state = str(data.get("state") or "")
                    if state == "start":
                        sess.listening = True
                        sess.listen_mode = str(data.get("mode") or "auto")
                        sess.clear_audio()
                        if data.get("text"):
                            sess.listening = False
                            await self._on_listen_stop_or_detect(ws, sess, data)
                    elif state in ("stop", "detect"):
                        await self._on_listen_stop_or_detect(ws, sess, data)

                elif mtype == "abort":
                    sess.aborted = True
                    sess.listening = False
                    sess.clear_audio()
                    await ws.send_text(json.dumps({"type": "tts", "state": "stop", "session_id": sess.session_id, "reason": "abort"}, ensure_ascii=False))

                elif mtype == "mcp":
                    await self._handle_mcp(ws, sess, data.get("payload") or {})

                elif mtype == "ping":
                    await ws.send_text(json.dumps({"type": "pong", "session_id": sess.session_id, "ts": time.time()}, ensure_ascii=False))

        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            self.sessions.pop(sess.session_id, None)


def make_xiaozhi_bridge_from_env() -> XiaozhiBridge:
    """Factory used by FastAPI app factory (safe defaults; reads env for token/LLM toggle)."""
    import os
    tok = os.environ.get("XIAOZHI_BEARER_TOKEN") or None
    enable_llm = os.environ.get("XIAOZHI_ENABLE_LLM", "0") == "1"
    return XiaozhiBridge(bearer_token=tok, enable_llm=enable_llm, deploy_fn=None)
