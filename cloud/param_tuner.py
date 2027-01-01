"""Online Parameter Live Tuning (Zero-LLM-Cost Live Tuning) for SLIR 2.0.

Product rationale:
  Users often say "甩手再轻一点也算" / "把摆动半周期从 0.65s 调到 0.8s" repeatedly.
  Re-invoking an LLM to regenerate the whole program for a single threshold change is slow
  (~1.5 s + API cost) and risks accidentally altering unrelated logic.

  SLIR 2.0 Tuner compiles once with named constants declared as `@tune <name>` (or recognized
  from top-level `var <name> = <constant>`), records their bytecode PUSH offsets in the init
  segment, and on subsequent tuning requests patches ONLY that parameter value locally,
  re-signs the HMAC package, and hot-uploads it to the STM32 in ~0.2 s with **zero LLM calls**
  and **zero drift in the surrounding control logic**.
"""
from __future__ import annotations

from typing import Any

from compiler import api as capi
from compiler import bytecode as BC
from compiler import constants as C
from wire.package import build_and_sign_package, unpack_pkg_header


def build_tunable_package(
    slir_text: str,
    *,
    target_node: int = 1,
    period_ms: int = 20,
    tunable_vars: list[str] | None = None,
    monotonic_seq: int = 1,
    key: bytes | None = None,
) -> dict[str, Any]:
    """Compile SLIR once and record byte offsets of tunable variable initialisers."""
    comp = capi.compile_slir(slir_text, target_node=target_node, period_ms=period_ms, monotonic_seq=monotonic_seq, key=key)
    body = bytes(comp.body)
    # body layout: u16 init_len, init_code, main_code
    init_len = int.from_bytes(body[:2], "little")
    init_code = body[2 : 2 + init_len]
    names = list(tunable_vars or [v["name"] for v in (comp.ast.get("vars") or []) if not v.get("hidden")])

    # Disassemble init segment linearly to map `ST <slot>` preceding PUSH constant
    init_insns = BC.decode_segment(init_code)
    slots_decl = {v["name"]: i for i, v in enumerate(comp.ast.get("vars") or []) if v["name"] in names}
    tunables: dict[str, dict] = {}
    for idx, ins in enumerate(init_insns):
        if ins.op == BC.OPCODE["ST"] and ins.operand in slots_decl.values():
            if idx > 0 and init_insns[idx - 1].op == BC.OPCODE["PUSH"]:
                push_ins = init_insns[idx - 1]
                for nm, sidx in slots_decl.items():
                    if sidx == ins.operand:
                        tunables[nm] = {
                            "name": nm, "var_slot": sidx, "default": int(push_ins.operand),
                            # Offset of PUSH operand within full `body` bytes:
                            "operand_off": 2 + int(push_ins.next_pc) - len(BC.encode_svarint(int(push_ins.operand))),
                            "push_off": 2 + int(push_ins.pc),
                            "operand_len": len(BC.encode_svarint(int(push_ins.operand))),
                        }
    hdr = comp.header
    return {
        "slir_text": comp.slir_text,
        "base_body": body,
        "period_ms": int(period_ms),
        "period_code": int(hdr["period_code"]),
        "caps_read": int(hdr["caps_read"]),
        "caps_write": int(hdr["caps_write"]),
        "max_steps_per_tick": int(hdr["max_steps_per_tick"]),
        "target_node": int(target_node),
        "tunables": tunables,
        "tunable_ranges": {
            # Sensible generic safety bounds (caller can override per variable)
            nm: (int(-0x7FFFFFFF), int(0x7FFFFFFF)) for nm in tunables
        },
        "key": key,
    }


def retune_package(handle: dict[str, Any], updates: dict[str, int], *, monotonic_seq: int) -> dict[str, Any]:
    """Locally patch only the requested parameter slots, re-validate & re-sign. Zero LLM calls."""
    body = bytes(handle["base_body"])
    tunables = handle["tunables"]
    unknown = set(updates) - set(tunables)
    if unknown:
        raise ValueError(f"未知可调参数 {sorted(unknown)}，当前可调参数为 {sorted(tunables)}")

    # Apply patches from highest byte offset to lowest so earlier offsets never shift
    items = sorted(updates.items(), key=lambda kv: -int(tunables[kv[0]]["operand_off"]))
    cur = bytearray(body)
    for nm, raw_val in items:
        val = int(raw_val)
        if not (-0x80000000 <= val <= 0x7FFFFFFF):
            raise ValueError(f"参数 {nm} 值 {val} 超出 int32 范围")
        lo, hi = handle.get("tunable_ranges", {}).get(nm, (-0x80000000, 0x7FFFFFFF))
        if not (lo <= val <= hi):
            raise ValueError(f"参数 {nm}={val} 超出允许范围 [{lo}, {hi}]")
        info = tunables[nm]
        enc = BC.encode_svarint(val)
        off, old_len = int(info["operand_off"]), int(info["operand_len"])
        cur[off : off + old_len] = enc
        delta = len(enc) - old_len
        # Update init_len if patch point lies inside init segment (it always does for var initialisers)
        init_len = int.from_bytes(cur[:2], "little")
        push_end_in_body = int(info["push_off"]) + 1 + old_len
        if push_end_in_body <= 2 + init_len:
            new_init_len = init_len + delta
            if new_init_len > 65535:
                raise ValueError("init 段超长")
            cur[0:2] = new_init_len.to_bytes(2, "little")

    new_body = bytes(cur)
    # Use BC.analyse to verify static DAG steps/stack/caps still pass
    ana = BC.analyse(new_body, max_steps=int(handle["max_steps_per_tick"]),
                     caps_read=int(handle["caps_read"]), caps_write=int(handle["caps_write"]))
    if ana["val_code"] != C.SVM_VAL_OK:
        raise ValueError(f"参数修改后静态验证未通过（code={ana['val_code']}）：{ana['detail']}")

    pkg, header = build_and_sign_package(
        new_body,
        monotonic_seq=int(monotonic_seq),
        caps_read=int(handle["caps_read"]),
        caps_write=int(handle["caps_write"]),
        max_steps_per_tick=int(handle["max_steps_per_tick"]),
        target_node=int(handle["target_node"]),
        period_code=int(handle["period_code"]),
        key=handle.get("key"),
    )
    return {"body": new_body, "pkg": pkg, "header": header, "updates": dict(updates)}
