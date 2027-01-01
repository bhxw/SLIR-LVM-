"""Dataset self-consistency verification (reference solutions must pass 100%).

The frozen evaluation set is only trustworthy if:
  * every reference SLIR implementation compiles, signs and verifies;
  * running it through the Python reference VM on ``make_stimulus(task)`` makes
    ``evaluate_trace_oracle`` PASS (no false negatives in the oracle);
  * the built-in EMPTY logic (home servo / alarm 0 / LED off) FAILS almost all
    oracles (no false positives / no "do nothing" free pass).

``verify_tasks`` returns a JSON-serialisable report consumed by
``compiler/selftest.py`` and by ``datasets/gen_datasets.py --verify``.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from compiler import constants as C  # noqa: E402
from compiler.api import compile_slir  # noqa: E402
from compiler.reference_vm import empty_logic_trace, run_reference_trace  # noqa: E402
from wire.package import verify_package  # noqa: E402

from datasets.oracles import evaluate_trace_oracle, make_stimulus  # noqa: E402

DEV_HMAC_KEY = bytes.fromhex(C.DEFAULT_DEV_HMAC_KEY_HEX)


def verify_tasks(
    tasks: list[dict],
    references: dict[str, str],
    *,
    key: bytes | None = None,
    max_failures_reported: int = 12,
    verbose: bool = False,
) -> dict:
    """Run the full reference-vs-oracle audit; returns a report dict."""
    key = DEV_HMAC_KEY if key is None else key
    total = len(tasks)
    ok_count = 0
    empty_pass = 0
    failures: list[dict] = []
    by_family: dict[str, list[int]] = {}
    fault_count = 0

    for idx, task in enumerate(tasks):
        tid = task.get("task_id", f"#{idx}")
        family = task.get("family", "?")
        entry = by_family.setdefault(family, [0, 0])
        entry[0] += 1
        ref_slir = references.get(tid)
        reason = ""
        compiled = None
        try:
            if not ref_slir:
                raise KeyError(f"缺少参考实现（reference solution）")
            period = int(task.get("period_ms", C.PERIOD_MS_DEFAULT))
            compiled = compile_slir(
                ref_slir,
                period_ms=period,
                monotonic_seq=1000 + idx,
                key=key,
            )
            good, detail = verify_package(compiled.pkg, key=key)
            if not good:
                raise ValueError(f"HMAC/签名包验证失败：{detail}")
            frames = make_stimulus(task)
            if not (40 <= len(frames) <= 120):
                raise ValueError(f"激励帧数 {len(frames)} 不在 40..120")
            trace = run_reference_trace(
                compiled.body,
                frames,
                max_steps=int(compiled.header["max_steps_per_tick"]),
                period_ms=period,
            )
            if not trace["valid"]:
                raise ValueError(f"参考实现静态校验失败 val_code={trace['val_code']}")
            if trace["first_fault_idx"] is not None:
                fault_count += 1
                raise ValueError(f"VM 故障 @帧{trace['first_fault_idx']} code={trace['vm_fault']}")
            passed, verdict = evaluate_trace_oracle(task, trace["safe_outs"], frames)
            if not passed:
                raise ValueError(f"参考实现未通过 oracle：{verdict}")
            ok_count += 1
            entry[1] += 1
        except Exception as exc:  # noqa: BLE001 - audit collects every failure mode
            reason = f"{type(exc).__name__}: {exc}"
            if len(failures) < max_failures_reported:
                failures.append({"task_id": tid, "family": family, "reason": reason})
            if verbose:
                print(f"[FAIL] {tid} ({family}): {reason}")
        # ---- empty-logic baseline (must fail the oracle) ----
        try:
            frames = make_stimulus(task)
            empty = empty_logic_trace(frames, period_ms=int(task.get("period_ms", 50)))
            passed_empty, _ = evaluate_trace_oracle(task, empty["safe_outs"], frames)
            if passed_empty:
                empty_pass += 1
        except Exception:  # noqa: BLE001 - a broken empty baseline counts as "not passed"
            pass

    ref_rate = (ok_count / total * 100.0) if total else 0.0
    empty_rate = (empty_pass / total * 100.0) if total else 0.0
    return {
        "tasks_total": total,
        "reference_pass": ok_count,
        "reference_pass_rate_pct": round(ref_rate, 3),
        "empty_logic_pass": empty_pass,
        "empty_logic_pass_rate_pct": round(empty_rate, 3),
        "vm_fault_count": fault_count,
        "failures": failures,
        "per_family": {name: {"n": v[0], "ok": v[1]} for name, v in sorted(by_family.items())},
    }


__all__ = ["verify_tasks", "DEV_HMAC_KEY"]
