#!/usr/bin/env python3
"""Offline unit tests for xiaozhi-esp32 compatible WebSocket bridge (no COM, no paid API)."""
from __future__ import annotations
import json
import struct
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cloud.api import create_app
from cloud.xiaozhi_ws import XiaozhiBridge, pcm_from_wav_bytes
from cloud.voice import pcm_to_wav


def make_mock_pcm(samples: int = 480) -> bytes:
    return struct.pack(f"<{samples}h", *([1200] * samples))


class XiaozhiWsTests(unittest.TestCase):
    def setUp(self):
        self.tmp_db = ROOT / "artifacts" / "tmp" / f"xz_test_{int(time.time()*1000)}.db"
        self.app = create_app(db_path=str(self.tmp_db), start_poller=False)
        self.asr_calls: list[int] = []
        self.tts_calls: list[str] = []
        self.deploy_calls: list = []

        def fake_asr(pcm: bytes, sr: int):
            self.asr_calls.append(len(pcm))
            return {"ok": True, "text": "舵机转到五十度"}

        def fake_tts(text: str):
            self.tts_calls.append(text)
            pcm = make_mock_pcm(480)  # 480 samples = 30ms = 960 bytes
            return pcm, {"ok": True}

        self.bridge = XiaozhiBridge(asr_fn=fake_asr, tts_pcm_fn=fake_tts)
        self.app.state.xiaozhi_bridge = self.bridge
        self.client = TestClient(self.app)

    def _hello(self, ws, extra=None):
        m = {"type": "hello", "version": 1, "features": {"mcp": True},
             "transport": "websocket", "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1, "frame_duration": 60}}
        if extra:
            m.update(extra)
        ws.send_text(json.dumps(m))
        return json.loads(ws.receive()["text"])

    def _drain_until_tts_stop(self, ws, max_msgs=200):
        seq = []
        for _ in range(max_msgs):
            m = ws.receive()
            if "bytes" in m and m["bytes"] is not None:
                seq.append(("bytes", m["bytes"]))
            else:
                d = json.loads(m["text"])
                seq.append(("json", d))
                if d.get("type") == "tts" and d.get("state") == "stop":
                    return seq
        raise AssertionError("tts stop not received within max_msgs")

    def test_01_hello_handshake_negotiates_pcm(self):
        with self.client.websocket_connect("/ws/xiaozhi", headers={"Device-Id": "aa:bb:cc:dd:ee:ff", "Client-Id": "cid-1"}) as ws:
            resp = self._hello(ws)
            self.assertEqual(resp["type"], "hello")
            self.assertEqual(resp["transport"], "websocket")
            self.assertTrue(resp["session_id"])
            self.assertEqual(resp["audio_params"]["format"], "pcm")
            self.assertEqual(resp["audio_params"]["sample_rate"], 16000)
            self.assertEqual(resp.get("features"), {"mcp": True})

    def test_02_bearer_token_auth_reject_and_allow(self):
        self.app.state.xiaozhi_bridge = XiaozhiBridge(bearer_token="topsecret", tts_pcm_fn=self.bridge.tts_pcm_fn, asr_fn=self.bridge.asr_fn)
        with self.assertRaises(Exception):
            with self.client.websocket_connect("/ws/xiaozhi", headers={"Authorization": "Bearer wrong"}) as ws:
                self._hello(ws)
        with self.client.websocket_connect("/ws/xiaozhi", headers={"Authorization": "Bearer topsecret"}) as ws:
            resp = self._hello(ws)
            self.assertEqual(resp["type"], "hello")

    def test_03_pcm_audio_uplink_asr_stt_tts_sequence(self):
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            h = self._hello(ws)
            sid = h["session_id"]
            ws.send_text(json.dumps({"type": "listen", "state": "start", "mode": "auto"}))
            for _ in range(3):
                ws.send_bytes(make_mock_pcm(160))  # 3 * 320 = 960 bytes PCM uplink
            ws.send_text(json.dumps({"type": "listen", "state": "stop"}))
            seq = self._drain_until_tts_stop(ws)
            kinds = [d.get("type") for k, d in seq if k == "json"]
            self.assertEqual(kinds[0], "stt")
            self.assertEqual(kinds[1], "tts")
            self.assertEqual(kinds[-1], "tts")
            stt_msg = seq[0][1]
            self.assertEqual(stt_msg["text"], "舵机转到五十度")
            self.assertEqual(stt_msg["session_id"], sid)
            audio_chunks = [d for k, d in seq if k == "bytes"]
            self.assertGreater(len(audio_chunks), 0)
            total_audio = sum(len(b) for b in audio_chunks)
            self.assertEqual(total_audio % 2, 0)  # aligned s16le
            self.assertEqual(total_audio % 960, 0)
            self.assertEqual(self.asr_calls, [960])  # ASR received exact concatenated PCM bytes

    def test_04_listen_detect_and_direct_text(self):
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            self._hello(ws)
            ws.send_text(json.dumps({"type": "listen", "state": "detect", "text": "把灯点亮"}))
            seq = self._drain_until_tts_stop(ws)
            self.assertEqual(seq[0][1]["type"], "stt")
            self.assertEqual(seq[0][1]["text"], "把灯点亮")
            self.assertEqual(self.asr_calls, [])  # No ASR needed for direct text

    def test_05_abort_message(self):
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            h = self._hello(ws)
            ws.send_text(json.dumps({"type": "abort"}))
            m = json.loads(ws.receive()["text"])
            self.assertEqual(m["type"], "tts")
            self.assertEqual(m["state"], "stop")
            self.assertEqual(m["session_id"], h["session_id"])

    def test_06_mcp_initialize_tools_list_and_call(self):
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            self._hello(ws)
            ws.send_text(json.dumps({"type": "mcp", "payload": {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}}))
            m1 = json.loads(ws.receive()["text"])
            self.assertEqual(m1["type"], "mcp")
            self.assertEqual(m1["payload"]["result"]["serverInfo"]["name"], "trustlogic-xiaozhi-bridge")
            ws.send_text(json.dumps({"type": "mcp", "payload": {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}}))
            m2 = json.loads(ws.receive()["text"])
            names = [t["name"] for t in m2["payload"]["result"]["tools"]]
            self.assertIn("self.logic.generate", names)
            ws.send_text(json.dumps({"type": "mcp", "payload": {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "self.device.info", "arguments": {}}}}))
            m3 = json.loads(ws.receive()["text"])
            inner = json.loads(m3["payload"]["result"]["content"][0]["text"])
            self.assertFalse(inner["deploy_enabled"])

    def test_07_safe_default_no_llm_and_no_deploy(self):
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            self._hello(ws)
            ws.send_text(json.dumps({"type": "listen", "state": "start", "mode": "manual", "text": "舵机九十度"}))
            seq = self._drain_until_tts_stop(ws)
            sents = [d["text"] for k, d in seq if k == "json" and d.get("state") == "sentence_start"]
            self.assertTrue(any("舵机九十度" in s for s in sents))
            self.assertEqual(self.deploy_calls, [])

    def test_08_explicit_deploy_callback_invoked_only_when_injected(self):
        def reply_fn(text, sess):
            return {"reply_text": "已为你写好规则", "package_b64": "QUJD"}

        def dep_fn(pkg_b64, sess):
            self.deploy_calls.append(pkg_b64)
            return {"ok": True}

        self.bridge.reply_fn = reply_fn
        self.bridge.deploy_fn = dep_fn
        self.bridge.enable_llm = True  # deploy only via explicit deploy_fn; reply_fn bypasses LLM call
        # _generate uses reply_fn first so no network call happens; _generate deploys when deploy_fn set and pkg present
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            self._hello(ws)
            ws.send_text(json.dumps({"type": "listen", "state": "detect", "text": "舵机五十度"}))
            seq = self._drain_until_tts_stop(ws)
            self.assertEqual(self.deploy_calls, ["QUJD"])
            self.assertTrue(any(d.get("text") == "已为你写好规则" for k, d in seq if k == "json"))

    def test_09_memory_bound_on_audio_uplink(self):
        self.bridge.max_audio_bytes = 65536
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            self._hello(ws)
            ws.send_text(json.dumps({"type": "listen", "state": "start", "mode": "auto"}))
            for _ in range(10):
                ws.send_bytes(b"\x00" * 16384)  # 160 KB attempted uplink
            # Trigger listen stop to process and clear buffer; ASR mock returns text
            ws.send_text(json.dumps({"type": "listen", "state": "stop"}))
            self._drain_until_tts_stop(ws)
            # ASR received at most max_audio_bytes + one chunk (bounded)
            self.assertTrue(self.asr_calls[-1] <= 65536 + 16384)
            self.assertGreater(self.asr_calls[-1], 0)

    def test_10_alias_endpoint_and_ping(self):
        with self.client.websocket_connect("/xiaozhi/v1/") as ws:
            h = self._hello(ws)
            ws.send_text(json.dumps({"type": "ping"}))
            m = json.loads(ws.receive()["text"])
            self.assertEqual(m["type"], "pong")
            self.assertEqual(m["session_id"], h["session_id"])

    def test_11_pcm_from_wav_bytes_exact(self):
        wav_p = ROOT / "artifacts" / "tmp" / "xz_pcm_test.wav"
        raw = make_mock_pcm(100)
        pcm_to_wav(raw, wav_p, channels=1, framerate=16000)
        back = pcm_from_wav_bytes(wav_p.read_bytes())
        self.assertEqual(back, raw)

    def test_12_session_cleanup_after_disconnect(self):
        with self.client.websocket_connect("/ws/xiaozhi") as ws:
            h = self._hello(ws)
            self.assertIn(h["session_id"], self.bridge.sessions)
        time.sleep(0.05)
        self.assertNotIn(h["session_id"], self.bridge.sessions)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(XiaozhiWsTests)
    runner = unittest.TextTestRunner(verbosity=2)
    res = runner.run(suite)
    out = {
        "suite": "xiaozhi_ws_protocol_unit",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tests_total": res.testsRun,
        "tests_passed": res.testsRun - len(res.failures) - len(res.errors),
        "tests_failed": len(res.failures), "tests_errors": len(res.errors), "tests_skipped": len(res.skipped),
        "all_passed": (len(res.failures) == 0 and len(res.errors) == 0 and res.testsRun > 0),
        "routes": ["/ws/xiaozhi", "/xiaozhi/v1/"],
        "protocol_features": ["hello(audio_params negotiation)", "listen(start/detect/stop)", "binary PCM uplink to ASR",
                              "stt -> sentence_start TTS binary frame chunks -> tts stop", "abort", "MCP JSON-RPC (initialize/tools.list/tools.call)",
                              "Bearer token auth", "session cleanup", "memory-bounded audio buffer", "safe default no hardware deploy"],
    }
    p = ROOT / "artifacts" / "metrics" / "xiaozhi_ws_unit.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("xiaozhi ws tests:", out["tests_passed"], "/", out["tests_total"], "all_passed=", out["all_passed"])
    raise SystemExit(0 if out["all_passed"] else 1)
