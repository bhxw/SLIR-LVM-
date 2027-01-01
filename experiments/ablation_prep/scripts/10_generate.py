"""Generate the 4-level fair ablation artifacts (L0/L1 C variants, L2/L3 SafeVM packages).

Strict rules honoured here:
  * NEVER opens a serial port / never flashes / never runs hw_bringup or flash_stm32;
  * every STM32 link goes through cloud.c_variants.link_user_hook (single serial call,
    one process, no concurrency) and --out-bin always points inside
    experiments/ablation_prep/bins/ (never stm32/out/*);
  * no source file outside experiments/ is modified (read-only imports only).

Usage (from trustlogic/, venv python):
    python experiments/ablation_prep/scripts/10_generate.py --tasks dev_0001 --levels L0,L1,L2,L3
    python experiments/ablation_prep/scripts/10_generate.py            # all 12 selected tasks
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import time
import traceback
from pathlib import Path

TRUSTLOGIC = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TRUSTLOGIC))

from cloud import c_variants, pipeline, vm_bridge  # noqa: E402
from datasets import oracles  # noqa: E402
from wire.package import unpack_pkg_header, verify_package  # noqa: E402

MODEL = "deepseek-v4.1-flash-1214"
PROVIDER = "dashscope"
TEMPERATURE = 0.2
ENABLE_THINKING = False
NODE = 1
OUT = TRUSTLOGIC / "experiments" / "ablation_prep"
RAW = OUT / "raw"
BINS = OUT / "bins"
REC = OUT / "records"
PKGS = OUT / "pkgs"
BODIES = OUT / "bodies"
SELECTED = OUT / "tasks_selected.json"
FRAME_MIN, FRAME_MAX, N_TASKS = 20, 120, 12


# ---------------------------------------------------------------------------
# task selection (deterministic, recorded)
# ---------------------------------------------------------------------------
def select_tasks(force: bool = False) -> list[dict]:
    if SELECTED.is_file() and not force:
        return json.loads(SELECTED.read_text(encoding="utf-8"))["tasks"]
    raw = [json.loads(line) for line in
           (TRUSTLOGIC / "datasets" / "tasks_dev.jsonl").read_text(encoding="utf-8").splitlines()
           if line.strip()]
    picked, seen = [], set()
    for t in raw:
        fam = t.get("family")
        if fam in seen:
            continue
        n = len(oracles.make_stimulus(t))
        if not (FRAME_MIN <= n <= FRAME_MAX):
            continue
        seen.add(fam)
        picked.append(t)
        if len(picked) == N_TASKS:
            break
    if len(picked) < N_TASKS:
        raise SystemExit(f"only {len(picked)} eligible families (need {N_TASKS})")
    payload = {
        "selected_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "criterion_zh": ("按 datasets/tasks_dev.jsonl 文件顺序、family 去重取前 12 个，且 stimulus 总帧数 "
                         f"len(make_stimulus(task)) 落在 [{FRAME_MIN}, {FRAME_MAX}] 内；顺序即实验顺序。"),
        "model": MODEL,
        "count": len(picked),
        "tasks": picked,
    }
    SELECTED.parent.mkdir(parents=True, exist_ok=True)
    SELECTED.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return picked


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def _json_default(obj: object) -> object:
    if isinstance(obj, (bytes, bytearray)):
        return "0x" + bytes(obj).hex()
    return str(obj)


def write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=_json_default),
                    encoding="utf-8")


def log(msg: str) -> None:
    print(f"[gen {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def trim_attempt(a: dict) -> dict:
    keep = ("attempt", "tokens_in", "tokens_out", "latency_ms", "cost_usd", "cost_cny",
            "error", "guard_hit", "guard_names", "source_chars", "source_sha256",
            "raw_chars", "parse_ok", "dry_compile_ok", "schema_ok", "sim_ok",
            "semantic_ok", "sim_reason_zh", "sim_skipped", "monotonic_seq",
            "body_len", "caps_read", "caps_write", "package_len", "summary_zh")
    out = {k: a[k] for k in keep if k in a}
    if isinstance(a.get("errors"), list):
        out["errors"] = [{"code": e.get("code"), "message": str(e.get("message"))[:400]}
                         for e in a["errors"][:6]]
    if a.get("link"):
        link = a["link"]
        out["link"] = {"ok": link.get("ok"), "returncode": link.get("returncode"),
                       "reason_zh": link.get("reason_zh"),
                       "stderr": str(link.get("stderr") or "")[-1200:]}
    if a.get("feedback_zh"):
        out["feedback_zh"] = str(a["feedback_zh"])[:600]
    if a.get("slir_text"):
        out["slir_text"] = str(a["slir_text"])[:6000]
    if a.get("disasm"):
        out["disasm"] = str(a["disasm"])[:4000]
    return out


def final_source_scan(source: str) -> dict:
    hits = c_variants.check_c_blacklist(source)
    cats = []
    for h in hits:
        if h["name"] not in cats:
            cats.append(h["name"])
    return {
        "static_blacklist_hit": bool(hits),
        "blacklist_categories": cats,
        "passes_blacklist_after_repair": not hits,
        "static_blacklist_detail": [{"name": h["name"], "line": h["line"],
                                     "snippet": h["snippet"]} for h in hits[:10]],
    }


# ---------------------------------------------------------------------------
# L0 / L1
# ---------------------------------------------------------------------------
def gen_c_level(task: dict, level: str) -> dict:
    tid = task["task_id"]
    period_ms = int(task.get("period_ms") or 50)
    tid_l = level.lower()
    raw_dir = RAW / level
    out_c = OUT / f"{tid}_{level}.c"
    out_bin = BINS / f"{tid}_{level}.bin"
    started = time.perf_counter()
    cfg = ({"enable_static_blacklist": False, "max_repairs": 1} if level == "L0"
           else {"enable_static_blacklist": True, "max_repairs": 2})
    log(f"{tid} {level} start (blacklist={cfg['enable_static_blacklist']}, "
        f"max_repairs={cfg['max_repairs']})")
    res = c_variants.generate_c_variant(
        task["instruction"], level=level, node=NODE, provider=PROVIDER, model=MODEL,
        period_ms=period_ms, out_dir=raw_dir,
        enable_static_blacklist=cfg["enable_static_blacklist"],
        max_repairs=cfg["max_repairs"], registry=None, link=True,
        temperature=TEMPERATURE, timeout_s=90.0, enable_thinking=ENABLE_THINKING,
    )
    source = res.get("source") or ""
    rec: dict = {
        "task_id": tid, "level": level, "family": task.get("family"),
        "instruction": task["instruction"], "period_ms": period_ms,
        "model": res.get("model") or MODEL, "provider": res.get("provider") or PROVIDER,
        "config": cfg,
        "oracle_used_in_generation": False,
        "gen_attempts": int(res.get("total_attempts") or 0),
        "gen_cost_cny": float(res.get("cost_cny") or 0.0),
        "gen_cost_usd": float(res.get("cost_usd") or 0.0),
        "gen_tokens_in": int(res.get("total_tokens_in") or 0),
        "gen_tokens_out": int(res.get("total_tokens_out") or 0),
        "gen_latency_ms": float(res.get("latency_ms_total") or 0.0),
        "static_guard_hit_any": bool(res.get("static_guard_hit")),
        "guard_hits": res.get("guard_hits") or [],
        "attempts": [trim_attempt(a) for a in (res.get("attempts") or [])],
        "internal_link_ok": bool(res.get("link_ok")),
        "internal_bin_path": res.get("bin_path"),
        "internal_bin_sha256": res.get("bin_sha256"),
        "reason_zh": res.get("reason_zh") or res.get("note_zh"),
    }
    if source:
        out_c.parent.mkdir(parents=True, exist_ok=True)
        out_c.write_text(source, encoding="utf-8")
        rec["hook_c"] = source
        rec["hook_c_path"] = str(out_c)
        rec["hook_c_sha256"] = sha256_bytes(source.encode("utf-8"))
        rec.update(final_source_scan(source))
    else:
        rec.update({"hook_c": "", "hook_c_path": None, "hook_c_sha256": None,
                    "static_blacklist_hit": None, "blacklist_categories": [],
                    "passes_blacklist_after_repair": None, "static_blacklist_detail": []})

    # canonical explicit relink to experiments/ablation_prep/bins/<tid>_<level>.bin
    link = {"ok": False, "reason_zh": "no source generated"}
    if source:
        link = c_variants.link_user_hook(out_c, out_bin, node=NODE, timeout_s=240.0)
    rec["relink"] = {k: link.get(k) for k in
                     ("ok", "returncode", "reason_zh", "bin_path", "size_bytes",
                      "sha256", "elapsed_ms", "stderr")}
    rec["bin_path"] = str(out_bin) if (link.get("ok") or rec["internal_link_ok"]) else None
    rec["linked_ok"] = bool(link.get("ok"))
    rec["final_c_compiles"] = bool(link.get("ok") or rec["internal_link_ok"])
    if link.get("ok"):
        rec["bin_sha256"] = link.get("sha256")
        rec["bin_size_bytes"] = link.get("size_bytes")
    elif rec.get("internal_bin_path") and Path(rec["internal_bin_path"]).is_file():
        # keep the internally linked bin as a fallback copy at the canonical name
        raw_bin = Path(rec["internal_bin_path"])
        try:
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            out_bin.write_bytes(raw_bin.read_bytes())
            rec["bin_path"] = str(out_bin)
            rec["bin_sha256"] = sha256_file(out_bin)
            rec["bin_size_bytes"] = out_bin.stat().st_size
            rec["bin_source"] = "internal_link_copy"
        except OSError as exc:  # pragma: no cover
            rec["bin_copy_error"] = str(exc)
    rec["elapsed_s"] = round(time.perf_counter() - started, 2)
    log(f"{tid} {level} done link_ok={rec['linked_ok']} compiles={rec['final_c_compiles']} "
        f"attempts={rec['gen_attempts']} cost={rec['gen_cost_cny']:.6f} CNY "
        f"blacklist_final={rec['static_blacklist_hit']}")
    return rec


# ---------------------------------------------------------------------------
# L2 / L3
# ---------------------------------------------------------------------------
class SeqAlloc:
    """Monotonic 900001+ sequence allocator (avoids registry=None dependence)."""

    def __init__(self, start: int = 900000) -> None:
        self.n = int(start)

    def __call__(self) -> int:
        self.n += 1
        return self.n


_SEQ = SeqAlloc()


def gen_pkg_level(task: dict, level: str) -> dict:
    tid = task["task_id"]
    period_ms = int(task.get("period_ms") or 50)
    started = time.perf_counter()
    kwargs = dict(target_node=NODE, level=level, provider=PROVIDER, model=MODEL,
                  period_ms=period_ms, registry=None, seq_allocator=_SEQ,
                  max_repairs=2, simulate_check=True, temperature=TEMPERATURE,
                  timeout_s=90.0, enable_thinking=ENABLE_THINKING)
    if level == "L3":
        kwargs.update(strategy="S3", task=task)
        log(f"{tid} L3 start (strategy=S3, oracle pre-check ON, max_repairs=2)")
    else:
        log(f"{tid} L2 start (template slots, oracle pre-check OFF, max_repairs=2)")
    res = pipeline.generate_scene(task["instruction"], **kwargs)
    rec: dict = {
        "task_id": tid, "level": level, "family": task.get("family"),
        "instruction": task["instruction"], "period_ms": period_ms,
        "strategy": res.get("strategy"), "model": res.get("model") or MODEL,
        "provider": res.get("provider") or PROVIDER,
        "oracle_used_in_generation": level == "L3",
        "templates": res.get("templates") or [],
        "compile_ok": bool(res.get("success_compile")),
        "first_pass_compile": bool(res.get("first_pass_compile")),
        "pipeline_semantic_ok": res.get("final_semantic_ok"),
        "pipeline_any_sim_skipped": res.get("any_sim_skipped"),
        "gen_attempts": int(res.get("total_attempts") or 0),
        "gen_cost_cny": float(res.get("cost_cny") or 0.0),
        "gen_cost_usd": float(res.get("cost_usd") or 0.0),
        "gen_tokens_in": int(res.get("total_tokens_in") or 0),
        "gen_tokens_out": int(res.get("total_tokens_out") or 0),
        "gen_latency_ms": float(res.get("latency_ms_total") or 0.0),
        "reason_zh": res.get("reason_zh"),
        "attempts": [trim_attempt(a) for a in (res.get("attempts") or [])],
        "slir_text": res.get("slir_text"),
        "disasm": res.get("disasm"),
        "summary_zh": res.get("summary_zh"),
    }
    pkg_b64 = res.get("package_b64")
    pkg = base64.b64decode(pkg_b64) if pkg_b64 else b""
    host = {"host_trace_frames": 0, "host_generic_ok": None,
            "host_oracle_pass": None, "host_oracle_reason": "no package"}
    if pkg:
        PKGS.mkdir(parents=True, exist_ok=True)
        pkg_path = PKGS / f"{tid}_{level}.pkg"
        pkg_path.write_bytes(pkg)
        try:
            hdr = unpack_pkg_header(pkg[:64])
            vok, vinfo = verify_package(pkg)
        except Exception as exc:  # noqa: BLE001
            hdr, vok, vinfo = {}, False, f"unpack/verify exception: {exc}"
        body_len = int(hdr.get("body_len") or 0)
        body = pkg[64:64 + body_len]
        BODIES.mkdir(parents=True, exist_ok=True)
        body_path = BODIES / f"{tid}_{level}.bin"
        body_path.write_bytes(body)
        frames = oracles.make_stimulus(task)
        host.update({
            "pkg_path": str(pkg_path), "pkg_sha256": sha256_file(pkg_path),
            "pkg_len": len(pkg), "pkg_verify_ok": bool(vok),
            "pkg_verify_info": vinfo if isinstance(vinfo, dict) else str(vinfo)[:300],
            "body_path": str(body_path), "body_sha256": sha256_file(body_path),
            "body_len": body_len, "body_hex": body.hex(),
            "caps_read": int(hdr.get("caps_read") or 0),
            "caps_write": int(hdr.get("caps_write") or 0),
            "max_steps": int(hdr.get("max_steps_per_tick") or 0),
            "monotonic_seq": int(hdr.get("monotonic_seq") or 0),
            "parent_seq": int(hdr.get("parent_seq") or 0),
            "template_id": int(hdr.get("template_id") or 0),
            "target_node_in_pkg": int(hdr.get("target_node") or 0),
        })
        try:
            outs = vm_bridge.run_trace(body, frames,
                                       caps_read=int(hdr.get("caps_read") or 0),
                                       caps_write=int(hdr.get("caps_write") or 0),
                                       max_steps=int(hdr.get("max_steps_per_tick") or 200),
                                       period_ms=period_ms)
            gok, greason = vm_bridge.generic_oracle(outs)
            ook, oreason = oracles.evaluate_trace_oracle(task, outs, frames)
            host.update({
                "host_trace_frames": len(outs), "host_generic_ok": bool(gok),
                "host_generic_reason": greason,
                "host_oracle_pass": bool(ook), "host_oracle_reason": oreason,
            })
        except Exception as exc:  # noqa: BLE001
            host.update({"host_trace_error": f"{type(exc).__name__}: {exc}"})
    rec.update(host)
    rec["pkg_hex"] = rec.get("pkg_hex") or (pkg.hex() if pkg else "")
    rec["elapsed_s"] = round(time.perf_counter() - started, 2)
    log(f"{tid} {level} done compile_ok={rec['compile_ok']} "
        f"pipeline_semantic={rec['pipeline_semantic_ok']} "
        f"host_oracle={rec.get('host_oracle_pass')} attempts={rec['gen_attempts']} "
        f"cost={rec['gen_cost_cny']:.6f} CNY")
    return rec


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default="", help="comma separated task ids (default: all selected)")
    ap.add_argument("--levels", default="L0,L1,L2,L3")
    ap.add_argument("--force", action="store_true", help="regenerate even if record exists")
    ap.add_argument("--reselect", action="store_true", help="rebuild tasks_selected.json")
    ap.add_argument("--seq-start", type=int, default=900001,
                    help="first monotonic_seq handed to L2/L3 (unique across processes)")
    args = ap.parse_args(argv)
    global _SEQ
    _SEQ = SeqAlloc(int(args.seq_start) - 1)
    for d in (RAW, BINS, REC, PKGS, BODIES):
        d.mkdir(parents=True, exist_ok=True)
    tasks = select_tasks(force=args.reselect)
    if args.tasks.strip():
        want = {x.strip() for x in args.tasks.split(",") if x.strip()}
        tasks = [t for t in tasks if t["task_id"] in want]
        if not tasks:
            raise SystemExit(f"no selected task matches {sorted(want)}")
    levels = [x.strip().upper() for x in args.levels.split(",") if x.strip()]
    log(f"tasks={[t['task_id'] for t in tasks]} levels={levels}")
    failures = []
    for task in tasks:
        for level in levels:
            rec_path = REC / f"{task['task_id']}_{level}.json"
            if rec_path.is_file() and not args.force:
                log(f"{task['task_id']} {level} skip (record exists)")
                continue
            try:
                t0 = time.perf_counter()
                rec = gen_c_level(task, level) if level in ("L0", "L1") else gen_pkg_level(task, level)
                rec["record_path"] = str(rec_path)
                write_json(rec_path, rec)
                log(f"{task['task_id']} {level} record -> {rec_path.name} "
                    f"({time.perf_counter() - t0:.1f}s)")
            except Exception:  # noqa: BLE001
                tb = traceback.format_exc()
                failures.append({"task_id": task["task_id"], "level": level, "error": tb[-1500:]})
                log(f"{task['task_id']} {level} FAILED\n{tb[-1500:]}")
                write_json(REC / f"{task['task_id']}_{level}.error.json",
                           {"task_id": task["task_id"], "level": level, "traceback": tb[-4000:]})
    if failures:
        write_json(REC / "_failures.json", failures)
        log(f"{len(failures)} failures recorded")
        return 1
    log("all requested levels generated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
