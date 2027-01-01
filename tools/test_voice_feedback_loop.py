#!/usr/bin/env python3
"""Verify voice-feedback loop (unit mocked branches + one real cloud TTS + PC speaker playback)."""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cloud.voice import run_voice_feedback_tts, pcm_to_wav


def main() -> int:
    played = []
    synth = []

    def fake_tts(text, path):
        synth.append(text)
        pcm_to_wav(b"\x01\x00" * 1600, path)
        return {"ok": True, "model": "mock-tts", "path": str(path)}

    def fake_play(path):
        played.append(str(path))
        return {"ok": True, "path": str(path), "mock": True}

    cases = [
        ("ok_deploy", {"success_compile": True}, {"ok": True}, True),
        ("rollback_deploy", {"success_compile": True}, {"ok": False}, True),
        ("compile_fail", {"success_compile": False}, None, True),
    ]
    unit_results = []
    for tag, sc, dep, exp in cases:
        r = run_voice_feedback_tts(sc, dep, out_dir=ROOT / "artifacts" / "tmp" / "vfb_test",
                                   play_on_pc=True, tts_fn=fake_tts, play_fn=fake_play)
        unit_results.append({"tag": tag, "expected_ok": exp, "got_ok": r["ok"], "text": r["text"], "called_play": len(played)})
        assert r["ok"] == exp, f"branch {tag} failed: {r}"

    # Real cloud TTS + real Windows speaker playback for end-to-end verified rule feedback
    real_ok = run_voice_feedback_tts(
        {"success_compile": True, "summary_zh": "倾角大于二十度舵机五十度"},
        {"ok": True, "stage": "CONFIRMED"},
        out_dir=ROOT / "artifacts" / "voice_feedback", play_on_pc=True,
    )
    time.sleep(4.0)  # allow asynchronous PC speaker playback to finish playing

    out = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "unit_mocked_branches": unit_results,
        "unit_all_pass": all(u["got_ok"] == u["expected_ok"] for u in unit_results),
        "real_tts_and_pc_speaker_feedback": real_ok,
        "ok": all(u["got_ok"] == u["expected_ok"] for u in unit_results) and bool(real_ok["ok"]),
    }
    (ROOT / "artifacts" / "metrics" / "voice_pc_playback.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("voice feedback loop ok=", out["ok"], "real_play_result=", real_ok.get("play_result"), "text=", real_ok["text"])
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
