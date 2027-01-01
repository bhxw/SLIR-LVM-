"""云端语音 ASR / TTS 接口与 WAV 测试集工具（纯标准库）。

**端点均来自 2026-12 官方文档核对**（端点/模型名/参数格式，未使用任何编造的 URL）：

ASR（录音文件识别，同步，**支持本地文件 Base64 Data URI**，无需公网 URL）：
* 文档：https://help.aliyun.com/zh/model-studio/non-realtime-speech-recognition-user-guide
* 端点：``POST {ASR_BASE}/services/aigc/multimodal-generation/generation``
  默认 ``https://dashscope.aliyuncs.com/api/v1``；新版控制台按业务空间给出
  ``https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1``，用 ``ASR_URL`` 覆盖。
* 模型：``qwen-audio-4-asr``（同步，结果在顶层 ``text``）/
  ``qwen-audio-3.1-asr-flash``（结果在 ``output.text``）；也支持 ``qwen3-asr-flash`` / ``fun-asr-flash-*``。
* 请求体：``input.messages[0].content=[{"type":"input_audio",
  "input_audio":{"data":"data:audio/wav;base64,..."}}]`` + ``parameters={"format":"wav","sample_rate":"16000"}``
* 备选：OpenAI 兼容 ``POST {base}/audio/transcriptions``（multipart 上传），
  用 ``ASR_TRANSCRIPTIONS_URL`` 显式开启。

TTS（语音合成，一次返回音频 URL 或 base64 音频分片）：
* 文档：https://help.aliyun.com/zh/model-studio/cosyvoice-tts-http-api
* 端点：``POST {TTS_BASE}/services/audio/tts/SpeechSynthesizer``（默认
  ``https://dashscope.aliyuncs.com/api/v1``，用 ``TTS_URL`` 覆盖）
* 模型：``cosyvoice-v3-flash``；参数 ``input={text,voice,format:"wav",sample_rate:16000}``；
  非流式返回 ``output.audio.url``（24h 有效），下载即得音频文件。

所有失败信息都经过 :func:`cloud.env_utils.redact`，绝不打印 API Key 或 Authorization 头。
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import random
import struct
import wave
from pathlib import Path
from typing import Iterable

from cloud.env_utils import get_env, redact, require_env
from cloud.llm import http as H
from cloud.llm import resolve_asr_tts_config

DEFAULT_ASR_BASE = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_TTS_BASE = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_ASR_MODEL = "qwen-audio-4-asr"
DEFAULT_TTS_MODEL = "cosyvoice-v3-flash"
DEFAULT_TTS_VOICE = "longanyang"

ASR_DOC_URL = "https://help.aliyun.com/zh/model-studio/non-realtime-speech-recognition-user-guide"
TTS_DOC_URL = "https://help.aliyun.com/zh/model-studio/cosyvoice-tts-http-api"
ENDPOINT_SOURCES = [
    {"kind": "ASR", "url": ASR_DOC_URL,
     "endpoint": "POST https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
     "models": ["qwen-audio-4-asr", "qwen-audio-3.1-asr-flash", "qwen3-asr-flash"],
     "input": "Base64 Data URI（本地文件可直接上传，无公网 URL 要求）"},
    {"kind": "ASR-fallback", "url": ASR_DOC_URL,
     "endpoint": "POST https://dashscope.aliyuncs.com/compatible-mode/v1/audio/transcriptions",
     "note": "OpenAI 兼容 multipart 上传；用 ASR_TRANSCRIPTIONS_URL 显式启用"},
    {"kind": "TTS", "url": TTS_DOC_URL,
     "endpoint": "POST https://dashscope.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer",
     "models": ["cosyvoice-v3-flash", "cosyvoice-v2"],
     "input": "JSON；非流式返回 output.audio.url，下载保存"},
]


def _dashscope_key() -> str:
    return require_env("DASHSCOPE_API_KEY")


def _asr_model(model: str | None) -> str:
    return model or get_env("TRUSTLOGIC_ASR_MODEL") or resolve_asr_tts_config()["asr_model"]


def _tts_model(model: str | None) -> str:
    return model or get_env("TRUSTLOGIC_TTS_MODEL") or resolve_asr_tts_config()["tts_model"]


def _tts_voice(voice: str | None) -> str:
    return voice or get_env("TRUSTLOGIC_TTS_VOICE") or resolve_asr_tts_config()["tts_voice"]


# ---------------------------------------------------------------------------
# WAV 基础工具
# ---------------------------------------------------------------------------

def wav_info(path: str | os.PathLike) -> dict:
    """返回 WAV 元信息（声道/位深/采样率/帧数/时长）。

    兼容云端流式 TTS 返回的 WAV 头：部分流式接口把 RIFF data chunk size 写成
    0x7fffffxx 之类的未结束占位长度，直接用声明值会算出数亿帧的假时长。
    这里用实际文件大小与 data 数据区偏移交叉校正，确保帧数与秒数真实可信。
    """
    p = Path(path)
    file_size = p.stat().st_size if p.is_file() else 0
    data_offset = None
    declared_data_bytes = None
    try:
        with open(p, "rb") as f:
            raw = f.read(65536 if file_size >= 65536 else max(64, file_size))
        idx = raw.find(b"data")
        if idx >= 4:
            declared_data_bytes = int.from_bytes(raw[idx + 4: idx + 8], "little")
            data_offset = idx + 8
    except Exception:
        pass
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        sampwidth = wav.getsampwidth()
        framerate = wav.getframerate()
        header_frames = wav.getnframes()
        nframes = header_frames
        source = "wav_header"
        bytes_per_frame = max(1, int(channels) * int(sampwidth))
        if data_offset is not None and file_size > data_offset:
            actual_data_bytes = file_size - data_offset
            if declared_data_bytes is not None and declared_data_bytes > actual_data_bytes + 1024:
                nframes = actual_data_bytes // bytes_per_frame
                source = "actual_file_data_bytes_streaming_header_corrected"
        return {
            "path": str(path), "channels": channels, "sampwidth": sampwidth,
            "framerate": framerate, "nframes": int(nframes),
            "duration_s": round(nframes / float(framerate), 4) if framerate else 0.0,
            "size_bytes": file_size, "duration_source": source,
        }


def pcm_to_wav(pcm_bytes: bytes, out_path: str | os.PathLike, *, channels: int = 1,
               sampwidth: int = 2, framerate: int = 16000) -> dict:
    """把裸 PCM 包成标准 WAV（默认 16kHz/16bit/单声道）。"""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sampwidth)
        wav.setframerate(framerate)
        wav.writeframes(pcm_bytes)
    return wav_info(out_path)


def _read_wav_samples(path: str | os.PathLike) -> tuple[list[float], dict]:
    """读 WAV 为归一化 float 采样序列（-1..1，单声道；多声道取平均）。"""
    with wave.open(str(path), "rb") as wav:
        params = {
            "channels": wav.getnchannels(), "sampwidth": wav.getsampwidth(),
            "framerate": wav.getframerate(), "nframes": wav.getnframes(),
        }
        raw = wav.readframes(wav.getnframes())
    samples: list[float] = []
    if params["sampwidth"] == 2:
        count = len(raw) // 2
        values = struct.unpack("<" + "h" * count, raw[: count * 2])
        samples = [v / 32768.0 for v in values]
    elif params["sampwidth"] == 1:
        samples = [(b - 128) / 128.0 for b in raw]
    elif params["sampwidth"] == 4:
        count = len(raw) // 4
        values = struct.unpack("<" + "i" * count, raw[: count * 4])
        samples = [v / 2147483648.0 for v in values]
    else:
        raise ValueError(f"不支持的 WAV 位深：{params['sampwidth'] * 8} bit")
    if params["channels"] > 1:
        ch = params["channels"]
        samples = [sum(samples[i:i + ch]) / ch for i in range(0, len(samples) - ch + 1, ch)]
    return samples, params


def _write_wav_samples(samples: list[float], out_path: str | os.PathLike, params: dict) -> dict:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sampwidth = params.get("sampwidth", 2)
    if sampwidth != 2:
        sampwidth = 2
    clipped = [max(-1.0, min(1.0, s)) for s in samples]
    ints = [int(round(s * 32767.0)) for s in clipped]
    data = struct.pack("<" + "h" * len(ints), *ints)
    with wave.open(str(out_path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(params.get("framerate", 16000)))
        wav.writeframes(data)
    return wav_info(out_path)


def measure_wav_snr_db(clean_path: str | os.PathLike, noisy_path: str | os.PathLike) -> float:
    """实测 SNR（dB）= 10*log10(Σs² / Σ(n)²)，用于验证加噪精度。"""
    clean, _ = _read_wav_samples(clean_path)
    noisy, _ = _read_wav_samples(noisy_path)
    n = min(len(clean), len(noisy))
    if n == 0:
        return 0.0
    sig = sum(clean[i] * clean[i] for i in range(n))
    noise = sum((noisy[i] - clean[i]) ** 2 for i in range(n))
    if noise <= 0:
        return 99.0
    if sig <= 0:
        return -99.0
    return round(10.0 * math.log10(sig / noise), 3)


def add_snr_noise_wav(in_wav: str | os.PathLike, out_wav: str | os.PathLike,
                      snr_db: float, seed: int = 0) -> None:
    """给 WAV 叠加高斯白噪声，按目标 SNR 精确计算噪声幅度，防削波（必要时整体归一化到 0.95）。"""
    samples, params = _read_wav_samples(in_wav)
    if not samples:
        _write_wav_samples([], out_wav, params)
        return
    rng = random.Random(int(seed))
    rms_signal = math.sqrt(sum(s * s for s in samples) / len(samples))
    if rms_signal <= 1e-9:
        rms_signal = 1e-3
    rms_noise_target = rms_signal / (10.0 ** (float(snr_db) / 20.0))
    noise = [rng.gauss(0.0, rms_noise_target) for _ in samples]
    mixed = [s + n for s, n in zip(samples, noise)]
    peak = max((abs(v) for v in mixed), default=0.0)
    if peak > 0.99:
        scale = 0.95 / peak
        mixed = [v * scale for v in mixed]
        # 归一化会同时缩放信号与噪声，SNR 不变（比例保持）
    _write_wav_samples(mixed, out_wav, params)


# ---------------------------------------------------------------------------
# ASR
# ---------------------------------------------------------------------------

def _extract_asr_text(data: dict) -> str:
    """从各种 DashScope ASR 响应形态里取识别文本。"""
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("text"), str) and data["text"].strip():
        return data["text"].strip()
    output = data.get("output")
    if isinstance(output, dict):
        if isinstance(output.get("text"), str) and output["text"].strip():
            return output["text"].strip()
        if isinstance(output.get("sentence"), dict):
            text = output["sentence"].get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()
        choices = output.get("choices")
        if isinstance(choices, list) and choices:
            msg = (choices[0] or {}).get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        return item["text"].strip()
            if isinstance(content, str) and content.strip():
                return content.strip()
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        content = ((choices[0] or {}).get("message") or {}).get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def transcribe_wav(wav_path: str | os.PathLike, provider: str = "dashscope",
                   model: str | None = None, *, timeout_s: float = 120.0) -> dict:
    """本地 WAV → 云端 ASR → 文本。默认走 DashScope 同步多模态接口（Base64 Data URI）。"""
    wav_path = Path(wav_path)
    if not wav_path.is_file():
        return {"ok": False, "text": "", "reason_zh": f"WAV 文件不存在：{wav_path}"}
    info = wav_info(wav_path)
    model_name = _asr_model(model)
    key = _dashscope_key()
    raw_bytes = wav_path.read_bytes()

    transcriptions_url = get_env("ASR_TRANSCRIPTIONS_URL")
    try:
        if transcriptions_url:
            # OpenAI 兼容 multipart 上传分支
            fields = {"model": model_name, "language": "zh", "response_format": "json"}
            data, raw, ctype = H.post_multipart(
                transcriptions_url, fields,
                {"file": (wav_path.name, raw_bytes, "audio/wav")},
                auth=key, timeout_s=timeout_s)
            text = str(data.get("text") or "").strip()
            return {"ok": bool(text), "text": text, "provider": provider, "model": model_name,
                    "endpoint": transcriptions_url, "kind": "openai_compatible_multipart",
                    "wav": info, "raw": redact(json.dumps(data, ensure_ascii=False))[:2000],
                    "reason_zh": "" if text else "ASR 返回为空，请检查音频内容/模型"}
        asr_url = (get_env("ASR_URL")
                   or f"{get_env('ASR_BASE', DEFAULT_ASR_BASE).rstrip('/')}"
                      "/services/aigc/multimodal-generation/generation")
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        data_uri = f"data:audio/wav;base64,{b64}"
        payload = {
            "model": model_name,
            "input": {"messages": [{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": data_uri}}]}]},
            "parameters": {"format": "wav", "sample_rate": str(info.get("framerate") or 16000)},
        }
        resp = H.post_json(asr_url, payload, auth=key, timeout_s=timeout_s)
        text = _extract_asr_text(resp)
        return {"ok": bool(text), "text": text, "provider": provider, "model": model_name,
                "endpoint": asr_url, "kind": "dashscope_multimodal_base64",
                "request_id": resp.get("request_id"), "wav": info,
                "raw": redact(json.dumps(resp, ensure_ascii=False))[:2000],
                "reason_zh": "" if text else "ASR 返回为空，请检查音频内容/模型/端点"}
    except Exception as exc:
        return {"ok": False, "text": "", "provider": provider, "model": model_name,
                "wav": info, "reason_zh": f"ASR 调用失败：{redact(str(exc))[:400]}"}


def transcribe_wav_via_base64(wav_path: str | os.PathLike, model: str | None = None,
                              **kwargs) -> dict:
    """显式走 Base64 Data URI 分支（与 :func:`transcribe_wav` 默认行为一致）。"""
    return transcribe_wav(wav_path, model=model, **kwargs)


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------

def synthesize_tts(text: str, out_wav_path: str | os.PathLike, provider: str = "dashscope",
                   model: str | None = None, voice: str | None = None, *,
                   sample_rate: int = 16000, timeout_s: float = 120.0) -> dict:
    """云端 TTS → 保存为标准 16kHz/16bit WAV。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "reason_zh": "待合成文本为空"}
    out_wav_path = Path(out_wav_path)
    model_name = _tts_model(model)
    voice_name = _tts_voice(voice)
    key = _dashscope_key()
    tts_url = get_env("TTS_URL") or (
        f"{get_env('TTS_BASE', DEFAULT_TTS_BASE).rstrip('/')}/services/audio/tts/SpeechSynthesizer")
    payload = {
        "model": model_name,
        "input": {"text": text, "voice": voice_name, "format": "wav",
                  "sample_rate": int(sample_rate)},
    }
    try:
        resp = H.post_json(tts_url, payload, auth=key, timeout_s=timeout_s)
        output = resp.get("output") or {}
        audio = output.get("audio") or {}
        url = audio.get("url")
        b64 = audio.get("data")
        if url:
            audio_bytes = H.download_binary(url, timeout_s=timeout_s)
        elif b64:
            audio_bytes = base64.b64decode(b64)
            if audio_bytes[:4] != b"RIFF":
                # 服务端返回裸 PCM → 包 WAV 头
                info = pcm_to_wav(audio_bytes, out_wav_path, channels=1, sampwidth=2,
                                  framerate=int(sample_rate))
                return {"ok": True, "path": str(out_wav_path), "model": model_name,
                        "voice": voice_name, "endpoint": tts_url, "kind": "pcm_wrapped",
                        "wav": info, "request_id": resp.get("request_id"),
                        "usage": resp.get("usage")}
        else:
            return {"ok": False, "reason_zh": f"TTS 响应缺少音频 URL/data："
                                              f"{redact(json.dumps(resp, ensure_ascii=False))[:300]}"}
        if audio_bytes[:4] != b"RIFF":
            info = pcm_to_wav(audio_bytes, out_wav_path, channels=1, sampwidth=2,
                              framerate=int(sample_rate))
            return {"ok": True, "path": str(out_wav_path), "model": model_name,
                    "voice": voice_name, "endpoint": tts_url, "kind": "pcm_wrapped",
                    "wav": info, "request_id": resp.get("request_id"),
                    "usage": resp.get("usage")}
        out_wav_path.parent.mkdir(parents=True, exist_ok=True)
        out_wav_path.write_bytes(audio_bytes)
        # 非 16kHz/16bit 时用标准库重采样不做（保持服务端参数为 16000 即可）
        return {"ok": True, "path": str(out_wav_path), "model": model_name, "voice": voice_name,
                "endpoint": tts_url, "kind": "download_url", "wav": wav_info(out_wav_path),
                "request_id": resp.get("request_id"), "usage": resp.get("usage")}
    except Exception as exc:
        return {"ok": False, "reason_zh": f"TTS 调用失败：{redact(str(exc))[:400]}"}


def synthesize_wav_fixtures(texts: Iterable[str], out_dir: str | os.PathLike, seed: int = 0,
                            *, voice: str | None = None, model: str | None = None,
                            force: bool = False) -> dict:
    """批量合成固定语音测试集：按文本 sha256 前 12 位命名 ``tts_<hash>.wav``，命中缓存就跳过（不重复花钱）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    manifest: dict = {"items": [], "model": _tts_model(model), "voice": _tts_voice(voice)}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and isinstance(existing.get("items"), list):
                manifest = existing
        except (OSError, json.JSONDecodeError):
            pass
    known = {item.get("text"): item for item in manifest.get("items", []) if isinstance(item, dict)}
    results = []
    skipped = 0
    for text in texts:
        text = (text or "").strip()
        if not text:
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        wav_path = out_dir / f"tts_{digest}.wav"
        if wav_path.is_file() and not force:
            entry = known.get(text) or {}
            item = {"text": text, "path": str(wav_path), "sha256_12": digest,
                    "duration_s": entry.get("duration_s") or wav_info(wav_path)["duration_s"],
                    "cached": True}
            results.append(item)
            skipped += 1
            continue
        synth = synthesize_tts(text, wav_path, model=model, voice=voice)
        item = {"text": text, "path": str(wav_path), "sha256_12": digest,
                "ok": synth.get("ok"), "cached": False,
                "duration_s": (synth.get("wav") or {}).get("duration_s"),
                "reason_zh": synth.get("reason_zh", "")}
        results.append(item)
        if synth.get("ok"):
            known[text] = item
    manifest["items"] = [known[t] for t in known] if known else results
    manifest["generated_at"] = __import__("time").strftime("%Y-%m-%dT%H:%M:%S")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": all(bool(item.get("ok", True)) for item in results) if results else False,
            "out_dir": str(out_dir), "manifest": str(manifest_path),
            "items": results, "count": len(results), "skipped_cached": skipped}


# ---------------------------------------------------------------------------
# PC 播放
# ---------------------------------------------------------------------------

def play_wav_pc(wav_path: str | os.PathLike) -> dict:
    """Windows 上异步播放 WAV 到默认扬声器（不阻塞服务）。"""
    wav_path = Path(wav_path)
    if not wav_path.is_file():
        return {"ok": False, "reason_zh": f"WAV 文件不存在：{wav_path}"}
    if os.name != "nt":
        return {"ok": False, "reason_zh": "PC 播放仅支持 Windows（当前平台非 nt）"}
    SND_FILENAME = 0x00020000
    SND_NODEFAULT = 0x00000002
    SND_ASYNC = 0x00000001
    flags = SND_FILENAME | SND_NODEFAULT | SND_ASYNC
    try:
        import ctypes
        winmm = ctypes.windll.winmm  # type: ignore[attr-defined]
        ok = bool(winmm.PlaySoundW(str(wav_path), None, flags))
        return {"ok": ok, "path": str(wav_path),
                "reason_zh": "" if ok else "PlaySoundW 返回失败（音频设备/格式问题）"}
    except Exception as exc:
        return {"ok": False, "reason_zh": f"PC 播放失败：{redact(str(exc))[:200]}"}


def build_feedback_text(scene_result: dict, deploy_result: dict | None = None) -> str:
    """根据云端生成与真机下发结果生成简洁自然的中文语音播报文案。"""
    if scene_result.get("success_compile"):
        if deploy_result is None:
            return "规则已生成并通过安全检查，暂未下发。"
        if deploy_result.get("ok"):
            return "新规则已下发并成功激活运行。"
        return "新规则下发或试运行未通过，设备已自动回滚到安全版本，请查看控制台详情。"
    return "抱歉，这次描述的控制逻辑未能通过编译与安全检查，请换个说法再试一次。"


def run_voice_feedback_tts(
    scene_result: dict,
    deploy_result: dict | None = None,
    *,
    out_dir: str | os.PathLike | None = None,
    play_on_pc: bool = True,
    tts_fn=None,
    play_fn=None,
) -> dict:
    """闭环反馈环节：把逻辑下发执行结果合成为 TTS WAV 并用 PC 扬声器播报。

    支持依赖注入 ``tts_fn`` / ``play_fn`` 便于离线测试；默认走真实云端 TTS 与 Windows
    默认扬声器 ``winmm.PlaySoundW``。返回完整播报回执，不抛异常阻断主控制流程。
    """
    import uuid
    from pathlib import Path
    text = build_feedback_text(scene_result, deploy_result)
    tts = tts_fn or synthesize_tts
    player = play_fn or play_wav_pc
    target_dir = Path(out_dir) if out_dir else (Path(__file__).resolve().parents[1] / "artifacts" / "voice_feedback")
    target_dir.mkdir(parents=True, exist_ok=True)
    wav_path = target_dir / f"fb_{uuid.uuid4().hex[:10]}.wav"
    try:
        s = tts(text, wav_path)
    except Exception as exc:
        return {"ok": False, "text": text, "wav_path": str(wav_path),
                "reason_zh": f"TTS 调用异常：{redact(str(exc))[:200]}"}
    if not s.get("ok") or not Path(wav_path).is_file():
        return {"ok": False, "text": text, "wav_path": str(wav_path),
                "reason_zh": s.get("reason_zh", "TTS 合成失败")}
    play_res = player(wav_path) if play_on_pc else {"ok": True, "skipped_playback": True}
    return {
        "ok": bool(s.get("ok")) and bool(play_res.get("ok")),
        "text": text, "wav_path": str(wav_path), "wav_sha256": hashlib.sha256(Path(wav_path).read_bytes()).hexdigest(),
        "play_on_pc": bool(play_on_pc), "tts": {k: v for k, v in s.items() if k != "raw"},
        "play_result": play_res,
    }
