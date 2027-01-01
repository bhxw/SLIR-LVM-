"""L0（自由 C）与 L1（模板 C 注入）生成 + 静态安全黑名单 + App `.bin` 链接封装。

与 L3 的 SafeVM 字节码链路不同，L0/L1 走 **完整 C 编译烧录** 路径（冻结规范 §6）：
* L0：LLM 生成完整 ``user_hook.c``（只允许 ``user_hook_reset`` / ``user_hook_tick`` 两个函数）；
* L1：LLM 只生成 ``user_hook_tick`` 的函数体片段，嵌进固定模板的
  ``/* USER_LOGIC_BEGIN */ ... /* USER_LOGIC_END */`` 之间；
* 生成后调用 ``trustlogic/stm32/link_user_hook.py --hook-c <path> --out-bin <bin> --node <1|2>``
  链接出完整 App ``.bin``（脚本尚未就绪时返回明确的"编译不可用"错误，绝不假装成功）；
* 对 C 代码做**弱护栏**静态黑名单检查（死循环/关中断/软复位/外设地址/FLASH 操作/裸 volatile 指针），
  命中把中文提示喂回 LLM 重试；消融实验可用 ``enable_static_blacklist=False`` 关闭。

产物目录默认 ``cloud/generated/``（本子代理写作用域内），不污染其他模块目录。
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from cloud import prompts
from cloud.env_utils import redact
from cloud.llm import (LlmHttpError, LlmOutputError, chat_complete,
                       default_provider, resolve_model)
from cloud.llm.extract import extract_code_block
from cloud.registry import STATUS_DRAFT, STATUS_TRIAL, VersionRegistry

_TRUSTLOGIC_DIR = Path(__file__).resolve().parents[1]
STUDIO_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = STUDIO_DIR / "generated"
LINK_SCRIPT = _TRUSTLOGIC_DIR / "stm32" / "link_user_hook.py"
TEMPLATE_FILE = _TRUSTLOGIC_DIR / "stm32" / "app" / "stm32_user_hook_template.c"

# 固定 L1 模板（若 stm32/app/stm32_user_hook_template.c 已由并行任务产出则优先用文件）
STM32_USER_HOOK_TEMPLATE = """/* TrustLogic L1 用户逻辑注入模板（框架固定，只有 USER_LOGIC 区间会被替换） */
#include <stdint.h>
#include "user_hook.h"

/* 框架提供的基础状态变量（LLM 片段可以直接读写） */
static float    state_x;      /* 通用状态量（初始 0.0f） */
static uint32_t state_ms;     /* 上次动作时间戳（ms） */

void user_hook_reset(void)
{
    state_x  = 0.0f;
    state_ms = 0u;
    /* USER_RESET_BEGIN */
    /* USER_RESET_END */
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    (void)in;
    (void)out;
    (void)now_ms;
    /* USER_LOGIC_BEGIN */
    /* USER_LOGIC_END */
}
"""

# 危险写法黑名单（L1 弱护栏；不作为万能防线）
C_BLACKLIST: tuple[tuple[str, str], ...] = (
    (r"while\s*\(\s*1\s*\)", "while(1) 死循环"),
    (r"for\s*\(\s*;\s*;\s*\)", "for(;;) 死循环"),
    (r"\b__disable_irq\b", "关中断 __disable_irq"),
    (r"\bNVIC_SystemReset\b", "软复位 NVIC_SystemReset"),
    (r"0x4002", "外设寄存器基址 0x4002xxxx"),
    (r"0xE000", "内核私有外设 0xE000xxxx"),
    (r"\bFLASH_[A-Z]", "FLASH_* 擦写操作"),
    (r"\*\s*\(\s*volatile", "未授权 volatile 指针访问"),
    (r"\b__asm\b|\basm\s+volatile\b", "内联汇编"),
    (r"\bmalloc\s*\(|\bfree\s*\(", "动态内存分配"),
)


def load_l1_template() -> str:
    """优先用并行任务产出的模板文件，没有则用本文件内置的等价模板。"""
    try:
        if TEMPLATE_FILE.is_file():
            text = TEMPLATE_FILE.read_text(encoding="utf-8")
            if "USER_LOGIC_BEGIN" in text and "USER_LOGIC_END" in text:
                return text
    except OSError:
        pass
    return STM32_USER_HOOK_TEMPLATE


def check_c_blacklist(code: str) -> list[dict]:
    """返回命中的黑名单项列表（每项含 pattern/name/line）。"""
    hits: list[dict] = []
    for pattern, name in C_BLACKLIST:
        for m in re.finditer(pattern, code or ""):
            line_no = (code or "")[: m.start()].count("\n") + 1
            hits.append({"pattern": pattern, "name": name, "line": line_no,
                         "snippet": (code or "").splitlines()[line_no - 1].strip()[:120]
                         if 0 < line_no <= len((code or "").splitlines()) else ""})
    return hits


def guard_c_source(code: str) -> tuple[bool, list[dict], str]:
    """静态检查 C 源码，返回 ``(ok, hits, 中文反馈)``。"""
    hits = check_c_blacklist(code)
    if not hits:
        return True, [], ""
    lines = [f"- 第 {h['line']} 行使用了「{h['name']}」：{h['snippet']}" for h in hits[:6]]
    feedback = ("生成代码命中安全黑名单（MCU 上会死机/破坏固件，必须改成每拍返回、无外设直写的写法）：\n"
                + "\n".join(lines))
    return False, hits, feedback


def detect_user_hook_functions(code: str) -> dict:
    """粗略检查是否实现了两个必需函数（正则级，不做完整 C 解析）。"""
    return {
        "has_reset": bool(re.search(r"\buser_hook_reset\s*\(\s*void\s*\)", code or "")),
        "has_tick": bool(re.search(r"\buser_hook_tick\s*\(", code or "")),
    }


def assemble_l1_source(fragment: str, template: str | None = None) -> str:
    """把 LLM 片段嵌进模板的 USER_LOGIC 区间（替换标记之间的全部内容）。"""
    template = template if template is not None else load_l1_template()
    begin_marker = "/* USER_LOGIC_BEGIN */"
    end_marker = "/* USER_LOGIC_END */"
    if begin_marker not in template or end_marker not in template:
        raise ValueError("L1 模板缺少 USER_LOGIC_BEGIN/USER_LOGIC_END 标记")
    start = template.index(begin_marker) + len(begin_marker)
    end = template.index(end_marker)
    body = "\n".join("    " + line.strip() for line in (fragment or "").strip().splitlines() if line.strip())
    return template[:start] + "\n" + body + "\n    " + template[end:]


def link_user_hook(hook_c: str | Path, out_bin: str | Path, node: int = 1,
                   *, timeout_s: float = 180.0, python_exe: str | None = None) -> dict:
    """调用 ``stm32/link_user_hook.py`` 链接出 App ``.bin``（缺失/失败时返回结构化错误）。"""
    hook_c = Path(hook_c)
    out_bin = Path(out_bin)
    if not hook_c.is_file():
        return {"ok": False, "available": LINK_SCRIPT.is_file(),
                "reason_zh": f"hook C 文件不存在：{hook_c}"}
    if not LINK_SCRIPT.is_file():
        return {"ok": False, "available": False,
                "reason_zh": f"链接脚本尚未就绪（{LINK_SCRIPT}），C 变体编译不可用；"
                             f"可先做静态检查与源码归档，待 stm32 任务完成后重试。"}
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    cmd = [python_exe or sys.executable, str(LINK_SCRIPT), "--hook-c", str(hook_c),
           "--out-bin", str(out_bin), "--node", str(int(node))]
    started = time.perf_counter()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "available": True, "reason_zh": f"链接进程异常：{exc}", "cmd": cmd}
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    stdout = redact((proc.stdout or ""))[-4000:]
    stderr = redact((proc.stderr or ""))[-4000:]
    if proc.returncode != 0 or not out_bin.is_file():
        return {"ok": False, "available": True, "returncode": proc.returncode,
                "reason_zh": f"链接失败（退出码 {proc.returncode}）", "stdout": stdout,
                "stderr": stderr, "cmd": cmd, "elapsed_ms": elapsed_ms}
    data = out_bin.read_bytes()
    return {"ok": True, "available": True, "bin_path": str(out_bin),
            "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "elapsed_ms": elapsed_ms, "stdout": stdout[-1000:], "stderr": stderr[-1000:]}


def _write_source(out_dir: Path, name: str, source: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / name
    path.write_text(source, encoding="utf-8")
    return path


def generate_c_variant(
    instruction: str,
    *,
    level: str = "L0",
    node: int = 1,
    provider: str | None = None,
    model: str | None = None,
    period_ms: int = 50,
    out_dir: str | Path | None = None,
    enable_static_blacklist: bool = True,
    max_repairs: int = 2,
    registry: VersionRegistry | None = None,
    chat_fn: Callable[..., dict] | None = None,
    link: bool = True,
    temperature: float = 0.2,
    timeout_s: float = 60.0,
    enable_thinking: bool | None = None,
) -> dict:
    """生成 L0/L1 的 C 变体（含静态检查、可选链接、版本入库），返回结构化结果。"""
    started = time.perf_counter()
    level = (level or "L0").upper()
    if level not in ("L0", "L1"):
        raise ValueError(f"c_variants 只处理 L0/L1（收到 {level}）")
    instruction = (instruction or "").strip()
    if not instruction:
        raise ValueError("instruction 不能为空")
    provider = provider or default_provider()
    out_dir = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
    resolved_model = model or resolve_model(provider, purpose="code")
    template = load_l1_template()
    result: dict[str, Any] = {
        "instruction": instruction, "level": level, "node": int(node),
        "provider": provider, "model": resolved_model, "attempts": [],
        "static_guard_hit": False, "guard_hits": [], "link_ok": False,
        "success_compile": False, "used_safevm": False,
        "note_zh": "L0/L1 走 C 编译烧录链路（不走 SafeVM 字节码），用于与 L3 同基准对照",
    }
    base_feedback: str | None = None
    source: str = ""
    attempts = max(0, int(max_repairs)) + 1

    for attempt_no in range(1, attempts + 1):
        attempt: dict[str, Any] = {"attempt": attempt_no, "guard_hit": False,
                                   "tokens_in": 0, "tokens_out": 0, "latency_ms": 0.0}
        t_attempt = time.perf_counter()
        if level == "L0":
            messages = prompts.build_l0_c_messages(instruction, period_ms=period_ms,
                                                   repair_feedback=base_feedback)
        else:
            messages = prompts.build_l1_c_messages(instruction, template, period_ms=period_ms,
                                                   repair_feedback=base_feedback)
        try:
            if chat_fn is not None:
                resp = chat_fn(provider=provider, model=resolved_model, messages=messages,
                               response_format=None, temperature=temperature,
                               timeout_s=timeout_s, seed=None, enable_thinking=enable_thinking)
            else:
                resp = chat_complete(provider, resolved_model, messages, None,
                                     temperature, timeout_s, enable_thinking=enable_thinking)
        except (LlmHttpError, LlmOutputError) as exc:
            attempt["error"] = redact(str(exc))[:400]
            attempt["latency_ms"] = round((time.perf_counter() - t_attempt) * 1000.0, 3)
            result["attempts"].append(attempt)
            base_feedback = f"上一轮 LLM 调用失败：{redact(str(exc))[:200]}"
            continue

        usage = resp.get("usage") or {}
        attempt["tokens_in"] = int(usage.get("prompt_tokens", 0) or 0)
        attempt["tokens_out"] = int(usage.get("completion_tokens", 0) or 0)
        attempt["latency_ms"] = round(float(resp.get("latency_ms", 0.0) or 0.0), 3)
        attempt["cost_usd"] = float((resp.get("cost") or {}).get("cost_usd", 0.0) or 0.0)
        attempt["cost_cny"] = float((resp.get("cost") or {}).get("cost_cny", 0.0) or 0.0)

        try:
            raw_code = extract_code_block(resp.get("content") or "")
        except LlmOutputError as exc:
            attempt["error"] = redact(str(exc))[:300]
            result["attempts"].append(attempt)
            base_feedback = "上一轮没有返回 C 代码块，请只输出 ```c 围栏内的代码。"
            continue

        attempt["raw_chars"] = len(raw_code)
        if level == "L0":
            source = raw_code
            if "user_hook_tick" not in source:
                attempt["error"] = "L0 代码缺少 user_hook_tick 实现"
                result["attempts"].append(attempt)
                base_feedback = "缺少 user_hook_tick 函数，请实现固定接口中的两个函数。"
                continue
            funcs = detect_user_hook_functions(source)
            if not funcs["has_reset"]:
                source = source.rstrip() + "\n\nvoid user_hook_reset(void)\n{\n}\n"
        else:
            source = assemble_l1_source(raw_code, template)
            if not source:
                attempt["error"] = "L1 片段为空"
                result["attempts"].append(attempt)
                base_feedback = "片段为空，请输出 user_hook_tick 函数体。"
                continue
        attempt["source_chars"] = len(source)
        attempt["source_sha256"] = hashlib.sha256(source.encode("utf-8")).hexdigest()

        # 静态黑名单（可被消融实验关闭）
        guard_ok, hits, feedback = (True, [], "")
        if enable_static_blacklist:
            guard_ok, hits, feedback = guard_c_source(source)
        attempt["guard_hit"] = bool(hits)
        attempt["guard_names"] = [h["name"] for h in hits]
        if hits:
            result["static_guard_hit"] = True
            result["guard_hits"] = hits
        if not guard_ok:
            attempt["error"] = feedback
            attempt["latency_ms"] = round((time.perf_counter() - t_attempt) * 1000.0, 3)
            result["attempts"].append(attempt)
            base_feedback = feedback
            continue

        # 写源码文件（在 cloud/generated/ 内）
        stem = f"{level.lower()}_{int(node)}_{attempt_no}_{time.strftime('%H%M%S')}"
        hook_path = _write_source(out_dir, stem + "_user_hook.c", source)
        attempt["hook_c_path"] = str(hook_path)
        result["hook_c_path"] = str(hook_path)
        result["source"] = source
        result["source_sha256"] = attempt["source_sha256"]

        if link:
            bin_path = out_dir / (stem + "_app.bin")
            link_result = link_user_hook(hook_path, bin_path, node)
            attempt["link"] = link_result
            result["link_ok"] = bool(link_result.get("ok"))
            result["link_result"] = link_result
            if link_result.get("ok"):
                result["bin_path"] = link_result.get("bin_path")
                result["bin_sha256"] = link_result.get("sha256")
                result["bin_size_bytes"] = link_result.get("size_bytes")
                result["success_compile"] = True
        else:
            result["success_compile"] = True
            result["link_result"] = {"ok": False, "available": LINK_SCRIPT.is_file(),
                                     "reason_zh": "调用方关闭了 link（只生成源码做静态检查）"}

        attempt["latency_ms"] = round((time.perf_counter() - t_attempt) * 1000.0, 3)
        result["attempts"].append(attempt)

        if result["success_compile"]:
            break
        base_feedback = (result.get("link_result") or {}).get("reason_zh") or "编译链接失败，请检查 C 语法与接口签名"

    result["total_attempts"] = len(result["attempts"])
    result["total_tokens_in"] = sum(int(a.get("tokens_in", 0) or 0) for a in result["attempts"])
    result["total_tokens_out"] = sum(int(a.get("tokens_out", 0) or 0) for a in result["attempts"])
    result["cost_usd"] = round(sum(float(a.get("cost_usd", 0.0) or 0.0) for a in result["attempts"]), 8)
    result["cost_cny"] = round(sum(float(a.get("cost_cny", 0.0) or 0.0) for a in result["attempts"]), 8)
    result["latency_ms_total"] = round((time.perf_counter() - started) * 1000.0, 3)
    if not result["success_compile"]:
        last = result["attempts"][-1] if result["attempts"] else {}
        result["reason_zh"] = str(last.get("error") or (result.get("link_result") or {}).get("reason_zh")
                                    or "C 变体生成失败")

    # 版本入库（C 路径把 .bin 当 body 存，便于时间线统一展示）
    if registry is not None:
        try:
            bin_bytes = b""
            if result.get("bin_path") and Path(result["bin_path"]).is_file():
                bin_bytes = Path(result["bin_path"]).read_bytes()
            seq = registry.allocate_seq()
            vid = registry.add_version(
                node=int(node), monotonic_seq=seq, level=level, provider=provider,
                model=resolved_model, instruction=instruction,
                slir_text="", params=None, body=bin_bytes or (result.get("source") or "").encode("utf-8"),
                package=None, caps_read=0, caps_write=0, period_ms=int(period_ms),
                template_id=0,
                status=STATUS_TRIAL if result["success_compile"] else STATUS_DRAFT,
                metrics={"c_variant": True, "static_guard_hit": result["static_guard_hit"],
                         "link_ok": result["link_ok"], "attempts": result["total_attempts"],
                         "source_sha256": result.get("source_sha256")},
            )
            result["version_id"] = vid
            result["monotonic_seq"] = seq
        except Exception as exc:
            result["registry_error"] = redact(str(exc))[:200]
    return result
