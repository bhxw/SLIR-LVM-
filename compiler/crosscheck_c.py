"""Python reference VM <-> C SafeVM DLL cross-check harness.

The C interpreter (``runtime_c/src/safevm.c`` + ``validator.c`` + ``safety.c``) is
exposed to Python through ``runtime_c/host/safevm.dll`` +
``runtime_c/host/safevm_ctypes.py``.  This module runs the *same* bodies over the
*same* input frames through both implementations and compares, field by field:

  * ``valid`` / ``val_code``            (validator agreement)
  * ``ret_codes`` / ``steps``           (execution agreement)
  * ``raw_outs`` / ``safe_outs``        (VM + Safety Kernel agreement)
  * ``first_fault_idx`` / ``vm_fault``  (fault reporting agreement)

Two program populations are used:
  1. every reference SLIR solution of the frozen dataset (240) with its own
     deterministic ``make_stimulus`` trace, and
  2. deterministic random *compiled* programs (default 3000).

Run (from ``trustlogic/``)::

    python compiler/crosscheck_c.py --programs 3000
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from compiler import constants as C  # noqa: E402

HOST_DIR = _REPO_ROOT / "runtime_c" / "host"
DLL_PATH = HOST_DIR / "safevm.dll"
WRAPPER_PATH = HOST_DIR / "safevm_ctypes.py"
DATASETS_DIR = _REPO_ROOT / "datasets"

OUT_FIELDS = (
    "servo1_cdeg", "servo2_cdeg", "led_on_mask", "led_blink_mask",
    "alarm_level", "event_code", "param_id", "param_value",
)
FULL_CAPS = 0xFFFFFFFF

_TRACE_FUNCS = ("run_trace", "run_test_trace", "trace_run", "run_frames", "run_batch", "run_test_frames")


def probe() -> dict:
    """Describe whether the C safe-VM host artifacts are present and importable."""
    info = {
        "host_dir": str(HOST_DIR),
        "dll_path": str(DLL_PATH),
        "wrapper_path": str(WRAPPER_PATH),
        "dll_present": DLL_PATH.exists(),
        "wrapper_present": WRAPPER_PATH.exists(),
        "available": False,
        "reason": "",
        "trace_entry": "",
    }
    if not DLL_PATH.exists() or not WRAPPER_PATH.exists():
        missing = []
        if not DLL_PATH.exists():
            missing.append(str(DLL_PATH))
        if not WRAPPER_PATH.exists():
            missing.append(str(WRAPPER_PATH))
        info["reason"] = "missing: " + ", ".join(missing)
        return info
    try:
        module = _import_wrapper()
    except Exception as exc:  # noqa: BLE001
        info["reason"] = f"import failed: {type(exc).__name__}: {exc}"
        return info
    entry = _find_trace_callable(module)
    if entry is None:
        info["reason"] = (
            "wrapper imported but no batch trace entry point found (tried: " + ", ".join(_TRACE_FUNCS) + ")"
        )
        return info
    info["available"] = True
    info["trace_entry"] = entry[0]
    return info


def _import_wrapper():
    if str(HOST_DIR) not in sys.path:
        sys.path.insert(0, str(HOST_DIR))
    import importlib

    return importlib.import_module("safevm_ctypes")


def _find_trace_callable(module):
    for name in _TRACE_FUNCS:
        fn = getattr(module, name, None)
        if callable(fn):
            return name, fn
    for cls_name in ("SafeVM", "SafeVm", "Vm", "VM", "SafeVMHost"):
        cls = getattr(module, cls_name, None)
        if cls is None:
            continue
        for method in _TRACE_FUNCS:
            fn = getattr(cls, method, None)
            if callable(fn):
                return f"{cls_name}.{method}", fn
    return None


def _call_trace(entry_name: str, fn, module, body: bytes, frames: list[dict], period_ms: int, max_steps: int):
    """Call the wrapper's batch trace entry point (known signature first, then fallbacks)."""
    if "." in entry_name:  # class based API
        cls_name, method = entry_name.split(".", 1)
        cls = getattr(module, cls_name)
        try:
            inst = cls(body, max_steps=max_steps, period_ms=period_ms)
        except TypeError:
            inst = cls(body)
        return getattr(inst, method)(frames)
    attempt_kwargs = [
        dict(max_steps=max_steps, period_ms=period_ms, validate=True,
             caps_read=FULL_CAPS, caps_write=FULL_CAPS, apply_safety=True),
        dict(max_steps=max_steps, period_ms=period_ms, validate=True),
        dict(max_steps=max_steps, period_ms=period_ms),
        dict(period_ms=period_ms),
        dict(),
    ]
    last_error: Exception | None = None
    for kwargs in attempt_kwargs:
        try:
            return fn(body, frames, **kwargs)
        except TypeError as exc:
            last_error = exc
            continue
    raise RuntimeError(f"无法调用 C 批量 trace 接口 {entry_name}: {last_error}")


def _normalize_safe_outs(result) -> list[dict] | None:
    if isinstance(result, dict):
        outs = result.get("safe_outs") or result.get("outputs") or result.get("safe")
        if outs is not None:
            return [_normalize_out(o) for o in outs]
        return None
    if isinstance(result, (list, tuple)):
        outs = []
        for item in result:
            if isinstance(item, dict) and ("safe_servo1_cdeg" in item or "servo1_cdeg" in item):
                outs.append(_normalize_out(item))
            elif isinstance(item, (list, tuple)):
                outs.append(_normalize_out(item))
            else:
                return None
        return outs or None
    return None


def _normalize_out(item) -> dict:
    if isinstance(item, dict):
        out = {}
        for key in OUT_FIELDS:
            if key in item:
                out[key] = int(item[key])
        aliases = {
            "servo1_cdeg": ("safe_servo1_cdeg",),
            "servo2_cdeg": ("safe_servo2_cdeg",),
            "led_on_mask": ("safe_led_on_mask", "safe_led_mask"),
            "led_blink_mask": ("safe_led_blink_mask",),
        }
        for key, keys in aliases.items():
            if key not in out:
                for alt in keys:
                    if alt in item:
                        out[key] = int(item[alt])
                        break
        for key in OUT_FIELDS:
            out.setdefault(key, 0)
        return out
    if isinstance(item, (list, tuple)):
        values = list(item) + [0] * len(OUT_FIELDS)
        return {key: int(values[i]) for i, key in enumerate(OUT_FIELDS)}
    raise TypeError(f"无法解析 C 输出帧: {item!r}")


def _normalize_out_list(outs) -> list[dict]:
    return [_normalize_out(o) for o in outs or []]


def compare_frame_lists(py_list: list[dict], c_list: list[dict], label: str) -> list[str]:
    problems: list[str] = []
    if len(py_list) != len(c_list):
        return [f"{label}: 帧数不一致 python={len(py_list)} c={len(c_list)}"]
    for idx, (a, b) in enumerate(zip(py_list, c_list)):
        for field in OUT_FIELDS:
            if int(a.get(field, 0)) != int(b.get(field, 0)):
                problems.append(f"{label} 帧{idx} {field}: python={a.get(field)} c={b.get(field)}")
                if len(problems) >= 8:
                    return problems
    return problems


def _compare_one(pkg, frames, *, period_ms: int) -> tuple[list[str], int]:
    from compiler.reference_vm import run_reference_trace  # noqa: PLC0415

    max_steps = int(pkg.header["max_steps_per_tick"])
    py = run_reference_trace(
        pkg.body,
        frames,
        max_steps=max_steps,
        period_ms=period_ms,
        caps_read=FULL_CAPS,
        caps_write=FULL_CAPS,
    )
    module = _import_wrapper()
    entry_name, fn = _find_trace_callable(module)  # type: ignore[misc]
    raw = _call_trace(entry_name, fn, module, pkg.body, frames, period_ms, max_steps)
    if not isinstance(raw, dict):
        return [f"C 返回类型异常: {type(raw).__name__}"], 0
    problems: list[str] = []
    if bool(py["valid"]) != bool(raw.get("valid")):
        problems.append(f"valid python={py['valid']} c={raw.get('valid')}")
    if int(py["val_code"]) != int(raw.get("val_code", -1)):
        problems.append(f"val_code python={py['val_code']} c={raw.get('val_code')}")
    if py["ret_codes"] != list(raw.get("ret_codes") or []):
        problems.append(f"ret_codes python={py['ret_codes'][:12]} c={list(raw.get('ret_codes') or [])[:12]}")
    if py["steps"] != list(raw.get("steps") or []):
        problems.append(f"steps python={py['steps'][:12]} c={list(raw.get('steps') or [])[:12]}")
    if py["first_fault_idx"] != raw.get("first_fault_idx"):
        problems.append(f"first_fault_idx python={py['first_fault_idx']} c={raw.get('first_fault_idx')}")
    if int(py["vm_fault"] or 0) != int(raw.get("vm_fault") or 0):
        problems.append(f"vm_fault python={py['vm_fault']} c={raw.get('vm_fault')}")
    c_safe = _normalize_safe_outs(raw)
    if c_safe is None:
        problems.append("C 返回结构中未找到 safe_outs")
    else:
        problems += compare_frame_lists(py["safe_outs"], c_safe, "safe_outs")
    if "raw_outs" in raw and raw["raw_outs"]:
        problems += compare_frame_lists(py["raw_outs"], _normalize_out_list(raw["raw_outs"]), "raw_outs")
    return problems, len(c_safe or [])


def _frames_from_task(task: dict) -> list[dict]:
    from datasets.oracles import make_stimulus  # noqa: PLC0415

    return make_stimulus(task)


def _load_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def run_dataset_crosscheck(*, max_tasks: int = 240, verbose: bool = False) -> dict:
    """Cross-check every frozen-dataset reference solution on its own stimulus."""
    from compiler.api import compile_slir  # noqa: PLC0415

    audit_path = DATASETS_DIR / "_reference_solutions_audit.json"
    if not audit_path.exists():
        return {"status": "pending_dataset", "reason": f"missing {audit_path}", "programs": 0, "frames": 0,
                "mismatches": []}
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    programs = 0
    frames_total = 0
    mismatches: list[dict] = []
    for split, meta in audit["splits"].items():
        try:
            tasks = {t["task_id"]: t for t in _load_jsonl(DATASETS_DIR / split)}
        except OSError:
            continue
        for tid, ref_slir in meta["reference_slir"].items():
            if programs >= max_tasks:
                break
            task = tasks.get(tid)
            if task is None:
                continue
            try:
                pkg = compile_slir(ref_slir, period_ms=int(task.get("period_ms", 50)), monotonic_seq=programs + 1)
                frames = _frames_from_task(task)
                problems, n_frames = _compare_one(pkg, frames, period_ms=int(task.get("period_ms", 50)))
            except Exception as exc:  # noqa: BLE001
                problems, n_frames = [f"{type(exc).__name__}: {exc}"], 0
            programs += 1
            frames_total += n_frames
            if problems:
                mismatches.append({"task_id": tid, "split": split, "problems": problems[:5]})
            if verbose and programs % 60 == 0:
                print(f"[crosscheck:dataset] {programs} programs, mismatches={len(mismatches)}", flush=True)
    return {
        "status": "ok" if not mismatches else "mismatch",
        "programs": programs,
        "frames": frames_total,
        "mismatches": mismatches,
        "agreement_pct": round(100.0 * (programs - len(mismatches)) / programs, 4) if programs else None,
    }


def run_random_crosscheck(
    n_programs: int = 3000,
    *,
    seed: int = 20260101,
    verbose: bool = False,
    max_frames: int = 40,
) -> dict:
    """Cross-check deterministic random *compiled* programs."""
    from compiler.api import compile_slir  # noqa: PLC0415
    from compiler.random_programs import random_program  # noqa: PLC0415

    rng = random.Random(seed)
    compared = 0
    frames_total = 0
    skipped = 0
    mismatches: list[dict] = []
    period_ms = 50
    while compared < n_programs and skipped < n_programs * 4:
        try:
            _ast, text = random_program(rng, allow_div=True)
            pkg = compile_slir(text, period_ms=period_ms, monotonic_seq=compared + 1)
        except Exception:  # noqa: BLE001 - generator may exceed the body limit
            skipped += 1
            continue
        frames = [
            {
                "seq": f,
                "tick_ms": f * period_ms,
                "pitch_cdeg": rng.randint(-3000, 3000),
                "roll_cdeg": rng.randint(-3000, 3000),
                "acc_mg": rng.randint(0, 3000),
                "gyro_z_dps10": rng.randint(-500, 500),
                "ext_lux": rng.randint(0, 1000),
                "flags": (C.IN_FLAG_MPU_OK | C.IN_FLAG_LUX_VALID) | rng.randint(0, 3),
            }
            for f in range(max_frames)
        ]
        try:
            problems, n_frames = _compare_one(pkg, frames, period_ms=period_ms)
        except Exception as exc:  # noqa: BLE001
            problems, n_frames = [f"{type(exc).__name__}: {exc}"], 0
        compared += 1
        frames_total += n_frames
        if problems:
            mismatches.append({"program_index": compared - 1, "problems": problems[:5]})
            if len(mismatches) >= 10:
                break
        if verbose and compared % 500 == 0:
            print(f"[crosscheck:random] {compared}/{n_programs} mismatches={len(mismatches)}", flush=True)
    return {
        "status": "ok" if not mismatches else "mismatch",
        "programs": compared,
        "programs_requested": n_programs,
        "programs_skipped": skipped,
        "frames": frames_total,
        "mismatches": mismatches,
        "seed": seed,
        "max_frames": max_frames,
        "agreement_pct": round(100.0 * (compared - len(mismatches)) / compared, 4) if compared else None,
    }


def run_crosscheck(n_programs: int = 3000, *, seed: int = 20260101, verbose: bool = False) -> dict:
    """Full cross-check: dataset reference solutions + random compiled programs."""
    info = probe()
    if not info["available"]:
        return {
            "status": "pending_dll",
            "reason": info["reason"],
            "dll_path": info["dll_path"],
            "wrapper_path": info["wrapper_path"],
            "programs": 0,
            "frames_compared": 0,
            "agreement_pct": None,
            "mismatches": [],
            "note": "C 端 DLL/ctypes 封装尚未生成；compiler/crosscheck_c.py 已就绪，root 可在其生成后直接运行。",
        }
    dataset = run_dataset_crosscheck(verbose=verbose)
    random_part = run_random_crosscheck(n_programs, seed=seed, verbose=verbose)
    total_programs = int(dataset.get("programs", 0)) + int(random_part.get("programs", 0))
    total_frames = int(dataset.get("frames", 0)) + int(random_part.get("frames", 0))
    all_mismatches = list(dataset.get("mismatches", [])) + list(random_part.get("mismatches", []))
    agreement = round(100.0 * (total_programs - len(all_mismatches)) / total_programs, 4) if total_programs else None
    return {
        "status": "ok" if not all_mismatches else "mismatch",
        "trace_entry": info.get("trace_entry", ""),
        "dll_present": info["dll_present"],
        "programs": total_programs,
        "frames_compared": total_frames,
        "agreement_pct": agreement,
        "dataset": dataset,
        "random": random_part,
        "mismatches": all_mismatches[:10],
    }


def main(argv: list[str]) -> int:
    n = 3000
    if "--programs" in argv:
        n = int(argv[argv.index("--programs") + 1])
    result = run_crosscheck(n, verbose=True)
    print(json.dumps(result, ensure_ascii=False, indent=1)[:6000])
    if result["status"] == "pending_dll":
        return 0
    if "--strict" in argv:
        return 0 if result.get("agreement_pct") == 100.0 else 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
