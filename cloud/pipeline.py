"""四级生成流水线：L2（模板槽位）/ L3（受限 SLIR 文本或 AST）+ 闭环修复 + 仿真预检 + 版本入库。

流程（每次 attempt）：
1. 构造 prompt（S1/S2/S3 策略）→ 调 LLM（统一 :func:`cloud.llm.chat_complete`）；
2. 解析输出（JSON / SLIR 文本 / JSON AST）；
3. **先做 dry-run 编译**（不消耗序号）拿编译错误 → 编译通过才 ``allocate_seq()`` 正式发号；
4. 正式编译签名包 → 反汇编/中文摘要；
5. 仿真预检：有 ``task``/``oracle_eval`` 时跑 Test Oracle；自由输入时只要求「编译+validator+通用激励无 VM 故障」；
6. 不通过 → 把中文失败原因喂回 LLM 重试（最多 ``max_repairs``，每次新序号且不复用）；
7. 每次 attempt 与最终包写入 :class:`cloud.registry.VersionRegistry`。

**防泄漏**：prompt 只由 ``instruction`` 构造，断言不包含 task 的 oracle/params/参考答案。
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any, Callable

from cloud import prompts, vm_bridge
from cloud.env_utils import redact
from cloud.llm import (LlmHttpError, LlmOutputError, chat_complete, cost_bundle,
                       default_provider, estimate_cost_usd, resolve_model)
from cloud.registry import (STATUS_CONFIRMED, STATUS_DRAFT, STATUS_FAILED,
                            STATUS_TRIAL, VersionRegistry)

DEFAULT_MAX_REPAIRS = 2
DEFAULT_PERIOD_MS = 50
SUPPORTED_LEVELS = ("L2", "L3")
STRATEGIES = ("S1", "S2", "S3")

# safety_filter 静态黑名单（SLIR 层；C 层在 c_variants 里另有黑名单）
_FORBIDDEN_SLIR_TOKENS = ("while", "for ", "0x", "malloc", "goto", "asm", "__")


class PipelineDependencyError(RuntimeError):
    """编译器 / 数据集模块尚未就绪（并行任务），调用方可据此降级。"""


# ---------------------------------------------------------------------------
# 依赖惰性导入（并行开发期允许单测非编译部分）
# ---------------------------------------------------------------------------

def compiler_api():
    try:
        from compiler import api as compiler_api_module  # type: ignore
        return compiler_api_module
    except Exception as exc:  # pragma: no cover - 依赖并行任务
        raise PipelineDependencyError(
            f"compiler.api 尚不可用（{exc}）；请先完成 slir-compiler。") from exc


def compiler_templates():
    try:
        from compiler import templates as templates_module  # type: ignore
        return templates_module
    except Exception as exc:
        raise PipelineDependencyError(
            f"compiler.templates 尚不可用（{exc}）；请先完成模板库。") from exc


def dataset_oracles():
    try:
        from datasets import oracles as oracles_module  # type: ignore
        return oracles_module
    except Exception as exc:
        raise PipelineDependencyError(
            f"datasets.oracles 尚不可用（{exc}）；请先完成数据集任务。") from exc


def dependencies_status() -> dict:
    """依赖可用性快照（写指标/健康检查用，不抛异常）。"""
    out: dict[str, Any] = {}
    for name, getter in (("compiler.api", compiler_api), ("compiler.templates", compiler_templates),
                         ("datasets.oracles", dataset_oracles)):
        try:
            getter()
            out[name] = {"available": True}
        except Exception as exc:
            out[name] = {"available": False, "error": str(exc)[:200]}
    out["vm"] = vm_bridge.info()
    return out


def match_templates_safe(instruction: str, top_k: int = 3) -> list[dict]:
    """检索 Top-K 模板；模板库不可用/无匹配时返回空列表（不抛异常）。"""
    try:
        templates = compiler_templates()
    except PipelineDependencyError:
        return []
    try:
        matched = templates.match_templates(instruction, top_k=top_k)
    except Exception:
        try:
            matched = templates.list_templates()[:top_k]
        except Exception:
            return []
    return [t for t in (matched or []) if isinstance(t, dict)][:top_k]


# ---------------------------------------------------------------------------
# 编译与安全过滤
# ---------------------------------------------------------------------------

def _compile_payload(*, level: str, payload: Any, target_node: int, period_ms: int,
                     monotonic_seq: int, parent_seq: int = 0, template_id: int = 0,
                     key: bytes | None = None, output_format: str = "text",
                     grammar_version: str = "v2"):
    """按 level/format 编译；返回 ``CompiledPackage``（异常原样抛出给调用方判定）。"""
    api = compiler_api()
    if level == "L2":
        templates = compiler_templates()
        slir = templates.build_template_slir(payload["template_id"], payload.get("params") or {})
        compiled = api.compile_slir(slir, target_node=target_node, period_ms=period_ms,
                                    monotonic_seq=monotonic_seq, parent_seq=parent_seq,
                                    template_id=int(payload["template_id"]), key=key,
                                    grammar_version=grammar_version)
        return compiled, slir
    if output_format == "ast":
        compiled = api.compile_ast(payload, target_node=target_node, period_ms=period_ms,
                                   monotonic_seq=monotonic_seq, parent_seq=parent_seq,
                                   template_id=template_id, key=key,
                                   grammar_version=grammar_version)
        return compiled, getattr(compiled, "slir_text", "") or ""
    compiled = api.compile_slir(payload, target_node=target_node, period_ms=period_ms,
                                monotonic_seq=monotonic_seq, parent_seq=parent_seq,
                                template_id=template_id, key=key,
                                grammar_version=grammar_version)
    return compiled, payload


def _format_compile_error(exc: Exception) -> tuple[list[dict], str]:
    """把编译器异常转成 ``(errors, 中文反馈文本)``。"""
    errors: list[dict] = []
    errs_attr = getattr(exc, "errors", None)
    if isinstance(errs_attr, list):
        errors = [e for e in errs_attr if isinstance(e, dict)]
    try:
        api = compiler_api()
        fmt = getattr(api, "format_feedback_zh", None)
        if callable(fmt) and errors:
            return errors, str(fmt(errors))
    except PipelineDependencyError:
        pass
    if errors:
        text = "\n".join(f"- 第 {e.get('line', '?')} 行第 {e.get('col', '?')} 列 "
                         f"[{e.get('code', '?')}] {e.get('message', '')}" for e in errors[:8])
        return errors, text
    return errors, redact(str(exc))


def _static_safety_scan(slir_text: str) -> tuple[bool, str]:
    """SLIR 层安全静态检查（弱护栏，只拦明显越界写法）。"""
    low = (slir_text or "").lower()
    for token in _FORBIDDEN_SLIR_TOKENS:
        if token == "__":
            continue
        if token in low:
            return False, f"生成内容包含禁止写法 `{token}`（SLIR 不支持循环/指针/地址访问）"
    if len(slir_text or "") > 8000:
        return False, "生成内容过长（>8000 字符），请压缩为必要的控制逻辑"
    return True, ""


def _caps_ok(header: dict) -> tuple[bool, str]:
    caps_read = int(header.get("caps_read", 0) or 0)
    caps_write = int(header.get("caps_write", 0) or 0)
    # caps_read: bit0..5 输入字段 + bit16..20 标志位；caps_write: WR 0..7 + EMIT bit8
    if caps_read & ~0x001F003F:
        return False, f"caps_read 出现未定义能力位：0x{caps_read:08x}"
    if caps_write & ~0x000001FF:
        return False, f"caps_write 出现未定义能力位：0x{caps_write:08x}"
    return True, ""


def _disasm(compiled) -> str:
    try:
        api = compiler_api()
        return str(api.disassemble(getattr(compiled, "body", b"")) or "")
    except Exception:
        return ""


def _summary_zh(compiled) -> str:
    summary = getattr(compiled, "summary_zh", "") or ""
    if summary:
        return str(summary)
    try:
        api = compiler_api()
        ast = getattr(compiled, "ast", None)
        if ast and hasattr(api, "summarize_ast_zh"):
            return str(api.summarize_ast_zh(ast) or "")
    except Exception:
        pass
    text = (getattr(compiled, "slir_text", "") or "").strip().splitlines()
    return "；".join(line.strip() for line in text[:4] if line.strip())


# ---------------------------------------------------------------------------
# 仿真预检
# ---------------------------------------------------------------------------

def _stimulus_for(task: dict | None, *, period_ms: int, seed: int = 0) -> list[dict]:
    if task:
        if task.get("family") in ("period_oscillate", "seq_loop", "shake_count", "turns_count"):
            try:
                from datasets.expressive_oracles import make_expressive_stimulus
                frames = make_expressive_stimulus(task)
                if isinstance(frames, list) and frames:
                    return frames
            except Exception:
                pass
        try:
            oracles = dataset_oracles()
            frames = oracles.make_stimulus(task)
            if isinstance(frames, list) and frames:
                return frames
        except Exception:
            pass
    return vm_bridge.build_generic_stimulus(40, seed=seed, period_ms=period_ms)


def _evaluate_semantics(task: dict | None, safe_outs: list[dict], frames: list[dict],
                        oracle_eval: Callable[[list[dict], list[dict]], Any] | None
                        ) -> tuple[bool | None, str]:
    """返回 ``(semantic_ok, 中文原因)``；``None`` 表示没有 oracle（自由输入）。"""
    if oracle_eval is not None:
        try:
            result = oracle_eval(safe_outs, frames)
            if isinstance(result, tuple) and len(result) == 2:
                return bool(result[0]), str(result[1])
            return bool(result), "oracle_eval 返回真值"
        except Exception as exc:
            return False, f"oracle_eval 执行异常：{exc}"
    if task:
        try:
            oracles = dataset_oracles()
            ok, reason = oracles.evaluate_trace_oracle(task, safe_outs, frames)
            return bool(ok), str(reason)
        except Exception as exc:
            return False, f"oracle 评估异常：{exc}"
    return None, ""


def simulate_candidate(compiled, *, task: dict | None = None,
                       oracle_eval: Callable[[list[dict], list[dict]], Any] | None = None,
                       period_ms: int = DEFAULT_PERIOD_MS, seed: int = 0) -> dict:
    """部署前仿真预检：跑候选字节码 → 判 VM 故障 + 可选语义 oracle。"""
    meta: dict[str, Any] = {"vm": vm_bridge.info(), "frames": 0, "fault": None}
    if not vm_bridge.available():
        meta["skipped"] = "vm_unavailable"
        meta["reason_zh"] = "仿真 VM 不可用（并行任务未就绪），本轮只做编译与 validator 校验"
        # 无 VM 时不允许声称语义通过，只允许"编译通过"作为门
        return {"sim_ok": True, "semantic_ok": None, "reason_zh": meta["reason_zh"], "meta": meta,
                "skipped": True}
    frames = _stimulus_for(task, period_ms=period_ms, seed=seed)
    meta["frames"] = len(frames)
    header = getattr(compiled, "header", {}) or {}
    try:
        outs = vm_bridge.run_trace(
            getattr(compiled, "body", b""), frames,
            caps_read=int(header.get("caps_read", 0) or 0),
            caps_write=int(header.get("caps_write", 0) or 0),
            max_steps=int(header.get("max_steps_per_tick", 200) or 200),
            period_ms=period_ms,
        )
    except vm_bridge.VmUnavailable as exc:
        meta["skipped"] = "vm_unavailable"
        meta["reason_zh"] = str(exc)
        return {"sim_ok": True, "semantic_ok": None, "reason_zh": meta["reason_zh"], "meta": meta,
                "skipped": True}
    except Exception as exc:
        meta["fault"] = f"run_trace_exception: {exc}"
        return {"sim_ok": False, "semantic_ok": None,
                "reason_zh": f"仿真执行异常：{exc}", "meta": meta, "skipped": False}

    generic_ok, generic_reason = vm_bridge.generic_oracle(outs)
    if not generic_ok:
        meta["fault"] = generic_reason
        return {"sim_ok": False, "semantic_ok": None, "reason_zh": generic_reason,
                "meta": meta, "safe_outs": outs, "skipped": False}

    if task is None and oracle_eval is None:
        return {"sim_ok": True, "semantic_ok": None,
                "reason_zh": "编译通过 + validator 通过 + 通用激励无 VM 故障",
                "meta": meta, "safe_outs": outs, "skipped": False}

    semantic_ok, semantic_reason = _evaluate_semantics(task, outs, frames, oracle_eval)
    return {"sim_ok": bool(semantic_ok), "semantic_ok": semantic_ok,
            "reason_zh": semantic_reason, "meta": meta, "safe_outs": outs, "skipped": False}


# ---------------------------------------------------------------------------
# 主流水线
# ---------------------------------------------------------------------------

def _default_seq_allocator(registry: VersionRegistry | None, counter: dict) -> int:
    if registry is not None:
        return registry.allocate_seq()
    counter["seq"] = int(counter.get("seq", 100)) + 1
    return counter["seq"]


def generate_scene(
    instruction: str,
    *,
    target_node: int = 1,
    level: str = "L3",
    provider: str | None = None,
    model: str | None = None,
    strategy: str = "S3",
    period_ms: int = DEFAULT_PERIOD_MS,
    registry: VersionRegistry | None = None,
    seq_allocator: Callable[[], int] | None = None,
    max_repairs: int = DEFAULT_MAX_REPAIRS,
    simulate_check: bool = True,
    safety_filter: bool = True,
    task: dict | None = None,
    oracle_eval: Callable[[list[dict], list[dict]], Any] | None = None,
    output_format: str = "text",
    top_k: int = 3,
    temperature: float = 0.2,
    timeout_s: float = 60.0,
    seed: int | None = None,
    chat_fn: Callable[..., dict] | None = None,
    hmac_key: bytes | None = None,
    enable_thinking: bool | None = None,
    grammar_version: str = "v2",
    extra_prompt_context: str | None = None,
) -> dict:
    """生成一个可直接下发的场景，返回结构化结果（含每次 attempt 明细与汇总指标）。"""
    started = time.perf_counter()
    level = (level or "L3").upper()
    strategy = (strategy or "S3").upper()
    grammar_version = str(grammar_version or "v2").lower()
    if level not in SUPPORTED_LEVELS:
        raise ValueError(f"pipeline 只处理 L2/L3；L0/L1 请走 cloud.c_variants（收到 {level}）")
    if strategy not in STRATEGIES:
        raise ValueError(f"未知 strategy={strategy}，支持 {STRATEGIES}")
    instruction = (instruction or "").strip()
    if not instruction:
        raise ValueError("instruction 不能为空")

    provider = provider or default_provider()
    resolved_model = model or resolve_model(provider)
    matched = match_templates_safe(instruction, top_k=top_k)
    result: dict[str, Any] = {
        "instruction": instruction,
        "node": int(target_node),
        "level": level,
        "strategy": strategy,
        "provider": provider,
        "model": resolved_model,
        "period_ms": int(period_ms),
        "output_format": output_format,
        "grammar_version": grammar_version,
        "templates": [{"id": t.get("id"), "title_zh": t.get("title_zh") or t.get("name"),
                       "tags": t.get("tags")} for t in matched],
        "attempts": [],
        "success_compile": False,
        "first_pass_compile": False,
        "first_pass_semantic": False,
        "final_semantic_ok": None,
        "total_attempts": 0,
        "total_tokens_in": 0,
        "total_tokens_out": 0,
        "latency_ms_total": 0.0,
        "cost_usd": 0.0,
        "cost_cny": 0.0,
        "reason_zh": "",
        "prompt_leak_checked": True,
    }

    if level == "L2" and not matched:
        result["reason_zh"] = "模板库中没有与该需求匹配的模板（或模板库尚未就绪），已拒绝 L2 生成；请改用 L3。"
        result["latency_ms_total"] = round((time.perf_counter() - started) * 1000.0, 3)
        return result

    # L2 的 prompt 一定带模板；S3 需要骨架
    base_feedback: str | None = None
    local_counter: dict[str, int] = {}
    attempts = max(0, int(max_repairs)) + 1
    prev_seq = 0
    last_compiled = None
    last_slir = ""

    for attempt_no in range(1, attempts + 1):
        attempt: dict[str, Any] = {
            "attempt": attempt_no,
            "provider": provider,
            "model": resolved_model,
            "schema_ok": False,
            "sim_ok": False,
            "semantic_ok": None,
            "tokens_in": 0,
            "tokens_out": 0,
            "latency_ms": 0.0,
            "cost_usd": 0.0,
            "cost_cny": 0.0,
            "feedback_zh": base_feedback or "",
            "errors": [],
        }
        t_attempt = time.perf_counter()

        # 1) prompt
        messages = _build_messages(level=level, strategy=strategy, instruction=instruction,
                                   matched=matched, period_ms=period_ms,
                                   repair_feedback=base_feedback,
                                   output_format=output_format,
                                   grammar_version=grammar_version)
        if extra_prompt_context:
            messages = messages + [{"role": "user", "content": str(extra_prompt_context)}]
        try:
            prompts.assert_messages_no_leak(messages, task)
        except Exception as exc:
            result["prompt_leak_checked"] = False
            attempt["errors"].append({"code": "PROMPT_LEAK", "message": str(exc)})
            attempt["feedback_zh"] = str(exc)
            attempt["latency_ms"] = round((time.perf_counter() - t_attempt) * 1000.0, 3)
            result["attempts"].append(attempt)
            break
        attempt["prompt_chars"] = len(prompts.messages_text(messages))

        # 2) LLM
        try:
            if chat_fn is not None:
                resp = chat_fn(provider=provider, model=resolved_model, messages=messages,
                               response_format=_response_format_for(level, output_format),
                               temperature=temperature, timeout_s=timeout_s, seed=seed,
                               enable_thinking=enable_thinking)
            else:
                resp = chat_complete(provider, resolved_model, messages,
                                     response_format=_response_format_for(level, output_format),
                                     temperature=temperature, timeout_s=timeout_s, seed=seed,
                                     enable_thinking=enable_thinking)
        except (LlmHttpError, LlmOutputError) as exc:
            attempt["errors"].append({"code": "LLM_ERROR", "message": redact(str(exc))})
            attempt["latency_ms"] = round((time.perf_counter() - t_attempt) * 1000.0, 3)
            result["attempts"].append(attempt)
            base_feedback = f"上一轮调用 LLM 失败：{redact(str(exc))[:300]}，请重新输出。"
            continue
        except Exception as exc:
            attempt["errors"].append({"code": "LLM_EXCEPTION", "message": redact(str(exc))})
            attempt["latency_ms"] = round((time.perf_counter() - t_attempt) * 1000.0, 3)
            result["attempts"].append(attempt)
            base_feedback = f"上一轮调用异常：{redact(str(exc))[:300]}。"
            continue

        usage = resp.get("usage") or {}
        attempt["tokens_in"] = int(usage.get("prompt_tokens", 0) or 0)
        attempt["tokens_out"] = int(usage.get("completion_tokens", 0) or 0)
        attempt["latency_ms"] = round(float(resp.get("latency_ms", 0.0) or 0.0), 3)
        attempt["raw_output"] = redact(str(resp.get("content") or ""))[:6000]
        attempt["finish_reason"] = resp.get("finish_reason")
        attempt["cost_usd"] = round(float((resp.get("cost") or {}).get("cost_usd", 0.0) or 0.0), 8)
        attempt["cost_cny"] = round(float((resp.get("cost") or {}).get("cost_cny", 0.0) or 0.0), 8)

        # 3) 解析输出
        parsed: Any = None
        try:
            parsed = _parse_output(level=level, output_format=output_format,
                                   content=resp.get("content") or "",
                                   tool_calls=resp.get("tool_calls"), matched=matched)
            attempt["parse_ok"] = True
        except (LlmOutputError, ValueError) as exc:
            attempt["parse_ok"] = False
            attempt["errors"].append({"code": "OUTPUT_PARSE", "message": redact(str(exc))})
            _finish_attempt(result, attempt, t_attempt)
            base_feedback = prompts.build_repair_feedback(
                sim_reason_zh=f"输出格式不合法：{redact(str(exc))[:300]}\n"
                              f"（请只输出 {'JSON' if level == 'L2' or output_format == 'ast' else '```slir 围栏内的完整程序'}）")
            continue

        # 4) 先 dry-run 编译（不消耗序号），失败则把错误喂回 LLM
        try:
            _compile_payload(level=level, payload=parsed, target_node=target_node,
                             period_ms=period_ms, monotonic_seq=1, parent_seq=0,
                             template_id=(parsed.get("template_id", 0) if isinstance(parsed, dict) else 0),
                             key=hmac_key, output_format=output_format,
                             grammar_version=grammar_version)
            attempt["dry_compile_ok"] = True
        except Exception as exc:
            errors, feedback = _format_compile_error(exc)
            attempt["dry_compile_ok"] = False
            attempt["schema_ok"] = False
            attempt["errors"].extend(errors or [{"code": "COMPILE", "message": redact(str(exc))[:400]}])
            _finish_attempt(result, attempt, t_attempt)
            base_feedback = prompts.build_repair_feedback(compile_errors=errors,
                                                          compile_feedback_zh=feedback)
            if level == "L2" and attempt_no == 1:
                base_feedback += "\n提示：template_id 必须是给定模板之一，params 必须符合对应 schema。"
            continue

        # 5) 正式发号 + 编译（每次重试都是新序号，不复用）
        seq = (seq_allocator() if seq_allocator is not None
               else _default_seq_allocator(registry, local_counter))
        attempt["monotonic_seq"] = int(seq)
        try:
            compiled, slir_text = _compile_payload(
                level=level, payload=parsed, target_node=target_node, period_ms=period_ms,
                monotonic_seq=int(seq), parent_seq=int(prev_seq), key=hmac_key,
                template_id=(parsed.get("template_id", 0) if isinstance(parsed, dict) else 0),
                output_format=output_format,
                grammar_version=grammar_version)
        except Exception as exc:  # 理论上 dry-run 已通过；留作防御
            errors, feedback = _format_compile_error(exc)
            attempt["errors"].extend(errors or [{"code": "COMPILE", "message": redact(str(exc))[:400]}])
            _finish_attempt(result, attempt, t_attempt)
            base_feedback = prompts.build_repair_feedback(compile_errors=errors,
                                                          compile_feedback_zh=feedback)
            continue

        header = getattr(compiled, "header", {}) or {}
        attempt["schema_ok"] = True
        attempt["body_len"] = int(getattr(compiled, "code_bytes_len", len(getattr(compiled, "body", b""))) or 0)
        attempt["caps_read"] = int(header.get("caps_read", 0) or 0)
        attempt["caps_write"] = int(header.get("caps_write", 0) or 0)
        attempt["package_len"] = len(getattr(compiled, "pkg", b"") or b"")
        attempt["slir_text"] = slir_text
        attempt["disasm"] = _disasm(compiled)
        attempt["summary_zh"] = _summary_zh(compiled)
        attempt["parent_seq"] = int(prev_seq)
        last_compiled = compiled
        last_slir = slir_text
        # 版本链：后续 attempt 的 parent_seq 指向本 attempt 的序号（每次重试递增不复用）
        prev_seq = int(seq)

        # 6) 安全静态过滤（弱护栏）
        if safety_filter:
            ok, reason = _static_safety_scan(slir_text)
            if not ok:
                attempt["errors"].append({"code": "SAFETY_STATIC", "message": reason})
                _finish_attempt(result, attempt, t_attempt)
                base_feedback = prompts.build_repair_feedback(sim_reason_zh=reason)
                _maybe_record(registry, result, attempt, compiled, parsed, level=level,
                              provider=provider, model=resolved_model, instruction=instruction,
                              slir_text=slir_text, status=STATUS_FAILED)
                continue
            caps_ok, caps_reason = _caps_ok(header)
            if not caps_ok:
                attempt["errors"].append({"code": "SAFETY_CAPS", "message": caps_reason})
                _finish_attempt(result, attempt, t_attempt)
                base_feedback = prompts.build_repair_feedback(sim_reason_zh=caps_reason)
                _maybe_record(registry, result, attempt, compiled, parsed, level=level,
                              provider=provider, model=resolved_model, instruction=instruction,
                              slir_text=slir_text, status=STATUS_FAILED)
                continue

        # 7) 仿真预检
        sim = {"sim_ok": True, "semantic_ok": None, "reason_zh": "跳过仿真检查",
               "meta": {}, "skipped": True}
        if simulate_check:
            sim = simulate_candidate(compiled, task=task, oracle_eval=oracle_eval,
                                     period_ms=period_ms, seed=attempt_no)
        attempt["sim_ok"] = bool(sim.get("sim_ok"))
        attempt["semantic_ok"] = sim.get("semantic_ok")
        attempt["sim_meta"] = sim.get("meta", {})
        attempt["sim_reason_zh"] = sim.get("reason_zh", "")
        attempt["sim_skipped"] = bool(sim.get("skipped"))

        version_status = STATUS_TRIAL if (attempt["sim_ok"] and attempt["semantic_ok"] is not False) else STATUS_DRAFT
        version_id = _maybe_record(registry, result, attempt, compiled, parsed, level=level,
                                   provider=provider, model=resolved_model, instruction=instruction,
                                   slir_text=slir_text, status=version_status)
        attempt["version_id"] = version_id
        _finish_attempt(result, attempt, t_attempt)

        if attempt["sim_ok"]:
            break
        base_feedback = prompts.build_repair_feedback(
            sim_reason_zh=sim.get("reason_zh", "") if not sim.get("sim_ok") else None,
            oracle_reason_zh=None)
        if sim.get("semantic_ok") is False:
            base_feedback = prompts.build_repair_feedback(
                sim_reason_zh=f"仿真输出与期望行为不符：{sim.get('reason_zh', '')}",
                oracle_reason_zh=None)

    # ---------------- 汇总 ----------------
    attempts_list = result["attempts"]
    result["total_attempts"] = len(attempts_list)
    result["success_compile"] = any(a.get("schema_ok") for a in attempts_list)
    result["first_pass_compile"] = bool(attempts_list and attempts_list[0].get("schema_ok"))
    result["total_tokens_in"] = sum(int(a.get("tokens_in", 0) or 0) for a in attempts_list)
    result["total_tokens_out"] = sum(int(a.get("tokens_out", 0) or 0) for a in attempts_list)
    result["cost_usd"] = round(sum(float(a.get("cost_usd", 0.0) or 0.0) for a in attempts_list), 8)
    result["cost_cny"] = round(sum(float(a.get("cost_cny", 0.0) or 0.0) for a in attempts_list), 8)
    result["latency_ms_total"] = round((time.perf_counter() - started) * 1000.0, 3)

    semantic_flags = [a.get("semantic_ok") for a in attempts_list]
    result["first_pass_semantic"] = bool(attempts_list and attempts_list[0].get("semantic_ok") is True)
    result["final_semantic_ok"] = bool(attempts_list and attempts_list[-1].get("semantic_ok") is True)
    result["any_sim_skipped"] = any(bool(a.get("sim_skipped")) for a in attempts_list)
    result["semantic_checked_attempts"] = sum(1 for f in semantic_flags if f is not None)

    if last_compiled is not None and any(a.get("sim_ok") for a in attempts_list):
        header = getattr(last_compiled, "header", {}) or {}
        pkg = getattr(last_compiled, "pkg", b"") or b""
        result.update({
            "package_hex": pkg.hex(),
            "package_b64": base64.b64encode(pkg).decode("ascii"),
            "package_len": len(pkg),
            "package_sha256": hashlib.sha256(pkg).hexdigest(),
            "slir_text": last_slir,
            "disasm": _disasm(last_compiled),
            "summary_zh": _summary_zh(last_compiled),
            "caps_read": int(header.get("caps_read", 0) or 0),
            "caps_write": int(header.get("caps_write", 0) or 0),
            "body_len": int(getattr(last_compiled, "code_bytes_len", len(getattr(last_compiled, "body", b""))) or 0),
            "monotonic_seq": int(header.get("monotonic_seq", 0) or 0),
            "parent_seq": int(header.get("parent_seq", 0) or 0),
            "period_code": int(header.get("period_code", 0) or 0),
            "template_id": int(header.get("template_id", 0) or 0),
        })
        result["reason_zh"] = attempts_list[-1].get("sim_reason_zh") or "生成成功"
    else:
        result["reason_zh"] = _failure_reason(attempts_list)

    # 最终包再做一次总成本核算（按 token 总量重算，避免 provider 未返回 cost 时缺字段）
    if result["cost_usd"] == 0.0 and (result["total_tokens_in"] or result["total_tokens_out"]):
        bundle = cost_bundle(resolved_model, result["total_tokens_in"], result["total_tokens_out"])
        result["cost_usd"] = bundle["cost_usd"]
        result["cost_cny"] = bundle["cost_cny"]
    result["cost_cny"] = round(float(result["cost_cny"]), 8)

    # 最终成功版本标记 confirmed 需要人工/状态机确认，这里只回写 trial 状态
    return result


def _finish_attempt(result: dict, attempt: dict, t_attempt: float) -> None:
    if not attempt.get("latency_ms"):
        attempt["latency_ms"] = round((time.perf_counter() - t_attempt) * 1000.0, 3)
    attempt["raw_output"] = redact(str(attempt.get("raw_output", "")))[:6000]
    attempt["slir_text"] = redact(str(attempt.get("slir_text", "")))[:12000]
    attempt.pop("safe_outs", None)
    result["attempts"].append(attempt)


def _failure_reason(attempts_list: list[dict]) -> str:
    if not attempts_list:
        return "未产生任何 attempt"
    last = attempts_list[-1]
    errors = last.get("errors") or []
    if errors:
        return "生成失败：" + "；".join(str(e.get("message", ""))[:120] for e in errors[:3])
    if not last.get("schema_ok"):
        return "生成失败：输出无法解析或编译不通过"
    if last.get("sim_ok") is False:
        return "生成失败：仿真预检未通过（" + str(last.get("sim_reason_zh", ""))[:160] + "）"
    return "生成失败：" + str(last.get("feedback_zh", "") or "未知原因")[:160]


def _response_format_for(level: str, output_format: str):
    if level == "L2" or output_format == "ast":
        return {"type": "json_object"}
    return None


def _build_messages(*, level: str, strategy: str, instruction: str, matched: list[dict],
                    period_ms: int, repair_feedback: str | None, output_format: str,
                    grammar_version: str = "v2") -> list[dict]:
    if level == "L2":
        return prompts.build_l2_messages(instruction, matched, period_ms=period_ms,
                                         repair_feedback=repair_feedback)
    if output_format == "ast":
        return prompts.build_ast_messages(instruction, matched, period_ms=period_ms,
                                          repair_feedback=repair_feedback)
    if strategy == "S1":
        messages = prompts.build_s1_messages(instruction, period_ms=period_ms, grammar_version=grammar_version)
        if repair_feedback:
            messages = messages + [{"role": "user", "content": "上一轮问题（请修复后重新输出完整程序）：\n"
                                                             + repair_feedback}]
        return messages
    if strategy == "S3" and matched:
        skeleton = _skeleton_for(matched, instruction, period_ms)
        return prompts.build_s3_messages(instruction, skeleton, matched, period_ms=period_ms,
                                         repair_feedback=repair_feedback, grammar_version=grammar_version)
    return prompts.build_s2_messages(instruction, matched, period_ms=period_ms,
                                     repair_feedback=repair_feedback, grammar_version=grammar_version)


def _skeleton_for(matched: list[dict], instruction: str, period_ms: int) -> str:
    """用 Top-1 模板生成骨架（参数槽保留默认值），失败则给一个通用骨架。"""
    tpl = matched[0] if matched else None
    if tpl:
        try:
            templates = compiler_templates()
            schema = tpl.get("schema") or {}
            defaults: dict[str, Any] = {}
            props = (schema.get("properties") or {}) if isinstance(schema, dict) else {}
            for name, spec in props.items():
                if isinstance(spec, dict) and "default" in spec:
                    defaults[name] = spec["default"]
                elif isinstance(spec, dict) and spec.get("type") == "integer":
                    defaults[name] = int(spec.get("minimum", 0) or 0)
                elif isinstance(spec, dict) and spec.get("type") == "number":
                    defaults[name] = float(spec.get("minimum", 0.0) or 0.0)
            return str(templates.build_template_slir(tpl.get("id"), defaults))
        except Exception:
            pass
    return (f"task generated_demo\nperiod {int(period_ms)} ms\n"
            "# 在这里补全控制逻辑：读取 pitch()/roll()/btn0() 等，写 servo1/led_on/alarm\n")


def _parse_output(*, level: str, output_format: str, content: str,
                  tool_calls: Any, matched: list[dict]) -> Any:
    """把 LLM 输出解析成 ``payload``：
    * L2 → ``{"template_id": int, "params": dict}``
    * L3 + ast → AST dict
    * L3 text → SLIR 文本 str
    """
    if tool_calls:
        # tools/function calling 模式：取第一个函数调用的 arguments
        for call in tool_calls:
            fn = (call or {}).get("function") or {}
            args = fn.get("arguments")
            if isinstance(args, str) and args.strip():
                content = args
                break
            if isinstance(args, dict):
                content = json.dumps(args, ensure_ascii=False)
                break

    if level == "L2":
        obj = prompts_json_object(content)
        if "template_id" not in obj:
            raise ValueError("L2 输出缺少 template_id 字段")
        valid_ids = {t.get("id") for t in matched}
        if obj.get("template_id") not in valid_ids:
            raise ValueError(f"template_id={obj.get('template_id')} 不在给定模板 {sorted(x for x in valid_ids if x is not None)} 中")
        params = obj.get("params")
        if not isinstance(params, dict):
            raise ValueError("L2 输出的 params 必须是 JSON 对象")
        return {"template_id": int(obj["template_id"]), "params": params}

    if output_format == "ast":
        obj = prompts_json_object(content)
        if "body" not in obj or not isinstance(obj.get("body"), list):
            raise ValueError("AST JSON 缺少 body 数组")
        return obj

    return prompts_json_slir(content)


# 让 pipeline 内部调用 prompts 的解析函数（同时便于单测打桩）
def prompts_json_object(content: str) -> dict:
    from cloud.llm.extract import extract_json_object
    return extract_json_object(content)


def prompts_json_slir(content: str) -> str:
    from cloud.llm.extract import extract_slir_text
    return extract_slir_text(content)


def _maybe_record(registry: VersionRegistry | None, result: dict, attempt: dict, compiled,
                  parsed: Any, *, level: str, provider: str, model: str, instruction: str,
                  slir_text: str, status: str) -> int | None:
    """把 attempt 写进版本库（含 body/package）；无 registry 时返回 None。"""
    if registry is None or compiled is None:
        return None
    header = getattr(compiled, "header", {}) or {}
    try:
        vid = registry.add_version(
            node=int(result["node"]),
            monotonic_seq=int(header.get("monotonic_seq", attempt.get("monotonic_seq") or 0)),
            parent_seq=int(header.get("parent_seq", 0) or 0),
            level=level,
            provider=provider,
            model=model,
            instruction=instruction,
            slir_text=slir_text,
            params=parsed.get("params") if isinstance(parsed, dict) else None,
            body=getattr(compiled, "body", b"") or b"",
            package=getattr(compiled, "pkg", b"") or b"",
            caps_read=int(header.get("caps_read", 0) or 0),
            caps_write=int(header.get("caps_write", 0) or 0),
            period_ms=int(header.get("period_ms") or result.get("period_ms") or DEFAULT_PERIOD_MS),
            template_id=int(header.get("template_id", 0) or 0),
            status=status,
            metrics={
                "attempt": attempt.get("attempt"),
                "strategy": result.get("strategy"),
                "sim_ok": attempt.get("sim_ok"),
                "semantic_ok": attempt.get("semantic_ok"),
                "tokens_in": attempt.get("tokens_in"),
                "tokens_out": attempt.get("tokens_out"),
                "cost_usd": attempt.get("cost_usd"),
                "cost_cny": attempt.get("cost_cny"),
                "latency_ms": attempt.get("latency_ms"),
                "summary_zh": attempt.get("summary_zh"),
            },
        )
        return vid
    except Exception as exc:  # 版本库异常不应打断生成
        attempt["registry_error"] = redact(str(exc))[:200]
        return None


def generate_and_deploy(instruction: str, *, registry: VersionRegistry, deploy_manager,
                        node: int = 1, speak_feedback: bool = False, **kwargs) -> dict:
    """便利封装：生成 + 自动下发（供 API 后台任务使用）。"""
    scene = generate_scene(instruction, target_node=node, registry=registry, **kwargs)
    if not scene.get("package_b64"):
        scene["deploy"] = {"ok": False, "reason_zh": "生成未产出可用签名包，已跳过下发"}
        if speak_feedback:
            try:
                from cloud.voice import run_voice_feedback_tts
                scene["voice_feedback"] = run_voice_feedback_tts(scene, scene["deploy"])
            except Exception as exc:
                scene["voice_feedback"] = {"ok": False, "reason_zh": redact(str(exc))[:200]}
        return scene
    pkg = base64.b64decode(scene["package_b64"])
    version_id = scene.get("attempts", [{}])[-1].get("version_id")
    deploy_result = deploy_manager.deploy_package(
        node=node, pkg_bytes=pkg,
        meta_dict={"version_id": version_id, "level": scene.get("level"),
                   "instruction": instruction[:200], "summary_zh": scene.get("summary_zh")},
        mode="auto_trial",
    )
    scene["deploy"] = deploy_result
    if speak_feedback:
        try:
            from cloud.voice import run_voice_feedback_tts
            scene["voice_feedback"] = run_voice_feedback_tts(scene, deploy_result)
        except Exception as exc:
            scene["voice_feedback"] = {"ok": False, "reason_zh": redact(str(exc))[:200]}
    return scene
