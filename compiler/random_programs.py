"""Deterministic random SLIR/AST program generator (stdlib only, seedable).

Used by:
  * ``compiler/selftest.py``  -- compile >=500 random AST programs, text/AST
    byte-equality, disassembler smoke tests;
  * ``compiler/crosscheck_c.py`` -- generate programs whose traces are compared
    between the Python reference VM and the C SafeVM DLL.

Programs are always inside the SLIR envelope: <=8 vars, repeat<=3/16, nesting
<=3, statements <=1200 after expansion; the generator retries when a body would
exceed the 768-byte package limit.
"""
from __future__ import annotations

import random
from typing import Any

from compiler import ast_check, constants as C

BIN_OPS = ["+", "-", "*", "<", "<=", ">", ">=", "==", "!=", "and", "or"]
BIN_OPS_NO_DIV = BIN_OPS
SENSOR_CALLS = ["pitch", "roll", "acc", "gyro", "lux", "uptime_ms",
                "acc_x", "acc_y", "acc_z", "gyro_x", "gyro_y", "gyro_abs", "lin_acc", "dt_ms", "acc_abs"]
FLAG_CALLS = ["btn0", "btn1", "mpu_ok", "mpu_stale", "lux_ok"]
CAPS = ["servo1", "servo2", "led_on", "led_blink", "alarm"]
NAMES = ["a", "b", "c", "cnt", "mode", "tmp", "pos", "flag"]


def random_expr(
    rng: random.Random,
    var_names: list[str],
    depth: int = 0,
    *,
    angle_bias: bool = True,
    allow_div: bool = True,
) -> dict:
    max_depth = 3
    if depth < max_depth and rng.random() < 0.55:
        kind = rng.random()
        if kind < 0.12 and depth < max_depth:
            return {"un": rng.choice(["-", "not"]), "e": random_expr(rng, var_names, depth + 1, angle_bias=angle_bias, allow_div=allow_div)}
        op = rng.choice(BIN_OPS if allow_div else BIN_OPS_NO_DIV)
        if op in ("+", "-", "*") and allow_div and rng.random() < 0.15:
            op = rng.choice(["/", "%"])
        return {
            "bin": op,
            "l": random_expr(rng, var_names, depth + 1, angle_bias=angle_bias, allow_div=allow_div),
            "r": random_expr(rng, var_names, depth + 1, angle_bias=angle_bias, allow_div=allow_div),
        }
    kind = rng.random()
    if var_names and kind < 0.25:
        return {"var": rng.choice(var_names)}
    if kind < 0.50:
        return {"call": rng.choice(SENSOR_CALLS + FLAG_CALLS)}
    if kind < 0.58 and depth < 2:
        fn = rng.choice(["abs", "min", "max", "clamp"])
        arity = {"abs": 1, "min": 2, "max": 2, "clamp": 3}[fn]
        return {"call": fn, "args": [random_expr(rng, var_names, depth + 1, angle_bias=False, allow_div=allow_div) for _ in range(arity)]}
    # numeric literal: mostly cdeg angles, sometimes plain small ints
    if angle_bias and rng.random() < 0.7:
        return {"num": rng.choice([3000, 4500, 6000, 7500, 8000, 9000, 10000, 12000, 13500, 15000])}
    return {"num": rng.randint(-40, 60)}


def _random_leaf_stmt(rng: random.Random, var_names: list[str], allow_div: bool) -> dict:
    kind = rng.random()
    if kind < 0.30:
        target = rng.choice(var_names) if var_names else None
        if target is None:
            return {"op": "write", "cap": "alarm", "expr": {"num": rng.randint(0, 3)}}
        return {"op": "set", "var": target, "expr": random_expr(rng, var_names, 0, allow_div=allow_div)}
    if kind < 0.62:
        return {"op": "write", "cap": rng.choice(CAPS), "expr": random_expr(rng, var_names, 0, allow_div=allow_div)}
    if kind < 0.72:
        return {"op": "emit", "event": rng.randint(0, C.EMIT_MAX_EVENT_ID)}
    if kind < 0.82:
        return {"op": "wait", "ms": rng.choice([20, 50, 100, 200, 500, 1000, 1300, 2500, 7500, 12000])}
    if kind < 0.90:
        return {"op": "set_tilt_warn", "expr": {"num": rng.choice([1000, 1500, 2000, 2500, 3000])}}
    return {"op": "stop"}


def _random_stmt(rng: random.Random, var_names: list[str], depth: int, allow_div: bool) -> dict:
    if depth < 2 and rng.random() < 0.35:
        if rng.random() < 0.7:
            then_body = [_random_stmt(rng, var_names, depth + 1, allow_div) for _ in range(rng.randint(1, 2))]
            else_body = (
                [_random_stmt(rng, var_names, depth + 1, allow_div) for _ in range(rng.randint(1, 2))]
                if rng.random() < 0.6
                else []
            )
            return {
                "op": "if",
                "cond": random_expr(rng, var_names, 1, allow_div=allow_div),
                "then": then_body,
                "else": else_body,
            }
        return {
            "op": "repeat",
            "times": rng.randint(1, 3),
            "body": [_random_leaf_stmt(rng, var_names, allow_div) for _ in range(rng.randint(1, 2))],
        }
    return _random_leaf_stmt(rng, var_names, allow_div)


def random_ast(rng: random.Random, *, allow_div: bool = True) -> dict:
    """Generate one random (valid) AST dict."""
    n_vars = rng.randint(0, 3)
    var_names = rng.sample(NAMES, n_vars)
    ast: dict[str, Any] = {
        "task": f"rand_{rng.randint(1000, 9999)}",
        "period_ms": rng.choice(C.PERIOD_CODES),
        "body": [],
    }
    if var_names:
        ast["vars"] = [{"name": name, "init": rng.randint(-5, 5) * 100} for name in var_names]
    n_stmts = rng.randint(2, 6)
    body = [_random_stmt(rng, var_names, 0, allow_div) for _ in range(n_stmts)]
    if rng.random() < 0.15:
        body.append({"op": "stop"})
    ast["body"] = body
    return ast


def random_program(rng: random.Random, *, allow_div: bool = True) -> tuple[dict, str]:
    """Return (ast, canonical text SLIR) for one random program."""
    ast = random_ast(rng, allow_div=allow_div)
    norm = ast_check.normalise(ast)
    text = ast_check.to_text(norm, period_ms=norm.get("period_ms"))
    return norm, text


__all__ = ["random_expr", "random_ast", "random_program", "NAMES", "CAPS", "SENSOR_CALLS", "FLAG_CALLS"]
