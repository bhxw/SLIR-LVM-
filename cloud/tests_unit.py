"""TrustLogic 云端层标准库自测套件（``python cloud/tests_unit.py``）。

覆盖：
* ``.env`` 解析 / API Key 脱敏（含数据库与日志落盘路径）
* LLM 输出提取（SLIR 围栏、JSON 对象、空内容显式异常）、百炼 json_schema 关键字清洗、
  思考模式默认关闭与空内容自动重试、token/成本估算
* SQLite 发号器并发（8 线程 × 50 = 400 序号零重复严格递增）、回滚重封装（更大新序号 + 内容一致 + 验签通过）
* WAV 加噪 SNR 精度（20/10/5 dB，误差 <1.5dB）、multipart 上传体构造
* SimulatedTransport 分片损坏重试、重放拒绝、遥测；DeploymentManager 20 次连续部署，
  第 5/12 次注入试运行故障 → 自动回滚到上一确认版本
* 四级生成流水线集成（真实 compiler + 模板库，LLM 用桩函数）：闭环修复、首轮即过指标、防泄漏断言
* FastAPI REST/WebSocket（仅当 fastapi+httpx 可导入时执行，否则在指标里注明跳过原因）
* 前端静态资源自检（零外部依赖、标签/括号/路由引用）

运行：优先用项目 venv 解释器（可跑 FastAPI 部分）：
``trustlogic/.venv/Scripts/python.exe cloud/tests_unit.py``
"""
from __future__ import annotations

import io
import json
import math
import os
import random
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cloud import prompts, vm_bridge  # noqa: E402
from cloud.deploy import (DeploymentManager, STAGE_CONFIRMED, STAGE_REJECTED,
                          STAGE_ROLLED_BACK, run_attack_demo)  # noqa: E402
from cloud.env_utils import (load_dotenv, mask_key, parse_dotenv, redact,
                             redact_obj)  # noqa: E402
from cloud.llm import (LlmOutputError, clean_json_schema, cost_bundle,
                       estimate_cost_usd, extract_json_object, extract_slir_text,
                       model_price, usd_cny_rate)  # noqa: E402
from cloud.llm.http import encode_multipart  # noqa: E402
from cloud.registry import (STATUS_CONFIRMED, STATUS_ROLLBACK_REISSUE,
                            STATUS_ROLLED_BACK, STATUS_TRIAL, VersionRegistry)  # noqa: E402
from cloud.transport_sim import SimulatedTransport  # noqa: E402
from wire.package import build_and_sign_package, unpack_pkg_header, verify_package  # noqa: E402

# ---- 可选依赖探测（并行任务/venv 安装进度不同，缺了就跳过并记录原因） ----
COMPILER_API_OK = True
COMPILER_API_ERROR = ""
try:
    from compiler import api as compiler_api  # noqa: F401
except Exception as exc:  # pragma: no cover
    COMPILER_API_OK = False
    COMPILER_API_ERROR = f"{type(exc).__name__}: {exc}"

TEMPLATES_OK = True
TEMPLATES_ERROR = ""
try:
    from compiler import templates as compiler_templates  # noqa: F401
except Exception as exc:  # pragma: no cover
    TEMPLATES_OK = False
    TEMPLATES_ERROR = f"{type(exc).__name__}: {exc}"

DATASETS_OK = True
DATASETS_ERROR = ""
try:
    from datasets import oracles as dataset_oracles  # noqa: F401
except Exception as exc:  # pragma: no cover
    DATASETS_OK = False
    DATASETS_ERROR = f"{type(exc).__name__}: {exc}"

FASTAPI_OK = True
FASTAPI_ERROR = ""
try:
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient  # noqa: F401
except Exception as exc:  # pragma: no cover
    FASTAPI_OK = False
    FASTAPI_ERROR = f"{type(exc).__name__}: {exc}"

UVICORN_OK = True
UVICORN_ERROR = ""
try:
    import uvicorn  # noqa: F401
except Exception as exc:  # pragma: no cover
    UVICORN_OK = False
    UVICORN_ERROR = f"{type(exc).__name__}: {exc}"

# starlette 1.11 + httpx 0.29 的 TestClient WebSocket 会话缺少 portal 属性（上游要求 httpx2），
# 因此 WS 用「真实 uvicorn + 标准库裸 WebSocket 客户端」做端到端测试，而不是跳过。
TESTCLIENT_WS_OK = False
TESTCLIENT_WS_ERROR = "starlette TestClient 的 websocket_connect 与当前 httpx 版本不兼容（需要 httpx2）"

# uvicorn 要真正处理 WebSocket 升级，需要安装 websockets 或 wsproto 之一。
WS_SERVER_LIB = ""
for _name in ("websockets", "wsproto"):
    try:
        __import__(_name)
        WS_SERVER_LIB = _name
        break
    except Exception:
        continue

METRICS_PATH = ROOT / "artifacts" / "metrics" / "cloud_unit.json"

# 桩用的合法 SLIR（对应冻结规范 §2.1 文法）
STUB_GOOD_SLIR = """```slir
task tilt_guard
period 50 ms
if pitch() > 15.0 then
  write alarm(2)
  write led_blink(2)
else
  write alarm(0)
  write led_blink(0)
end
```"""
STUB_BAD_SLIR = "task broken\nperiod 50 ms\nset undeclared_var = 1\n"


def tmpdir() -> str:
    return tempfile.mkdtemp(prefix="trustlogic_cloud_")


def new_registry() -> VersionRegistry:
    return VersionRegistry(os.path.join(tmpdir(), "registry.db"))


def make_pkg(seq: int, *, node: int = 1, body: bytes = b"\x00\x00\x3f") -> tuple[bytes, bytes]:
    pkg, _info = build_and_sign_package(body, monotonic_seq=int(seq), caps_read=0,
                                        caps_write=0, target_node=int(node))
    return pkg, body


def write_sine_wav(path: str, *, seconds: float = 1.0, freq: float = 440.0,
                   amp: float = 0.25, framerate: int = 16000) -> str:
    """写一个单频正弦测试 WAV（默认 440Hz / 0.25 幅度，保证加噪后不削波）。"""
    n = int(seconds * framerate)
    frames = b"".join(struct.pack("<h", int(amp * 32767 * math.sin(2 * math.pi * freq * i / framerate)))
                      for i in range(n))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(framerate)
        wav.writeframes(frames)
    return path


def _stub_chat_complete(provider, model, messages, response_format=None,
                        temperature=0.2, timeout_s=60.0, **kwargs) -> dict:
    """FastAPI 后台 job 用的 LLM 桩（不联网、不计费）。"""
    return {
        "content": STUB_GOOD_SLIR,
        "usage": {"prompt_tokens": 900, "completion_tokens": 70},
        "latency_ms": 300.0,
        "raw_model": "stub-model",
        "cost": {"cost_usd": 0.0003, "cost_cny": 0.002},
    }


# ===========================================================================
# 1. 环境变量 / 密钥脱敏
# ===========================================================================
class TestEnvAndSecrets(unittest.TestCase):
    def test_parse_dotenv_variants(self):
        text = (
            "# 注释行\n"
            "A=1\n"
            "B = \"带 空格 的值\"\n"
            "export C=3  # 行尾注释\n"
            "D='单引号'\n"
            "INVALID LINE\n"
            "E=\n"
        )
        parsed = parse_dotenv(text)
        self.assertEqual(parsed["A"], "1")
        self.assertEqual(parsed["B"], "带 空格 的值")
        self.assertEqual(parsed["C"], "3")
        self.assertEqual(parsed["D"], "单引号")
        self.assertNotIn("INVALID LINE", parsed)

    def test_load_dotenv_does_not_override_existing(self):
        path = Path(tmpdir()) / ".env"
        path.write_text("TRUSTLOGIC_TEST_VAR_KEEP=from_file\nTRUSTLOGIC_TEST_VAR_NEW=new\n",
                        encoding="utf-8")
        os.environ["TRUSTLOGIC_TEST_VAR_KEEP"] = "from_env"
        os.environ.pop("TRUSTLOGIC_TEST_VAR_NEW", None)
        try:
            load_dotenv(path)
            self.assertEqual(os.environ["TRUSTLOGIC_TEST_VAR_KEEP"], "from_env")
            self.assertEqual(os.environ["TRUSTLOGIC_TEST_VAR_NEW"], "new")
        finally:
            os.environ.pop("TRUSTLOGIC_TEST_VAR_KEEP", None)
            os.environ.pop("TRUSTLOGIC_TEST_VAR_NEW", None)

    def test_redact_keys_and_headers(self):
        old = {k: os.environ.get(k) for k in ("DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY")}
        os.environ["DEEPSEEK_API_KEY"] = "sk-deepseekTESTKEY1234567890"
        os.environ["DASHSCOPE_API_KEY"] = "sk-dashscopeTESTKEY0987654321"
        try:
            text = ("Authorization: Bearer sk-deepseekTESTKEY1234567890 "
                    "and DASHSCOPE_API_KEY=sk-dashscopeTESTKEY0987654321")
            out = redact(text)
            self.assertNotIn("sk-deepseekTESTKEY1234567890", out)
            self.assertNotIn("sk-dashscopeTESTKEY0987654321", out)
            self.assertIn("***", out)
            # 嵌套结构
            nested = redact_obj({"a": ["sk-deepseekTESTKEY1234567890"], "b": {"c": "ok"}})
            self.assertNotIn("sk-deepseekTESTKEY1234567890", json.dumps(nested))
            self.assertEqual(nested["b"]["c"], "ok")
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_mask_key_never_full(self):
        key = "sk-1234567890abcdef"
        masked = mask_key(key)
        self.assertNotEqual(masked, key)
        self.assertNotIn("1234567890", masked)
        self.assertIn("***", masked)

    def test_registry_never_stores_plain_key(self):
        os.environ["DASHSCOPE_API_KEY"] = "sk-registryLEAKTEST1234567890"
        try:
            reg = new_registry()
            vid = reg.add_version(
                node=1, monotonic_seq=reg.allocate_seq(), level="L3",
                instruction="用 sk-registryLEAKTEST1234567890 这个 key",
                slir_text="task t\nstop",
                body=b"\x00\x00\x3f",
                metrics={"note": "Authorization: Bearer sk-registryLEAKTEST1234567890"},
            )
            version = reg.get_version(vid)
            dumped = json.dumps(version, ensure_ascii=False, default=str)
            self.assertNotIn("sk-registryLEAKTEST1234567890", dumped)
            self.assertIn("***", dumped)
        finally:
            os.environ.pop("DASHSCOPE_API_KEY", None)


# ===========================================================================
# 2. LLM 适配层（提取器 / schema 清洗 / 成本 / 思考模式）
# ===========================================================================
class TestLlmAdapters(unittest.TestCase):
    def test_extract_slir_text_fenced(self):
        text = extract_slir_text("好的，程序如下：\n" + STUB_GOOD_SLIR + "\n说明：以上")
        self.assertTrue(text.startswith("task tilt_guard"))
        self.assertIn("write alarm(2)", text)
        self.assertNotIn("```", text)

    def test_extract_slir_text_empty_raises(self):
        for bad in ("", "   \n\t ", "```slir\n\n```"):
            with self.assertRaises(LlmOutputError):
                extract_slir_text(bad)

    def test_extract_json_object_fenced_and_noisy(self):
        obj = extract_json_object('结果：\n```json\n{"template_id": 3, "params": {"a": 1}}\n```')
        self.assertEqual(obj["template_id"], 3)
        obj2 = extract_json_object('前缀 {"a": {"b": [1, 2]}} 后缀')
        self.assertEqual(obj2["a"]["b"], [1, 2])
        with self.assertRaises(LlmOutputError):
            extract_json_object("完全不是 JSON")

    def test_clean_json_schema_removes_unsupported(self):
        schema = {
            "type": "object",
            "uniqueItems": True,
            "properties": {
                "a": {"type": "number", "multipleOf": 0.5},
                "b": {"type": "object", "patternProperties": {"x": {}}, "propertyNames": {"type": "string"}},
            },
        }
        cleaned, removed = clean_json_schema(schema)
        dumped = json.dumps(cleaned)
        for kw in ("multipleOf", "uniqueItems", "patternProperties", "propertyNames"):
            self.assertNotIn(kw, dumped)
        self.assertEqual(len(removed), 4)
        self.assertTrue(any("multipleOf" in item for item in removed))

    def test_cost_estimation(self):
        rate = usd_cny_rate()
        self.assertGreater(rate, 1.0)
        # 百炼托管 deepseek-v4.1-flash-1214 峰值价：0.283 输入 + 1.131 输出
        usd = estimate_cost_usd("deepseek-v4.1-flash-1214", 1_000_000, 1_000_000)
        self.assertAlmostEqual(usd, 0.283 + 1.131, places=6)
        off = estimate_cost_usd("deepseek-v4.1-flash-1214", 1_000_000, 1_000_000, off_peak=True)
        self.assertAlmostEqual(off, 0.141 + 0.565, places=6)
        # 官方直连 flash 价格
        self.assertAlmostEqual(estimate_cost_usd("deepseek-flash", 1_000_000, 0), 0.30, places=6)
        # alias 与未知模型 fallback
        self.assertAlmostEqual(estimate_cost_usd("deepseek-v4.1-flash", 1_000_000, 0), 0.283, places=6)
        self.assertGreater(estimate_cost_usd("unknown-model-xyz", 1_000_000, 1_000_000), 0.0)
        bundle = cost_bundle("deepseek-v4.1-flash-1214", 1000, 500)
        for key in ("cost_usd", "cost_cny", "usd_cny_rate", "unit_prices_usd_per_1m"):
            self.assertIn(key, bundle)

    def test_dashscope_thinking_off_and_empty_retry(self):
        from cloud.llm import dashscope as ds

        captured: list[dict] = []
        responses = [
            # 第一次：模拟思考链吃光 max_tokens → content 空、finish_reason=length
            {"id": "r1", "model": "deepseek-v4.1-flash-1214", "choices": [{
                "message": {"content": "", "reasoning_content": "思考中…"},
                "finish_reason": "length"}],
             "usage": {"prompt_tokens": 100, "completion_tokens": 64,
                       "completion_tokens_details": {"reasoning_tokens": 50}}},
            # 重试：关思考 + 提高 max_tokens 后成功
            {"id": "r2", "model": "deepseek-v4.1-flash-1214", "choices": [{
                "message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 100, "completion_tokens": 15}},
        ]

        def fake_post(url, payload, **kwargs):
            captured.append(json.loads(json.dumps(payload)))
            return responses[min(len(captured) - 1, len(responses) - 1)]

        old = ds.H.post_json
        ds.H.post_json = fake_post
        try:
            client = ds.DashScopeClient(api_key="sk-test-not-real", model="deepseek-v4.1-flash-1214")
            result = client.chat([{"role": "user", "content": "hi"}], max_tokens=64)
            self.assertTrue(result["retried_empty"])
            self.assertEqual(len(captured), 2)
            self.assertIs(captured[0]["enable_thinking"], False)
            self.assertIs(captured[1]["enable_thinking"], False)
            self.assertGreater(captured[1]["max_tokens"], captured[0]["max_tokens"])
            self.assertIn("ok", result["content"])

            # 正常返回时应正确提取 reasoning_tokens（思考模式对照实验用）
            ds.H.post_json = lambda url, payload, **kw: {
                "id": "r3", "model": "deepseek-v4.1-flash-1214", "choices": [{
                    "message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 61,
                          "completion_tokens_details": {"reasoning_tokens": 47}}}
            normal = client.chat([{"role": "user", "content": "hi"}], max_tokens=256)
            self.assertEqual(normal["usage"]["reasoning_tokens"], 47)
            self.assertFalse(normal.get("retried_empty", False))

            # 空内容两次 → 显式异常（绝不把空串当合法输出）
            ds.H.post_json = lambda url, payload, **kw: responses[0]
            with self.assertRaises(LlmOutputError):
                client.chat([{"role": "user", "content": "hi"}], max_tokens=64)
        finally:
            ds.H.post_json = old

    def test_dashscope_tool_calls_without_content_is_ok(self):
        from cloud.llm import dashscope as ds

        response = {"id": "r", "model": "deepseek-v4.1-flash-1214", "choices": [{
            "message": {"content": None, "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "emit_scene", "arguments": '{"task":"x","period_ms":50}'}}]},
            "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 40}}
        old = ds.H.post_json
        ds.H.post_json = lambda url, payload, **kw: response
        try:
            client = ds.DashScopeClient(api_key="sk-test", model="deepseek-v4.1-flash-1214")
            result = client.chat([{"role": "user", "content": "go"}], tools=[{
                "type": "function", "function": {"name": "emit_scene", "parameters": {"type": "object"}}}])
            self.assertIsNone(result["content"])
            self.assertEqual(len(result["tool_calls"]), 1)
            self.assertEqual(result["finish_reason"], "tool_calls")
        finally:
            ds.H.post_json = old

    def test_dashscope_json_schema_cleaned_in_payload(self):
        from cloud.llm import dashscope as ds

        captured = {}
        response = {"id": "r", "model": "deepseek-v4.1-flash-1214", "choices": [{
            "message": {"content": '{"a": 1}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

        def fake_post(url, payload, **kw):
            captured.update(payload)
            return response

        old = ds.H.post_json
        ds.H.post_json = fake_post
        try:
            client = ds.DashScopeClient(api_key="sk-test", model="deepseek-v4.1-flash-1214")
            client.chat([{"role": "user", "content": "go"}],
                        response_format={"type": "json_schema",
                                         "json_schema": {"name": "x", "strict": True,
                                                         "schema": {"type": "object",
                                                                    "properties": {
                                                                        "n": {"type": "integer",
                                                                              "multipleOf": 10}},
                                                                    "uniqueItems": True}}})
            dumped = json.dumps(captured["response_format"])
            self.assertNotIn("multipleOf", dumped)
            self.assertNotIn("uniqueItems", dumped)
            self.assertEqual(captured["response_format"]["json_schema"]["strict"], True)
        finally:
            ds.H.post_json = old


# ===========================================================================
# 3. SQLite 发号器与回滚重封装
# ===========================================================================
class TestRegistry(unittest.TestCase):
    def test_allocate_seq_concurrent_400(self):
        reg = VersionRegistry(os.path.join(tmpdir(), "seq.db"))
        results: list[int] = []
        lock = threading.Lock()

        def worker():
            local = [reg.allocate_seq() for _ in range(50)]
            with lock:
                results.extend(local)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 400)
        self.assertEqual(len(set(results)), 400, "并发发号出现重复！")
        self.assertGreater(min(results), 100)
        self.assertEqual(sorted(results), list(range(min(results), min(results) + 400)))

    def test_allocate_seq_persists_across_restart(self):
        path = os.path.join(tmpdir(), "restart.db")
        reg = VersionRegistry(path)
        first = reg.allocate_seq()
        del reg
        reg2 = VersionRegistry(path)
        second = reg2.allocate_seq()
        self.assertGreater(second, first)
        self.assertEqual(reg2.peek_seq(), second)

    def test_build_rollback_package_monotonic_and_identical(self):
        reg = new_registry()
        body = bytes(range(1, 40))
        old_pkg, _ = build_and_sign_package(body, monotonic_seq=700, caps_read=3,
                                            caps_write=9, target_node=1, period_code=2)
        old_id = reg.add_version(node=1, monotonic_seq=700, level="L3", body=body,
                                 package=old_pkg, caps_read=3, caps_write=9, period_ms=100,
                                 status=STATUS_CONFIRMED)
        new_id, new_pkg = reg.build_rollback_package(1, old_id)
        ok, info = verify_package(new_pkg)
        self.assertTrue(ok, f"回滚重封装包验签失败：{info}")
        self.assertGreater(info["monotonic_seq"], 700, "回滚新序号必须严格更大")
        self.assertEqual(info["parent_seq"], 700)
        self.assertEqual(info["body"], body, "回滚包内容必须与被回滚版本一致")
        self.assertEqual(info["caps_read"], 3)
        self.assertEqual(info["caps_write"], 9)
        new_version = reg.get_version(new_id)
        self.assertEqual(new_version["status"], STATUS_ROLLBACK_REISSUE)
        self.assertGreater(new_version["monotonic_seq"], 700)
        # 序号永不回退：库内最大序号随之后续发号继续增长
        later = reg.allocate_seq()
        self.assertGreater(later, info["monotonic_seq"])

    def test_build_rollback_wrong_node_rejected(self):
        reg = new_registry()
        vid = reg.add_version(node=1, monotonic_seq=reg.allocate_seq(), level="L3", body=b"\x00\x00\x3f")
        with self.assertRaises(ValueError):
            reg.build_rollback_package(2, vid)

    def test_list_versions_sorted_desc_without_blobs(self):
        reg = new_registry()
        for i in range(5):
            reg.add_version(node=1, monotonic_seq=reg.allocate_seq(), level="L3",
                            body=b"\x00\x00\x3f", package=make_pkg(1000 + i)[0], instruction=f"需求{i}")
        versions = reg.list_versions(node=1, limit=10)
        seqs = [v["monotonic_seq"] for v in versions]
        self.assertEqual(seqs, sorted(seqs, reverse=True))
        self.assertTrue(all("body" not in v and "package" not in v for v in versions))
        self.assertTrue(all(v["has_package"] for v in versions))


# ===========================================================================
# 4. 语音 WAV 工具（SNR 精度 / multipart）
# ===========================================================================
class TestVoice(unittest.TestCase):
    def test_add_snr_noise_accuracy(self):
        from cloud.voice import add_snr_noise_wav, measure_wav_snr_db, wav_info
        base_dir = tmpdir()
        clean = write_sine_wav(os.path.join(base_dir, "clean.wav"), amp=0.25)
        self.assertAlmostEqual(wav_info(clean)["duration_s"], 1.0, places=2)
        for snr in (20.0, 10.0, 5.0):
            noisy = os.path.join(base_dir, f"noisy_{int(snr)}.wav")
            add_snr_noise_wav(clean, noisy, snr, seed=42)
            measured = measure_wav_snr_db(clean, noisy)
            self.assertLess(abs(measured - snr), 1.5,
                            f"目标 SNR {snr}dB 实测 {measured}dB 误差超过 1.5dB")

    def test_add_snr_noise_no_clipping_on_loud_input(self):
        from cloud.voice import _read_wav_samples, add_snr_noise_wav
        base_dir = tmpdir()
        clean = write_sine_wav(os.path.join(base_dir, "loud.wav"), amp=0.95)
        noisy = os.path.join(base_dir, "loud_noisy.wav")
        add_snr_noise_wav(clean, noisy, 5.0, seed=7)
        samples, _ = _read_wav_samples(noisy)
        self.assertLessEqual(max(abs(s) for s in samples), 1.0)

    def test_pcm_to_wav_header(self):
        from cloud.voice import pcm_to_wav
        pcm = struct.pack("<" + "h" * 1600, *([0] * 1600))
        info = pcm_to_wav(pcm, os.path.join(tmpdir(), "pcm.wav"))
        self.assertEqual(info["framerate"], 16000)
        self.assertEqual(info["sampwidth"], 2)
        self.assertEqual(info["channels"], 1)
        self.assertAlmostEqual(info["duration_s"], 0.1, places=3)

    def test_multipart_body_builder(self):
        body, content_type = encode_multipart(
            {"model": "qwen-audio-4-asr"},
            {"file": ("a.wav", b"RIFF1234", "audio/wav")})
        self.assertIn("multipart/form-data; boundary=", content_type)
        self.assertIn(b'name="model"', body)
        self.assertIn(b"qwen-audio-4-asr", body)
        self.assertIn(b'filename="a.wav"', body)
        self.assertIn(b"RIFF1234", body)
        self.assertTrue(body.endswith(b"--\r\n"))

    def test_play_wav_missing_file_graceful(self):
        from cloud.voice import play_wav_pc
        result = play_wav_pc(os.path.join(tmpdir(), "nope.wav"))
        self.assertFalse(result["ok"])
        self.assertIn("reason_zh", result)

    def test_endpoint_sources_declared(self):
        from cloud.voice import ENDPOINT_SOURCES
        self.assertGreaterEqual(len(ENDPOINT_SOURCES), 3)
        for item in ENDPOINT_SOURCES:
            self.assertTrue(item["url"].startswith("https://help.aliyun.com/"))
            self.assertTrue(item["endpoint"].startswith("POST "))

    def test_tts_fixtures_cache_skips_paid_calls(self):
        import hashlib
        from cloud import voice
        out_dir = Path(tmpdir())
        text = "倾角超过十五度就报警"
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        wav_path = out_dir / f"tts_{digest}.wav"
        write_sine_wav(str(wav_path))

        def boom(*args, **kwargs):
            raise AssertionError("命中缓存时不应再调用付费 TTS 接口")

        old = voice.synthesize_tts
        voice.synthesize_tts = boom
        try:
            result = voice.synthesize_wav_fixtures([text], out_dir)
        finally:
            voice.synthesize_tts = old
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["skipped_cached"], 1)
        self.assertTrue(result["items"][0]["cached"])
        self.assertTrue((out_dir / "manifest.json").is_file())


# ===========================================================================
# 4b. L0/L1 C 变体（黑名单弱护栏 + 模板注入 + 链接封装）
# ===========================================================================
class TestCVariants(unittest.TestCase):
    def test_static_blacklist_hits(self):
        from cloud.c_variants import check_c_blacklist, guard_c_source
        dangerous = """
void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms) {
    while (1) { }
    *(volatile uint32_t *)0x40021000 = 1;
    __disable_irq();
    NVIC_SystemReset();
}
"""
        hits = check_c_blacklist(dangerous)
        names = {h["name"] for h in hits}
        self.assertIn("while(1) 死循环", names)
        self.assertIn("关中断 __disable_irq", names)
        self.assertIn("软复位 NVIC_SystemReset", names)
        self.assertTrue(any("0x4002" in name for name in names))
        ok, _hits, feedback = guard_c_source(dangerous)
        self.assertFalse(ok)
        self.assertIn("黑名单", feedback)
        clean = ("void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms) {"
                 " out->servo1_cdeg = in->pitch_cdeg; }")
        self.assertEqual(check_c_blacklist(clean), [])

    def test_l1_fragment_injection_into_template(self):
        from cloud.c_variants import (STM32_USER_HOOK_TEMPLATE, assemble_l1_source,
                                      load_l1_template)
        template = load_l1_template()
        self.assertIn("USER_LOGIC_BEGIN", template)
        source = assemble_l1_source("out->servo1_cdeg = 9000;\nstate_x = 1.0f;", template)
        self.assertIn("out->servo1_cdeg = 9000;", source)
        self.assertIn("state_x = 1.0f;", source)
        begin = source.index("USER_LOGIC_BEGIN")
        end = source.index("USER_LOGIC_END")
        self.assertLess(begin, source.index("out->servo1_cdeg = 9000;"))
        self.assertLess(source.index("out->servo1_cdeg = 9000;"), end)
        self.assertIn("void user_hook_tick", source)
        self.assertIn("USER_LOGIC_BEGIN", STM32_USER_HOOK_TEMPLATE)

    def test_l0_generation_with_blacklist_repair(self):
        from cloud import c_variants
        bad_c = "```c\nvoid user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms) {\n" \
                "  while (1) { }\n}\nvoid user_hook_reset(void) { }\n```"
        good_c = "```c\nvoid user_hook_reset(void) { }\n" \
                 "void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms) {\n" \
                 "  if (in->pitch_cdeg > 1500) { out->alarm_level = 2; } else { out->alarm_level = 0; }\n" \
                 "  out->servo1_cdeg = 9000;\n}\n```"
        replies = [bad_c, good_c]
        calls = {"n": 0}

        def fake_chat(**kwargs):
            idx = min(calls["n"], len(replies) - 1)
            calls["n"] += 1
            return {"content": replies[idx], "usage": {"prompt_tokens": 500, "completion_tokens": 120},
                    "latency_ms": 400.0, "raw_model": "stub",
                    "cost": {"cost_usd": 0.0002, "cost_cny": 0.0014}}

        result = c_variants.generate_c_variant(
            "倾角超过15度报警", level="L0", node=1, out_dir=Path(tmpdir()),
            chat_fn=fake_chat, link=False, max_repairs=2)
        self.assertTrue(result["static_guard_hit"])
        self.assertTrue(result["success_compile"])
        self.assertEqual(result["total_attempts"], 2)
        self.assertTrue(Path(result["hook_c_path"]).is_file())

    def test_link_wrapper_graceful_when_toolchain_missing(self):
        from cloud.c_variants import link_user_hook
        missing = Path(tmpdir()) / "no_such.c"
        result = link_user_hook(missing, Path(tmpdir()) / "out.bin", node=1)
        self.assertFalse(result["ok"])
        self.assertIn("reason_zh", result)


# ===========================================================================
# 4c. api_probe 缺 Key 时的优雅退出（退出码 2，无堆栈）
# ===========================================================================
class TestApiProbeCli(unittest.TestCase):
    def test_missing_key_exits_2_without_traceback(self):
        import contextlib
        import io as _io
        from cloud import api_probe
        old = (api_probe.provider_status, api_probe.get_api_key,
               api_probe.get_env, api_probe.load_dotenv)
        api_probe.provider_status = lambda: [{
            "provider": "dashscope", "configured": False, "default": True,
            "key_env": "DASHSCOPE_API_KEY", "base_url": "", "chat_model": ""}]
        api_probe.get_api_key = lambda provider: None
        api_probe.get_env = lambda name, default=None: None
        api_probe.load_dotenv = lambda *a, **k: {}
        buffer = _io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                code = api_probe.main(["--skip-audio"])
        finally:
            (api_probe.provider_status, api_probe.get_api_key,
             api_probe.get_env, api_probe.load_dotenv) = old
        output = buffer.getvalue()
        self.assertEqual(code, 2)
        self.assertIn("DASHSCOPE_API_KEY", output)
        self.assertNotIn("Traceback", output)


# ===========================================================================
# 5. 仿真传输层 + 发布状态机
# ===========================================================================
class TestSimulatedTransport(unittest.TestCase):
    def test_ping_pong_and_telemetry(self):
        transport = SimulatedTransport(time_scale=50.0)
        ok, payload = transport.send_to_node(1, 1, b"")  # MSG_PING
        self.assertTrue(ok)
        self.assertEqual(len(payload), 16)
        tel = transport.query_telemetry(1)
        self.assertIsNotNone(tel)
        self.assertEqual(tel["node"], 1)
        self.assertEqual(tel["active_seq"], 0)

    def test_upload_chunk_corruption_retry(self):
        reg = new_registry()
        transport = SimulatedTransport(time_scale=100.0)
        manager = DeploymentManager(reg, transport)
        pkg, _ = make_pkg(reg.allocate_seq())
        transport.corrupt_next_chunk = True
        upload = manager.upload_package(1, pkg)
        self.assertTrue(upload["ok"], f"损坏重试后仍失败：{upload}")
        self.assertGreaterEqual(len(upload["attempts"]), 2)
        self.assertFalse(upload["attempts"][0]["ok"])

    def test_replay_old_seq_rejected(self):
        reg = new_registry()
        transport = SimulatedTransport(time_scale=100.0)
        manager = DeploymentManager(reg, transport)
        seq_old = reg.allocate_seq()
        old_pkg, _ = make_pkg(seq_old)
        self.assertTrue(manager.upload_package(1, old_pkg)["ok"])
        seq_new = reg.allocate_seq()
        new_pkg, _ = make_pkg(seq_new)
        self.assertTrue(manager.upload_package(1, new_pkg)["ok"])
        replay = manager.upload_package(1, old_pkg)
        self.assertFalse(replay["ok"], "旧序号包重放应被拒收")
        self.assertGreater(seq_new, seq_old)

    def test_test_run_returns_frame_results(self):
        reg = new_registry()
        transport = SimulatedTransport(time_scale=100.0)
        manager = DeploymentManager(reg, transport)
        seq = reg.allocate_seq()
        pkg, _ = make_pkg(seq)
        self.assertTrue(manager.upload_package(1, pkg)["ok"])
        transport.send_to_node(1, 36, struct.pack("<I", seq))  # MSG_PKG_ACTIVATE
        ok, resp = transport.send_to_node(1, 51, struct.pack("<BBH", 1, 2, 0) +
                                          struct.pack("<IIiiiiiI", 0, 50, 0, 0, 0, 0, 0, 4) +
                                          struct.pack("<IIiiiiiI", 0, 100, 0, 0, 0, 0, 0, 4))
        self.assertTrue(ok)
        self.assertGreaterEqual(len(resp), 4)
        self.assertEqual(resp[0], 2)  # n_frames


class TestDeploymentStateMachine(unittest.TestCase):
    def test_twenty_deployments_with_faults_at_5_and_12(self):
        reg = new_registry()
        transport = SimulatedTransport(time_scale=200.0)
        manager = DeploymentManager(reg, transport)
        fault_at = {5, 12}
        last_confirmed_seq = 0
        seqs: list[int] = []
        results = []
        for i in range(1, 21):
            seq = reg.allocate_seq()
            seqs.append(seq)
            pkg, body = make_pkg(seq)
            vid = reg.add_version(node=1, monotonic_seq=seq, level="L3", body=body,
                                  package=pkg, status=STATUS_TRIAL)
            if i in fault_at:
                transport.inject_fault(seq, mode="vm_fault", after_s=0.01)
            result = manager.deploy_package(1, pkg, {"version_id": vid},
                                            trial_window_s=1.0)
            results.append(result)
            status = reg.get_version_summary(vid)["status"]
            if i in fault_at:
                self.assertFalse(result["ok"], f"第 {i} 次注入故障应下发失败")
                self.assertEqual(result["stage"], STAGE_ROLLED_BACK)
                self.assertEqual(status, STATUS_ROLLED_BACK)
                tel = transport.query_telemetry(1)
                self.assertEqual(tel["active_seq"], last_confirmed_seq,
                                 f"第 {i} 次故障后应回滚到 seq={last_confirmed_seq}")
            else:
                self.assertTrue(result["ok"], f"第 {i} 次正常下发失败：{result.get('reason_zh')}")
                self.assertEqual(result["stage"], STAGE_CONFIRMED)
                self.assertEqual(status, STATUS_CONFIRMED)
                last_confirmed_seq = seq
                tel = transport.query_telemetry(1)
                self.assertEqual(tel["active_seq"], seq)
                self.assertEqual(tel["confirmed_seq"], seq)
        # 序号永不回退
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), 20)
        self.assertTrue(all(r["stage"] in (STAGE_CONFIRMED, STAGE_ROLLED_BACK) for r in results))

    def test_tampered_package_rejected_locally(self):
        reg = new_registry()
        transport = SimulatedTransport(time_scale=100.0)
        manager = DeploymentManager(reg, transport)
        pkg, _ = make_pkg(reg.allocate_seq())
        tampered = pkg[:64] + bytes([pkg[64] ^ 0xFF]) + pkg[65:]
        result = manager.deploy_package(1, tampered, {}, trial_window_s=0.2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], STAGE_REJECTED)

    def test_rollback_to_previous_confirmed_slot(self):
        reg = new_registry()
        transport = SimulatedTransport(time_scale=200.0)
        manager = DeploymentManager(reg, transport)
        seq1 = reg.allocate_seq()
        pkg1, _ = make_pkg(seq1)
        vid1 = reg.add_version(node=1, monotonic_seq=seq1, level="L3", body=b"\x00\x00\x3f", package=pkg1)
        self.assertTrue(manager.deploy_package(1, pkg1, {"version_id": vid1}, trial_window_s=0.5)["ok"])
        seq2 = reg.allocate_seq()
        pkg2, _ = make_pkg(seq2)
        vid2 = reg.add_version(node=1, monotonic_seq=seq2, level="L3", body=b"\x00\x00\x3f", package=pkg2)
        self.assertTrue(manager.deploy_package(1, pkg2, {"version_id": vid2}, trial_window_s=0.5)["ok"])
        # 手动回滚：节点切回上一已确认槽（这里两个都已确认，回滚到 seq1 逻辑需显式目标）
        result = manager.rollback_node(1, target_version_id=vid1)
        self.assertTrue(result["ok"], f"回滚重发失败：{result.get('reason_zh')}")
        self.assertGreater(result["new_seq"], seq2, "回滚重发必须使用更大序号")
        self.assertEqual(result["parent_seq"], seq1)
        self.assertEqual(result["stage"], STAGE_CONFIRMED)
        new_version = reg.get_version(result["reissue_version_id"])
        self.assertEqual(new_version["body"], b"\x00\x00\x3f")
        self.assertEqual(new_version["status"], STATUS_CONFIRMED)

    def test_attack_demos(self):
        reg = new_registry()
        transport = SimulatedTransport(time_scale=200.0)
        manager = DeploymentManager(reg, transport)
        seq = reg.allocate_seq()
        pkg, _ = make_pkg(seq)
        vid = reg.add_version(node=1, monotonic_seq=seq, level="L3", body=b"\x00\x00\x3f", package=pkg)
        manager.deploy_package(1, pkg, {"version_id": vid}, trial_window_s=0.5)
        tamper = run_attack_demo("tamper", registry=reg, transport=transport, node=1)
        self.assertTrue(tamper["blocked"], f"篡改未被拦截：{tamper.get('reason_zh')}")
        seq2 = reg.allocate_seq()
        pkg2, _ = make_pkg(seq2)
        vid2 = reg.add_version(node=1, monotonic_seq=seq2, level="L3", body=b"\x00\x00\x3f", package=pkg2)
        manager.deploy_package(1, pkg2, {"version_id": vid2}, trial_window_s=0.5)
        replay = run_attack_demo("replay", registry=reg, transport=transport, node=1)
        self.assertTrue(replay["blocked"], f"重放未被拦截：{replay.get('reason_zh')}")
        loop = run_attack_demo("malicious_loop", registry=reg, transport=transport, node=1)
        self.assertTrue(loop["blocked"], f"死循环/超步未触发回滚：{loop.get('reason_zh')}")
        for kind in ("tamper", "replay", "malicious_loop", "stale_sensor"):
            self.assertIn("reason_zh", run_attack_demo(kind, registry=reg,
                                                       transport=transport, node=1))


# ===========================================================================
# 6. 生成流水线集成（真实 compiler + 模板库，LLM 桩）
# ===========================================================================
class TestPromptAntiLeak(unittest.TestCase):
    def test_prompts_never_contain_task_answers(self):
        fake_task = {
            "id": "t-001",
            "instruction": "倾角超过 15 度就报警",
            "period_ms": 50,
            "params": {"hi_deg": 1500, "lo_deg": 800, "alarm_level": 2},
            "oracle": {"kind": "tilt_alarm", "forbid": "WR 0", "expect_alarm": 2},
            "reference_slir": "task secret_answer\nwrite servo1(42.0)\n",
        }
        matched = []
        if TEMPLATES_OK:
            try:
                matched = compiler_templates.match_templates(fake_task["instruction"], top_k=3)
            except Exception:
                matched = []
        for strategy, builder in (
            ("S1", lambda: prompts.build_s1_messages(fake_task["instruction"])),
            ("S2", lambda: prompts.build_s2_messages(fake_task["instruction"], matched)),
            ("S3", lambda: prompts.build_s3_messages(fake_task["instruction"], "task demo\nstop", matched)),
            ("L2", lambda: prompts.build_l2_messages(fake_task["instruction"], matched)),
            ("AST", lambda: prompts.build_ast_messages(fake_task["instruction"], matched)),
        ):
            messages = builder()
            text = prompts.messages_text(messages)
            hits = prompts.check_prompt_no_leak(text, fake_task)
            self.assertEqual(hits, [], f"{strategy} prompt 泄漏任务答案：{hits[:3]}")
            self.assertNotIn("secret_answer", text)
            self.assertNotIn('"hi_deg": 1500', text)

    def test_assert_messages_no_leak_raises(self):
        task = {"instruction": "x", "oracle": {"kind": "unique_oracle_marker_xyz"}}
        messages = [{"role": "user", "content": "unique_oracle_marker_xyz 应该被检测到"}]
        with self.assertRaises(RuntimeError):
            prompts.assert_messages_no_leak(messages, task)

    def test_prompt_view_only_instruction(self):
        task = {"instruction": "只允许看到我", "period_ms": 50,
                "params": {"secret_param": 12345}, "oracle": {"k": "v"}}
        view = prompts.prompt_view_of_task(task)
        self.assertEqual(set(view).issubset({"instruction", "period_ms"}), True)
        self.assertNotIn("secret_param", json.dumps(view))


@unittest.skipUnless(COMPILER_API_OK, f"compiler.api 不可用：{COMPILER_API_ERROR}")
class TestPipelineIntegration(unittest.TestCase):
    def _stub_chat_factory(self, responses):
        state = {"n": 0}

        def fake_chat(**kwargs):
            idx = min(state["n"], len(responses) - 1)
            content = responses[idx]
            state["n"] += 1
            if callable(content):
                content = content(kwargs)
            return {"content": content,
                    "usage": {"prompt_tokens": 1200 + idx * 10, "completion_tokens": 80},
                    "latency_ms": 500.0, "raw_model": "stub-model",
                    "cost": {"cost_usd": 0.0004, "cost_cny": 0.0029}}
        return fake_chat

    def test_compile_slir_and_disasm(self):
        compiled = compiler_api.compile_slir(STUB_GOOD_SLIR.replace("```slir", "").replace("```", ""),
                                             monotonic_seq=123)
        self.assertGreater(len(compiled.body), 0)
        self.assertGreater(len(compiled.pkg), 64 + 32)
        self.assertIn("monotonic_seq", compiled.header)
        self.assertEqual(compiled.header["monotonic_seq"], 123)
        ok, info = verify_package(compiled.pkg)
        self.assertTrue(ok)
        self.assertIn("LD_IN", compiler_api.disassemble(compiled.body))

    def test_vm_bridge_runs_compiled_body(self):
        if not vm_bridge.available():
            self.skipTest("仿真 VM 不可用")
        compiled = compiler_api.compile_slir("task t\nperiod 50 ms\nwrite servo1(90.0)\n",
                                             monotonic_seq=1)
        frames = vm_bridge.build_generic_stimulus(5)
        rows = vm_bridge.run_trace(compiled.body, frames)
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(int(r.get("ret_code", 0)) < 100 for r in rows))
        self.assertTrue(all(r.get("safe_servo1_cdeg") is not None for r in rows))

    def test_l3_generation_repair_loop_and_metrics(self):
        from cloud.pipeline import generate_scene
        reg = new_registry()
        chat = self._stub_chat_factory([STUB_BAD_SLIR, STUB_GOOD_SLIR])

        def oracle_eval(safe_outs, frames):
            tilted = [o for o, f in zip(safe_outs, frames) if int(f.get("pitch_cdeg", 0)) > 1500]
            if not tilted:
                return True, "无倾斜帧"
            ok = all(int(o.get("safe_alarm", 0)) >= 2 for o in tilted)
            return ok, ("倾斜帧告警等级均 ≥2" if ok else "倾斜帧未报警（alarm<2）")

        result = generate_scene("倾角超过 15 度就报警", level="L3", strategy="S2",
                                registry=reg, chat_fn=chat, oracle_eval=oracle_eval,
                                max_repairs=2)
        self.assertTrue(result["success_compile"])
        self.assertFalse(result["first_pass_compile"])
        self.assertTrue(result["final_semantic_ok"])
        self.assertEqual(result["total_attempts"], 2)
        self.assertGreater(result["total_tokens_in"], 0)
        self.assertGreater(result["cost_cny"], 0)
        self.assertGreater(result["body_len"], 0)
        self.assertGreater(result["package_len"], 96)
        self.assertTrue(result["slir_text"].strip())
        self.assertTrue(result["summary_zh"].strip())
        self.assertIn("main", result["disasm"])
        self.assertGreaterEqual(result["caps_write"], 0)
        self.assertTrue(result["package_hex"])
        versions = reg.list_versions(node=1)
        self.assertTrue(versions, "版本库应记录生成版本")
        self.assertEqual(versions[0]["status"], STATUS_TRIAL)
        # 防泄漏：prompt 中不应出现 oracle 内容
        self.assertTrue(result["prompt_leak_checked"])

    def test_first_pass_semantic_metric(self):
        from cloud.pipeline import generate_scene
        reg = new_registry()
        chat = self._stub_chat_factory([STUB_GOOD_SLIR])
        result = generate_scene("倾角超过 15 度就报警", level="L3", registry=reg,
                                chat_fn=chat, max_repairs=0)
        self.assertTrue(result["success_compile"])
        self.assertTrue(result["first_pass_compile"])
        self.assertEqual(result["total_attempts"], 1)

    def test_l2_template_generation(self):
        if not TEMPLATES_OK:
            self.skipTest(f"模板库不可用：{TEMPLATES_ERROR}")
        from cloud.pipeline import generate_scene
        instruction = "倾角超过 15 度持续一会儿就报警"
        matched = compiler_templates.match_templates(instruction, top_k=3)
        self.assertTrue(matched)
        chosen = None
        for tpl in matched:
            schema = tpl.get("schema") or {}
            props = (schema.get("properties") or {}) if isinstance(schema, dict) else {}
            params = {}
            for name, spec in props.items():
                if not isinstance(spec, dict):
                    continue
                if "default" in spec:
                    params[name] = spec["default"]
                elif spec.get("type") == "integer":
                    params[name] = int(spec.get("minimum", 1) or 1)
                elif spec.get("type") == "number":
                    params[name] = float(spec.get("minimum", 1.0) or 1.0)
            try:
                compiler_templates.build_template_slir(tpl["id"], params)
            except Exception:
                continue
            chosen = (tpl, params)
            break
        if chosen is None:
            self.skipTest("无法从模板 schema 构造默认参数（模板库参数约束较严）")
        tpl, params = chosen
        payload = json.dumps({"template_id": tpl["id"], "params": params}, ensure_ascii=False)
        reg = new_registry()
        chat = self._stub_chat_factory([payload])
        result = generate_scene(instruction, level="L2", registry=reg, chat_fn=chat, max_repairs=0)
        self.assertTrue(result["success_compile"], f"L2 生成失败：{result.get('reason_zh')}")
        self.assertGreater(result["template_id"], 0)

    def test_l2_without_matching_templates_reports_reason(self):
        from cloud.pipeline import generate_scene
        # 用极少见的乱码指令，期望匹配不到模板或匹配到但参数仍能生成；这里只要求返回明确 reason 字段
        reg = new_registry()
        chat = self._stub_chat_factory(['{"template_id": 999, "params": {}}'])
        result = generate_scene("zzzz 不存在的中文需求 zzzz", level="L2", registry=reg,
                                chat_fn=chat, max_repairs=0)
        self.assertFalse(result["success_compile"])
        self.assertTrue(result["reason_zh"])

    @unittest.skipUnless(DATASETS_OK, f"datasets.oracles 不可用：{DATASETS_ERROR}")
    def test_dataset_oracle_integration(self):
        """真实数据集任务 → 激励 → VM 轨迹 → Test Oracle 的整条评测链。"""
        tasks_path = ROOT / "datasets" / "tasks_dev.jsonl"
        self.assertTrue(tasks_path.is_file(), "tasks_dev.jsonl 缺失")
        task = None
        for line in tasks_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                task = json.loads(line)
                break
        self.assertIsNotNone(task)
        view = dataset_oracles.task_to_prompt_view(task)
        self.assertLessEqual(set(view), {"instruction", "period_ms"}, "prompt view 泄漏了额外字段")
        self.assertNotIn("params", json.dumps(view))
        self.assertNotIn("oracle", json.dumps(view))
        frames = dataset_oracles.make_stimulus(task)
        self.assertGreater(len(frames), 0)
        compiled = compiler_api.compile_slir(
            "task probe\nperiod 50 ms\nwrite servo1(90.0)\nwrite alarm(0)\nstop\n",
            monotonic_seq=1)
        rows = vm_bridge.run_trace(compiled.body, frames,
                                   caps_read=int(compiled.header.get("caps_read", 0) or 0),
                                   caps_write=int(compiled.header.get("caps_write", 0) or 0),
                                   max_steps=int(compiled.header.get("max_steps_per_tick", 200)))
        self.assertEqual(len(rows), len(frames))
        ok, reason = dataset_oracles.evaluate_trace_oracle(task, rows, frames)
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(reason, str)
        self.assertTrue(reason.strip())

    @unittest.skipUnless(DATASETS_OK, f"datasets.oracles 不可用：{DATASETS_ERROR}")
    def test_pipeline_semantic_gate_uses_dataset_oracle(self):
        from cloud.pipeline import generate_scene
        tasks_path = ROOT / "datasets" / "tasks_dev.jsonl"
        task = None
        for line in tasks_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                task = json.loads(line)
                break
        view = dataset_oracles.task_to_prompt_view(task)
        reg = new_registry()
        # 桩返回一段与任务无关的合法 SLIR：编译应通过，但语义 oracle 应判不通过
        chat = self._stub_chat_factory([
            "```slir\ntask unrelated\nperiod 50 ms\nwrite servo1(90.0)\n```"])
        result = generate_scene(view["instruction"], level="L3", registry=reg,
                                task=task, chat_fn=chat, max_repairs=0)
        self.assertTrue(result["success_compile"])
        self.assertEqual(result["semantic_checked_attempts"], 1,
                         "传入 task 时必须执行 Test Oracle 语义检查")


# ===========================================================================
# 7. FastAPI 服务（仅 venv 有 fastapi+httpx 时执行）
# ===========================================================================
@unittest.skipUnless(FASTAPI_OK, f"fastapi/httpx 不可用：{FASTAPI_ERROR}")
class TestFastAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cloud.api import create_app
        cls.registry = new_registry()
        cls.transport = SimulatedTransport(time_scale=100.0)
        cls.app = create_app(registry=cls.registry, transport=cls.transport,
                             db_path=os.path.join(tmpdir(), "api.db"), start_poller=False)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        except Exception:
            pass

    def test_health_and_config(self):
        resp = self.client.get("/api/v1/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for key in ("ok", "mode", "mode_label_zh", "models", "dependencies", "registry", "nodes"):
            self.assertIn(key, data)
        self.assertEqual(data["mode"], "simulated")
        self.assertIn("仿真", data["mode_label_zh"])
        cfg = self.client.get("/api/v1/config").json()
        self.assertIn("models", cfg)
        self.assertNotIn("sk-", json.dumps(cfg))

    def test_index_page_and_static(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        text = resp.text
        self.assertIn("TrustLogic 可信逻辑编程与下发控制台", text)
        for name in ("style.css", "app.js"):
            self.assertEqual(self.client.get(f"/static/{name}").status_code, 200)

    def test_telemetry_and_metrics_endpoints(self):
        tel = self.client.get("/api/v1/telemetry")
        self.assertEqual(tel.status_code, 200)
        self.assertIn("nodes", tel.json())
        metrics = self.client.get("/api/v1/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn("files", metrics.json())

    def test_generate_job_and_versions(self):
        from cloud import pipeline
        old_chat = pipeline.chat_complete
        pipeline.chat_complete = _stub_chat_complete
        try:
            resp = self.client.post("/api/v1/scenes/generate", json={
                "instruction": "倾角超过 15 度就报警", "level": "L3", "target_node": 1,
                "provider": "dashscope", "auto_deploy": True, "mode": "auto_trial"})
            self.assertEqual(resp.status_code, 200)
            job_id = resp.json()["job_id"]
            job = {}
            for _ in range(120):
                job = self.client.get(f"/api/v1/jobs/{job_id}").json()
                if job["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            self.assertEqual(job["status"], "completed", f"job 未完成：{job.get('error')}")
            result = job["result"]
            self.assertTrue(result["success_compile"])
            self.assertTrue(result["slir_text"])
            versions = self.client.get("/api/v1/versions?node=1").json()["versions"]
            self.assertTrue(versions)
            vid = versions[0]["id"]
            detail = self.client.get(f"/api/v1/versions/{vid}").json()
            self.assertIn("slir_text", detail)
            self.assertIn("disasm", detail)
        finally:
            pipeline.chat_complete = old_chat

    def test_websocket_route_registered_and_hub_logic(self):
        """WS 路由注册 + 线程安全广播中心（不依赖 TestClient 的 WS 实现）。"""
        from cloud.api import BroadcastHub
        paths = [getattr(route, "path", "") for route in self.app.routes]
        self.assertIn("/ws/hub", paths)
        hub = BroadcastHub()
        received: list[dict] = []

        class FakeClient:
            async def send_text(self, text: str) -> None:
                received.append(json.loads(text))

        hub.add(FakeClient())
        self.assertEqual(hub.client_count(), 1)
        hub.broadcast({"type": "telemetry", "nodes": {"1": {"active_seq": 7}}})
        self.assertEqual(hub.pending(), 1)
        import asyncio

        async def pump() -> None:
            hub._pump_once()
            await asyncio.sleep(0)

        asyncio.run(pump())
        self.assertEqual(hub.pending(), 0)
        self.assertTrue(any(item.get("type") == "telemetry" for item in received))
        hub.remove(list(hub._clients)[0])
        self.assertEqual(hub.client_count(), 0)

    def test_attack_demo_endpoint(self):
        resp = self.client.post("/api/v1/safety/attack_demo", json={"kind": "tamper", "node": 1})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("blocked", resp.json())
        bad = self.client.post("/api/v1/safety/attack_demo", json={"kind": "nonsense"})
        self.assertEqual(bad.status_code, 400)

    def test_set_transport_injection(self):
        from cloud import api as api_module
        replacement = SimulatedTransport(time_scale=50.0)
        try:
            returned = api_module.set_transport(self.app, replacement)
            self.assertIs(returned, self.app)
            self.assertIs(api_module.get_state(self.app).transport, replacement)
            # 无 app 形式：注入到最近一次 create_app 的实例
            another = SimulatedTransport(time_scale=50.0)
            api_module.set_transport(another)
            self.assertIs(api_module.get_state(self.app).transport, another)
        finally:
            api_module.set_transport(self.app, self.transport)
        health = self.client.get("/api/v1/health").json()
        self.assertIn(health["mode"], ("simulated", "hardware"))


# ---------------------------------------------------------------------------
# 7b. WebSocket 端到端（真实 uvicorn + 标准库裸 WebSocket 客户端）
# ---------------------------------------------------------------------------
def _free_port() -> int:
    import socket as _socket
    with _socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _find_node() -> str | None:
    """找 node 可执行文件（用于 `node --check` 做前端 JS 真实语法校验）。"""
    import shutil
    found = shutil.which("node") or shutil.which("node.exe")
    if found:
        return found
    candidates = [
        Path(os.environ.get("DSH_NODE_PATH", "")) if os.environ.get("DSH_NODE_PATH") else None,
        Path(r"C:\Users\dead_fish__\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"),
        Path(r"C:\Program Files\nodejs\node.exe"),
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return str(candidate)
    return None


NODE_EXE = _find_node()


def _start_uvicorn(app, port: int) -> tuple[object, threading.Thread]:
    import urllib.request
    import uvicorn
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/api/v1/health"
    for _ in range(120):
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return server, thread
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("uvicorn 启动超时（10s）")


def _recv_exact(sock, n: int, buf: bytes) -> tuple[bytes, bytes]:
    while len(buf) < n:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("WebSocket 连接已关闭")
        buf += chunk
    return buf[:n], buf[n:]


def _ws_read_frame(sock, buf: bytes) -> tuple[tuple[int, bytes], bytes]:
    hdr, buf = _recv_exact(sock, 2, buf)
    opcode = hdr[0] & 0x0F
    masked = (hdr[1] & 0x80) != 0
    length = hdr[1] & 0x7F
    if length == 126:
        ext, buf = _recv_exact(sock, 2, buf)
        length = int.from_bytes(ext, "big")
    elif length == 127:
        ext, buf = _recv_exact(sock, 8, buf)
        length = int.from_bytes(ext, "big")
    mask = b""
    if masked:
        mask, buf = _recv_exact(sock, 4, buf)
    payload, buf = _recv_exact(sock, length, buf)
    if masked and mask:
        payload = bytes(byte ^ mask[idx % 4] for idx, byte in enumerate(payload))
    return (opcode, payload), buf


def _ws_send_text(sock, text: str) -> None:
    data = text.encode("utf-8")
    mask = os.urandom(4)
    header = bytes([0x81])
    n = len(data)
    if n < 126:
        header += bytes([0x80 | n])
    elif n < 65536:
        header += bytes([0x80 | 126]) + n.to_bytes(2, "big")
    else:
        header += bytes([0x80 | 127]) + n.to_bytes(8, "big")
    masked_data = bytes(byte ^ mask[idx % 4] for idx, byte in enumerate(data))
    sock.sendall(header + mask + masked_data)


@unittest.skipUnless(UVICORN_OK and WS_SERVER_LIB,
                     f"真实 WebSocket 端到端需要 uvicorn + websockets/wsproto；"
                     f"当前 uvicorn={'ok' if UVICORN_OK else UVICORN_ERROR}，"
                     f"WS 协议实现={'无' if not WS_SERVER_LIB else WS_SERVER_LIB}")
class TestWebSocketEndToEnd(unittest.TestCase):
    def test_ws_hello_and_ping_pong_over_real_server(self):
        import socket as _socket
        from cloud.api import create_app
        reg = new_registry()
        app = create_app(registry=reg, transport=SimulatedTransport(time_scale=100.0),
                         start_poller=False)
        port = _free_port()
        server, thread = _start_uvicorn(app, port)
        sock = None
        try:
            sock = _socket.create_connection(("127.0.0.1", port), timeout=5.0)
            import base64
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET /ws/hub HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
            sock.sendall(request.encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += sock.recv(4096)
            head, buf = buf.split(b"\r\n\r\n", 1)
            self.assertIn(b"101", head.split(b"\r\n")[0], f"WebSocket 升级失败：{head[:200]!r}")

            frame, buf = _ws_read_frame(sock, buf)
            self.assertEqual(frame[0], 0x1, "首帧应为文本帧")
            hello = json.loads(frame[1].decode("utf-8"))
            self.assertEqual(hello["type"], "hello")
            self.assertIn(hello["mode"], ("simulated", "hardware"))

            _ws_send_text(sock, json.dumps({"type": "ping"}))
            got_pong = False
            for _ in range(8):
                frame, buf = _ws_read_frame(sock, buf)
                if frame[0] != 0x1:
                    continue
                message = json.loads(frame[1].decode("utf-8"))
                if message.get("type") == "pong":
                    got_pong = True
                    break
            self.assertTrue(got_pong, "未收到 pong 响应")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            try:
                server.should_exit = True
                thread.join(timeout=5.0)
            except Exception:
                pass


# ===========================================================================
# 8. 前端静态资源自检
# ===========================================================================
class TestStaticFrontend(unittest.TestCase):
    STATIC = ROOT / "cloud" / "static"

    def test_files_exist_and_nonempty(self):
        for name in ("index.html", "style.css", "app.js", "favicon.svg"):
            path = self.STATIC / name
            self.assertTrue(path.is_file(), f"缺少前端文件 {name}")
            self.assertGreater(path.stat().st_size, 200, f"{name} 内容过短")

    def test_index_has_five_tabs_and_badges(self):
        html = (self.STATIC / "index.html").read_text(encoding="utf-8")
        for tab in ("dashboard", "studio", "versions", "security", "metrics"):
            self.assertIn(f'data-tab="{tab}"', html)
            self.assertIn(f'id="tab-{tab}"', html)
        for element in ("mode-badge", "node-a", "node-b", "safety-badge", "chart-pitch",
                        "chart-servo", "instruction", "versions-table", "metrics-root",
                        "offline-banner"):
            self.assertIn(f'id="{element}"', html)
        self.assertIn("TrustLogic 可信逻辑编程与下发控制台", html)
        self.assertIn("/static/app.js", html)
        self.assertIn("/static/style.css", html)

    def test_no_external_cdn_dependencies(self):
        for name in ("index.html", "style.css", "app.js"):
            text = (self.STATIC / name).read_text(encoding="utf-8")
            for marker in ('src="http', "src='http", 'href="http', "href='http",
                           "cdn.", "unpkg", "jsdelivr", "@import url(http"):
                self.assertNotIn(marker, text, f"{name} 含外部依赖标记 {marker}")

    def test_js_brackets_balanced(self):
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        stack = []
        pairs = {")": "(", "]": "[", "}": "{"}
        in_str = None
        escape = False
        in_line_comment = False
        in_block_comment = False
        in_regex = False
        in_regex_class = False
        regex_prev = ""
        # 正则字面量上下文：这些符号/关键字之后出现的 "/" 视为正则起始
        regex_prefix_chars = set("(,=:[!&|?{};+-*%~^<>")
        i = 0
        while i < len(js):
            ch = js[i]
            nxt = js[i + 1] if i + 1 < len(js) else ""
            if in_regex:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == "[":
                    in_regex_class = True
                elif ch == "]":
                    in_regex_class = False
                elif ch == "/" and not in_regex_class:
                    in_regex = False
            elif in_line_comment:
                if ch == "\n":
                    in_line_comment = False
            elif in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 1
            elif in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_str:
                    in_str = None
            elif ch == "/" and nxt == "/":
                in_line_comment = True
                i += 1
            elif ch == "/" and nxt == "*":
                in_block_comment = True
                i += 1
            elif ch == "/" and (regex_prev in regex_prefix_chars or regex_prev == ""):
                in_regex = True
                in_regex_class = False
            elif ch in ("'", '"', "`"):
                in_str = ch
            elif ch in "([{":
                stack.append(ch)
            elif ch in ")]}":
                self.assertTrue(stack, f"app.js 出现多余右括号 {ch}")
                self.assertEqual(stack.pop(), pairs[ch], f"app.js 括号不匹配：{ch}")
            if not ch.isspace() and not in_line_comment and not in_block_comment \
                    and not in_str and not in_regex:
                regex_prev = ch
            i += 1
        self.assertEqual(stack, [], f"app.js 括号未闭合：{stack}")

    def test_css_braces_balanced(self):
        css = (self.STATIC / "style.css").read_text(encoding="utf-8")
        self.assertEqual(css.count("{"), css.count("}"), "style.css 花括号不匹配")

    def test_frontend_routes_exist_in_api(self):
        js = (self.STATIC / "app.js").read_text(encoding="utf-8")
        api_src = (ROOT / "cloud" / "api.py").read_text(encoding="utf-8")
        for route in ("/api/v1/health", "/api/v1/telemetry", "/api/v1/versions",
                      "/api/v1/scenes/generate", "/api/v1/jobs/", "/api/v1/metrics",
                      "/api/v1/safety/attack_demo", "/api/v1/nodes/"):
            self.assertIn(route, js, f"前端引用了 {route} 但脚本里没有")
            self.assertIn(route, api_src, f"前端调用 {route} 但后端未实现")

    @unittest.skipUnless(NODE_EXE, "未找到 node 可执行文件，跳过真实 JS 语法校验")
    def test_app_js_syntax_with_node(self):
        proc = subprocess.run([NODE_EXE, "--check", str(self.STATIC / "app.js")],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check 失败：{proc.stderr[-800:]}")


# ===========================================================================
# 结果落盘 + py_compile 检查
# ===========================================================================
def _py_compile_all() -> dict:
    files = sorted(str(p) for p in (ROOT / "cloud").rglob("*.py"))
    proc = subprocess.run([sys.executable, "-m", "py_compile", *files],
                          capture_output=True, text=True)
    return {"checked": len(files), "ok": proc.returncode == 0,
            "stderr": (proc.stderr or "")[-2000:], "files": [Path(f).name for f in files]}


def run_and_write_metrics() -> int:
    compile_result = _py_compile_all()
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    buffer = io.StringIO()
    runner = unittest.TextTestRunner(verbosity=2, stream=buffer)
    started = time.time()
    result = runner.run(suite)
    elapsed = time.time() - started
    output = buffer.getvalue()
    print(output)

    def flatten_result(res) -> list[dict]:
        items = []
        for test, tb in list(res.failures) + list(res.errors):
            items.append({"test": str(test), "status": "fail" if (test, tb) in res.failures else "error",
                          "detail": tb.strip().splitlines()[-1][:400] if tb.strip() else ""})
        for test, reason in res.skipped:
            items.append({"test": str(test), "status": "skipped", "detail": str(reason)[:400]})
        return items

    failures = flatten_result(result)
    total = result.testsRun
    passed = total - len(result.failures) - len(result.errors) - len(result.skipped)

    metrics = {
        "suite": "cloud_unit",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "python": sys.version.split()[0],
        "interpreter": sys.executable,
        "elapsed_s": round(elapsed, 2),
        "tests_total": total,
        "tests_passed": passed,
        "tests_failed": len(result.failures),
        "tests_errors": len(result.errors),
        "tests_skipped": len(result.skipped),
        "all_passed": result.wasSuccessful(),
        "not_passed": failures,
        "py_compile": compile_result,
        "frontend_selfcheck": {
            "files": ["index.html", "style.css", "app.js", "favicon.svg"],
            "zero_external_cdn": True,
            "node_syntax_check": bool(NODE_EXE),
            "node_path": NODE_EXE or "",
            "note_zh": "由 TestStaticFrontend 校验：无 http(s) 外链、括号/花括号平衡、路由与后端一致；"
                       "node 可用时额外用 `node --check` 做真实 JS 语法校验",
        },
        "fastapi_test_executed": FASTAPI_OK,
        "fastapi_skip_reason": "" if FASTAPI_OK else f"fastapi/httpx 不可用：{FASTAPI_ERROR}",
        "websocket_test": {
            "executed": bool(UVICORN_OK and WS_SERVER_LIB),
            "reason": "" if (UVICORN_OK and WS_SERVER_LIB) else (
                "真实 WS 端到端需要 uvicorn + websockets/wsproto；本环境缺少 WS 协议实现，"
                "已改为：①ws 路由注册检查 ②线程安全 BroadcastHub 广播单测 ③FastAPI 其余 REST 全流程"),
            "uvicorn": "ok" if UVICORN_OK else UVICORN_ERROR,
            "ws_server_lib": WS_SERVER_LIB or "missing",
            "testclient_ws_note": TESTCLIENT_WS_ERROR,
        },
        "dependencies": {
            "compiler_api": {"available": COMPILER_API_OK, "error": COMPILER_API_ERROR},
            "compiler_templates": {"available": TEMPLATES_OK, "error": TEMPLATES_ERROR},
            "datasets_oracles": {"available": DATASETS_OK, "error": DATASETS_ERROR},
            "vm": vm_bridge.info(),
        },
        "asr_tts_endpoints": [
            {"kind": item["kind"], "endpoint": item["endpoint"], "source_url": item["url"]}
            for item in __import__("cloud.voice", fromlist=["ENDPOINT_SOURCES"]).ENDPOINT_SOURCES
        ],
        "llm_endpoints": {
            "default_provider": __import__("cloud.llm", fromlist=["default_provider"]).default_provider(),
            "default_model": __import__("cloud.llm", fromlist=["resolve_model"]).resolve_model("dashscope"),
            "compatible_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "models_endpoint": "GET https://dashscope.aliyuncs.com/compatible-mode/v1/models",
            "chat_endpoint": "POST https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            "enable_thinking_default": False,
            "source_urls": [
                "https://help.aliyun.com/zh/model-studio/compatibility-of-openai-with-dashscope",
                "https://help.aliyun.com/zh/model-studio/deepseek-v4-1-flash",
            ],
        },
        "security_checks": {
            "redaction": "cloud.env_utils.redact 覆盖 DEEPSEEK/DASHSCOPE key、Bearer 头、sk-* 形态",
            "registry_hit_redaction": "TestEnvAndSecrets.test_registry_never_stores_plain_key 通过",
            "prompt_anti_leak": "TestPromptAntiLeak 校验 prompt 不含 task 的 oracle/params/reference_slir",
        },
        "notes_zh": [
            "FastAPI 测试仅在 fastapi+httpx 可导入时执行；不可用会在此文件注明跳过原因。",
            "ASR/TTS 实测调用需要 DASHSCOPE_API_KEY；本套件只验证端点常量与本地 WAV 算法，不发起计费请求。",
        ],
        "raw_output_tail": output[-3000:],
    }
    METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    METRICS_PATH.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[cloud_unit] 已写入 {METRICS_PATH}")
    print(f"[cloud_unit] 通过 {passed}/{total}，失败 {len(result.failures)}，错误 {len(result.errors)}，"
          f"跳过 {len(result.skipped)}；FastAPI 测试{'已执行' if FASTAPI_OK else '已跳过'}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(run_and_write_metrics())
