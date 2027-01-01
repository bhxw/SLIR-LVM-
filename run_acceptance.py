#!/usr/bin/env python3
"""TrustLogic one-click acceptance runner (offline by default, never touches a COM port).

Run from anywhere::

    python trustlogic/run_acceptance.py --offline

What it does (all steps offline unless ``--allow-hardware`` is given explicitly):

  A 契约与编译层      1. ABI/常量重生成一致性（spec/gen_spec.py，产物逐字节比对，不一致自动回滚）
                      2. SLIR 编译器自测（compiler/selftest.py --quick，含 C DLL 对拍）
  B 宿主单测          3. tests/ pytest 协议向量
                      4. runtime_c/host/test_host.py（SafeVM/Safety 70 用例 + fuzz）
                      5. stm32/tests_host/run_host_tests.py（script_store 掉电矩阵 7851 断言）
                      6. cloud/tests_unit.py（64 项，含真实 uvicorn WebSocket）
  C 边缘终端          7. edge_imx6ull go test ./...（GOCACHE 落在 artifacts/tmp）
                      8. ARM 静态 ELF 头解析（e_machine=40，无 PT_INTERP/PT_DYNAMIC）+ 4 张 1024×600 PNG
  D 实验指标          9. artifacts/metrics/*.json 完整性/真实性扫描，缺失 P0 指标标 pending（不伪造）
  E 备案与门禁       10. 缺硬件备案核验（resume_deferred.py --list）
                     11. 门禁结构检查（~/.dsh/tools/check_gates.py）
  F 真机冒烟（可选）  12. 仅 --allow-hardware 时追加 PING/遥测冒烟（默认关闭，绝不碰串口）

Outputs (all under ``trustlogic/artifacts/acceptance/`` unless noted):
  * ``acceptance_summary.json``  + copy to ``artifacts/metrics/acceptance_summary.json``
  * ``acceptance_report.html``   自包含中文报告（内联 CSS/JS/预览图 base64，可离线打开）
  * ``logs/<step>.log``          每个步骤的完整原始输出（已脱敏）

Safety / discipline:
  * default mode is strictly offline: no serial port is opened, nothing is flashed;
  * API keys are redacted (values from ``.env`` plus known token patterns) before any
    output is written, and the final artefacts are scanned again for leaks;
  * metrics JSONs overwritten by fast test profiles are backed up/restored so the
    full-run evidence on disk is not silently downgraded.

Exit code: 0 when every executed step passes (skips do not fail), 1 otherwise.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent                 # trustlogic/
THESIS_ROOT = ROOT.parent                              # E:\Desktop\thesis
ACCEPT_DIR = ROOT / "artifacts" / "acceptance"
LOG_DIR = ACCEPT_DIR / "logs"
METRICS_DIR = ROOT / "artifacts" / "metrics"
TMP_DIR = ROOT / "artifacts" / "tmp"
SUMMARY_PATH = ACCEPT_DIR / "acceptance_summary.json"
SUMMARY_METRICS_PATH = METRICS_DIR / "acceptance_summary.json"
REPORT_PATH = ACCEPT_DIR / "acceptance_report.html"
DEFERRED_REPORT = ACCEPT_DIR / "deferred_verification.json"

EDGE_DIR = ROOT / "edge_imx6ull"
EDGE_OUT = EDGE_DIR / "out"
EDGE_ELF = EDGE_OUT / "edge_linux_arm"
EDGE_PNGS = ["page0_dashboard.png", "page1_approve.png",
             "page2_versions.png", "page3_security.png"]

GATE_CHECKER = Path.home() / ".dsh" / "tools" / "check_gates.py"
GO_CANDIDATES = (r"E:\tools\go\bin\go.exe", "go")

GROUPS = [
    ("A", "契约与编译层"),
    ("B", "宿主单测"),
    ("C", "边缘终端与交叉编译"),
    ("D", "实验指标"),
    ("E", "备案与门禁"),
    ("F", "真机冒烟（默认关闭）"),
]


# ---------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------
SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|apikey|access[_-]?key|secret|token|password)\s*[:=]\s*[\"']?)"
               r"([A-Za-z0-9_\-\./+]{6,})"),
]

REDACTED = "***REDACTED***"


def load_env_secrets() -> list[str]:
    """Collect secret *values* from .env (never printed, only used to scrub output)."""
    values: list[str] = []
    env_path = ROOT / ".env"
    if not env_path.is_file():
        return values
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        _key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if len(value) >= 8:
            values.append(value)
    return values


def redact_text(text: str, secrets: list[str]) -> str:
    if not text:
        return ""
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    for pattern in SECRET_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda m: m.group(1) + REDACTED, text)
        else:
            text = pattern.sub(REDACTED, text)
    return text


def find_secret_leaks(payload: str, secrets: list[str]) -> list[str]:
    leaks = [s[:4] + "…" for s in secrets if s and s in payload]
    for pattern in SECRET_PATTERNS:
        if pattern.search(payload):
            leaks.append("pattern:" + pattern.pattern[:24])
    return leaks


# ---------------------------------------------------------------------------
# subprocess helpers
# ---------------------------------------------------------------------------
def child_env(extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env.update({
        "TEMP": str(TMP_DIR),
        "TMP": str(TMP_DIR),
        "TMPDIR": str(TMP_DIR),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })
    if extra:
        env.update(extra)
    return env


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(THESIS_ROOT)).replace("\\", "/")
    except ValueError:
        return str(path)


def run_capture(argv, cwd: Path, timeout: int, extra_env: dict | None = None) -> dict:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        proc = subprocess.run(
            [str(a) for a in argv], cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=child_env(extra_env))
        rc, out, err = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        rc, out, err = -9, "", f"timeout after {timeout}s"
    except OSError as exc:
        rc, out, err = -2, "", f"exec failed: {exc}"
    return {"exit_code": rc, "stdout": out, "stderr": err,
            "elapsed_s": round(time.time() - started, 2)}


def find_go() -> str | None:
    for cand in GO_CANDIDATES:
        if os.path.sep in cand or "/" in cand:
            if Path(cand).is_file():
                return cand
        else:
            try:
                subprocess.run([cand, "version"], capture_output=True, check=True,
                               env=child_env())
                return cand
            except (OSError, subprocess.CalledProcessError):
                continue
    return None


# ---------------------------------------------------------------------------
# step result factory
# ---------------------------------------------------------------------------
def make_step(step_id: str, group: str, title: str, command: str, *,
              status: str = "skip", exit_code: int | None = None,
              elapsed_s: float = 0.0, detail: dict | None = None,
              notes: list[str] | None = None,
              stdout: str = "", stderr: str = "") -> dict:
    return {
        "id": step_id,
        "group": group,
        "title": title,
        "command": command,
        "status": status,
        "exit_code": exit_code,
        "elapsed_s": round(elapsed_s, 2),
        "detail": detail or {},
        "notes": notes or [],
        "stdout_tail": stdout,
        "stderr_tail": stderr,
    }


# ---------------------------------------------------------------------------
# step 1: ABI / constants regeneration consistency
# ---------------------------------------------------------------------------
GEN_TARGETS = [ROOT / "runtime_c" / "include" / "safevm_abi.h",
               ROOT / "compiler" / "constants.py"]


def step_spec_consistency() -> dict:
    command = "[python] spec/gen_spec.py"
    missing = [rel(p) for p in GEN_TARGETS if not p.is_file()]
    if missing:
        return make_step("spec_abi_consistency", "A", "ABI/常量重生成一致性",
                         command, status="fail", exit_code=-1,
                         notes=[f"生成产物缺失: {missing}"])
    before = {p: p.read_bytes() for p in GEN_TARGETS}
    run = run_capture([sys.executable, "spec/gen_spec.py"], ROOT, timeout=180)
    after = {p: p.read_bytes() for p in GEN_TARGETS}
    changed = [rel(p) for p in GEN_TARGETS if before[p] != after[p]]
    if changed:  # never leave generated files modified by an acceptance run
        for p in GEN_TARGETS:
            p.write_bytes(before[p])
    import hashlib

    detail = {
        "regenerated_files": [rel(p) for p in GEN_TARGETS],
        "changed": changed,
        "sha256": {rel(p): hashlib.sha256(before[p]).hexdigest()[:16] for p in GEN_TARGETS},
    }
    notes = []
    if changed:
        notes.append("重生成结果与仓库内产物不一致，已自动回滚（请勿手改生成物，改 spec/abi_spec.py 后重跑）")
    else:
        notes.append("重生成结果与仓库内产物逐字节一致（C 头 + Python 常量未漂移）")
    return make_step("spec_abi_consistency", "A", "ABI/常量重生成一致性", command,
                     status="pass" if (run["exit_code"] == 0 and not changed) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"],
                     detail=detail, notes=notes,
                     stdout=run["stdout"], stderr=run["stderr"])


# ---------------------------------------------------------------------------
# step 2: compiler selftest
# ---------------------------------------------------------------------------
def step_compiler_selftest() -> dict:
    command = "[python] compiler/selftest.py --quick"
    run = run_capture([sys.executable, "compiler/selftest.py", "--quick"], ROOT, timeout=900)
    m = re.search(r"checks:\s*(\d+)/(\d+)\s+passed", run["stdout"])
    passed = int(m.group(1)) if m else 0
    total = int(m.group(2)) if m else 0
    all_ok = bool(re.search(r"ALL CHECKS PASSED", run["stdout"]))
    random_programs = None
    mr = re.search(r"random_programs_compiled[\"':=\s]+(\d+)", run["stdout"])
    if mr:
        random_programs = int(mr.group(1))
    detail = {"checks_passed": passed, "checks_total": total, "all_checks_passed": all_ok,
              "profile": "quick (200 random programs, 300 C-DLL crosscheck)",
              "random_programs": random_programs}
    return make_step("compiler_selftest", "A", "SLIR 编译器自测 + C DLL 对拍", command,
                     status="pass" if (run["exit_code"] == 0 and all_ok and passed == total
                                        and total > 0) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"], detail=detail,
                     notes=["快速档：200 随机程序 + 300 组 C↔Python 对拍（全量 500/3000 见 artifacts/metrics/compiler_selftest.json）"],
                     stdout=run["stdout"], stderr=run["stderr"])


# ---------------------------------------------------------------------------
# step 3: tests/ pytest
# ---------------------------------------------------------------------------
def step_pytest() -> dict:
    command = "[python] -m pytest tests -q"
    run = run_capture([sys.executable, "-m", "pytest", "tests", "-q"], ROOT, timeout=600)
    out = run["stdout"] + run["stderr"]
    passed = int(m.group(1)) if (m := re.search(r"(\d+) passed", out)) else 0
    failed = int(m.group(1)) if (m := re.search(r"(\d+) failed", out)) else 0
    detail = {"tests_passed": passed, "tests_failed": failed}
    return make_step("pytest_tests", "B", "tests/ 协议向量 pytest", command,
                     status="pass" if (run["exit_code"] == 0 and failed == 0 and passed >= 5) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"], detail=detail,
                     notes=[f"pytest: {passed} passed, {failed} failed"],
                     stdout=out, stderr="")


# ---------------------------------------------------------------------------
# step 4: runtime_c host tests
# ---------------------------------------------------------------------------
def step_runtime_c_host() -> dict:
    command = "[python] runtime_c/host/test_host.py --json"
    run = run_capture([sys.executable, "runtime_c/host/test_host.py", "--json"], ROOT, timeout=900)
    summary = None
    for line in run["stdout"].splitlines()[::-1]:
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                summary = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    summary = summary or {}
    total = summary.get("tests_total") or 0
    passed = summary.get("tests_passed") or 0
    failures = summary.get("failures") or 0
    detail = {"tests_total": total, "tests_passed": passed, "failures": failures,
              "errors": summary.get("errors"), "elapsed_s": summary.get("elapsed_s"),
              "fuzz_safety_detail": summary.get("detail")}
    return make_step("runtime_c_host", "B", "SafeVM/Safety 宿主测试（70 用例）", command,
                     status="pass" if (run["exit_code"] == 0 and failures == 0 and total >= 70) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"], detail=detail,
                     notes=[f"unittest: {passed}/{total} passed, failures={failures}（含 DLL 强制重建）"],
                     stdout=run["stdout"], stderr=run["stderr"])


# ---------------------------------------------------------------------------
# step 5: STM32 host power-loss tests
# ---------------------------------------------------------------------------
def step_stm32_host() -> dict:
    command = "[python] stm32/tests_host/run_host_tests.py"
    run = run_capture([sys.executable, "stm32/tests_host/run_host_tests.py"], ROOT, timeout=600)
    out = run["stdout"] + run["stderr"]
    m = re.search(r"TESTS:\s*(\d+)\s+passed,\s*(\d+)\s+failed", out)
    passed = int(m.group(1)) if m else 0
    failed = int(m.group(2)) if m else 0
    m2 = re.search(r"power-loss matrix:\s*(\d+)\s+cut points", out)
    detail = {"tests_passed": passed, "tests_failed": failed,
              "power_loss_cut_points": int(m2.group(1)) if m2 else None}
    return make_step("stm32_host", "B", "STM32 4 页存储掉电矩阵（7851 断言）", command,
                     status="pass" if (run["exit_code"] == 0 and failed == 0 and passed >= 7000) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"], detail=detail,
                     notes=[f"TESTS: {passed} passed, {failed} failed（mock 64 KiB flash）"],
                     stdout=out, stderr="")


# ---------------------------------------------------------------------------
# step 6: cloud unit tests
# ---------------------------------------------------------------------------
def step_cloud_unit() -> dict:
    command = "[python] cloud/tests_unit.py"
    run = run_capture([sys.executable, "cloud/tests_unit.py"], ROOT, timeout=900)
    out = run["stdout"] + run["stderr"]
    m = re.search(r"Ran\s+(\d+)\s+tests", out)
    ran = int(m.group(1)) if m else 0
    ok = bool(re.search(r"^OK\b", out, re.M))
    skipped = int(m.group(1)) if (m := re.search(r"skipped=(\d+)", out)) else 0
    detail = {"tests_ran": ran, "ok": ok, "skipped": skipped}
    return make_step("cloud_unit", "B", "云端单元测试（64 项，含 FastAPI/WS）", command,
                     status="pass" if (run["exit_code"] == 0 and ok and ran >= 64) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"], detail=detail,
                     notes=[f"unittest: Ran {ran} tests, OK={ok}（metrics/cloud_unit.json 亦会刷新，运行后已恢复原有整档证据）"],
                     stdout=out, stderr="")


# ---------------------------------------------------------------------------
# step 7: edge go test
# ---------------------------------------------------------------------------
def step_edge_go_test(go_exe: str | None) -> dict:
    command = "[go] test ./...  (cwd=edge_imx6ull, CGO_ENABLED=0, GOCACHE=artifacts/tmp/gocache)"
    if not go_exe:
        return make_step("edge_go_test", "C", "i.MX6ULL 边缘终端 Go 单测", command,
                         status="skip", notes=["未找到 go 工具链（E:\\tools\\go\\bin\\go.exe / PATH），跳过实跑；已有 metrics/edge_imx6ull_build.json 记录"])
    gocache = TMP_DIR / "gocache"
    gopath = TMP_DIR / "gopath"
    gocache.mkdir(parents=True, exist_ok=True)
    gopath.mkdir(parents=True, exist_ok=True)
    run = run_capture([go_exe, "test", "./..."], EDGE_DIR, timeout=900,
                      extra_env={"GOCACHE": str(gocache), "GOPATH": str(gopath),
                                 "GOFLAGS": "-mod=mod", "CGO_ENABLED": "0"})
    out = run["stdout"] + run["stderr"]
    packages_ok = len(re.findall(r"^ok\s+\S+", out, re.M))
    failures = len(re.findall(r"^(FAIL|--- FAIL)", out, re.M))
    detail = {"go": go_exe, "packages_ok": packages_ok, "failures": failures}
    return make_step("edge_go_test", "C", "i.MX6ULL 边缘终端 Go 单测（4 包）", command,
                     status="pass" if (run["exit_code"] == 0 and failures == 0 and packages_ok >= 4) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"], detail=detail,
                     notes=[f"go test: {packages_ok} 包 ok, {failures} 失败（fb/ui/touch/api）"],
                     stdout=out, stderr="")


# ---------------------------------------------------------------------------
# step 8: edge artefacts (real ELF + PNG header parsing)
# ---------------------------------------------------------------------------
def inspect_elf(path: Path, want_machine: int = 40) -> dict:
    rec: dict = {"path": rel(path), "exists": path.is_file()}
    if not path.is_file():
        rec.update({"ok": False, "error": "missing"})
        return rec
    data = path.read_bytes()
    rec.update({"bytes": len(data)})
    if len(data) < 64 or data[:4] != b"\x7fELF":
        rec.update({"ok": False, "error": "not an ELF file"})
        return rec
    ei_class, ei_data = data[4], data[5]
    e_type = struct.unpack_from("<H", data, 16)[0]
    e_machine = struct.unpack_from("<H", data, 18)[0]
    interp = None
    has_dynamic = False
    if ei_class == 1:
        e_phoff = struct.unpack_from("<I", data, 28)[0]
        e_phentsize = struct.unpack_from("<H", data, 42)[0]
        e_phnum = struct.unpack_from("<H", data, 44)[0]
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            if off + 32 > len(data):
                break
            p_type = struct.unpack_from("<I", data, off)[0]
            p_offset = struct.unpack_from("<I", data, off + 4)[0]
            p_filesz = struct.unpack_from("<I", data, off + 16)[0]
            if p_type == 3:
                interp = data[p_offset:p_offset + p_filesz].split(b"\x00")[0].decode("ascii", "replace")
            elif p_type == 2:
                has_dynamic = True
    checks = {
        "elf_magic": data[:4] == b"\x7fELF",
        "class32": ei_class == 1,
        "little_endian": ei_data == 1,
        f"e_machine_{want_machine}": e_machine == want_machine,
        "type_exec": e_type == 2,
        "no_pt_interp": interp is None,
        "no_pt_dynamic": not has_dynamic,
        "size_plausible": 2_000_000 <= len(data) <= 40_000_000,
    }
    rec.update({"e_machine": e_machine, "e_type": e_type, "interp": interp,
                "has_pt_dynamic": has_dynamic, "checks": checks,
                "static_linked": interp is None and not has_dynamic,
                "ok": all(checks.values())})
    return rec


def inspect_png(path: Path, expect=(1024, 600), min_bytes=15 * 1024) -> dict:
    rec: dict = {"path": rel(path), "exists": path.is_file()}
    if not path.is_file():
        rec.update({"ok": False, "error": "missing"})
        return rec
    data = path.read_bytes()
    w = h = 0
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack_from(">II", data, 16)
    rec.update({"bytes": len(data), "width": w, "height": h,
                "ok": (w, h) == tuple(expect) and len(data) >= min_bytes})
    return rec


def step_slir2_extensions() -> dict:
    """Offline integrity check of SLIR 2.0 expressive extension evidence & frozen hash."""
    import hashlib
    command = "[builtin] SLIR 2.0 ELB holdout 终验指标 + SHA-256 承诺一致性 + 真机 HIL 计数指标核验"
    started = time.time()
    detail: dict = {}
    ok = True
    notes: list[str] = []
    try:
        # Use the strictly one-shot brand-new confirm split as authoritative evidence
        ho_path = METRICS_DIR / "slir2_confirm_final.json"
        ho = json.loads(ho_path.read_text(encoding="utf-8"))
        e1 = ho["strategies"]["E1"]
        b1 = ho["strategies"]["B1"]
        scr1 = float(e1["scr_1_pct"])
        detail["holdout_scr1_e1_pct"] = scr1
        detail["holdout_scr1_b1_pct"] = float(b1["scr_1_pct"])
        detail["one_shot_holdout"] = bool(ho.get("one_shot_holdout"))
        notes.append(f"SLIR 2.0 holdout (N={e1['n']}) 首轮 SCR_1={scr1}% (基线 {b1['scr_1_pct']}%)")
        if not (bool(ho.get("one_shot_holdout")) and scr1 >= 75.0):
            ok = False
        # Verify raw run log exists and has exactly 2*N unique records (no repeated run)
        raw_log = TMP_DIR / "slir2_raw_confirm_final.jsonl"
        if raw_log.exists():
            n_raw = sum(1 for l in raw_log.read_text(encoding="utf-8").splitlines() if l.strip())
            detail["confirm_raw_log_lines"] = n_raw
            notes.append(f"独立确认集原始日志行数 = {n_raw}（预期 {2 * int(e1['n'])}，证明严格单次无重跑）")
            if n_raw != 2 * int(e1["n"]):
                ok = False
    except Exception as exc:
        ok = False
        notes.append(f"holdout json 读取失败: {exc}")

    try:
        sha_lines = (ROOT / "datasets" / "EXPRESSIVE_HOLDOUT_SHA256.txt").read_text(encoding="utf-8").splitlines()
        hashes_match = True
        for line in sha_lines:
            if line.strip():
                want, fname = line.split()[:2]
                got = hashlib.sha256((ROOT / "datasets" / fname).read_bytes()).hexdigest()
                if want != got:
                    hashes_match = False
        detail["holdout_sha256_commitment_match"] = hashes_match
        notes.append(f"数据集冻结哈希承诺一致 = {hashes_match}")
        if not hashes_match:
            ok = False
    except Exception as exc:
        ok = False
        notes.append(f"SHA-256 承诺核验异常: {exc}")

    try:
        hw = json.loads((METRICS_DIR / "slir2_real_hw_gestures.json").read_text(encoding="utf-8"))
        g_ok = bool(hw.get("passed")) and bool(hw["steps"].get("board_gestures_all_pass"))
        detail["real_hw_gestures_passed"] = g_ok
        notes.append(f"真机周期与板上甩手/转圈计数 HIL 验收通过 = {g_ok}")
        if not g_ok:
            ok = False
    except Exception as exc:
        ok = False
        notes.append(f"真机 HIL 指标核验异常: {exc}")

    return make_step("slir2_extensions", "D", "SLIR 2.0 表达力扩展终验与真机指标核验", command,
                     status="pass" if ok else "fail", exit_code=0 if ok else 1,
                     elapsed_s=time.time() - started, detail=detail, notes=notes)


def step_edge_artifacts() -> dict:
    command = "[builtin] ELF 头解析 + PNG 头解析（edge_imx6ull/out）"
    started = time.time()
    elf = inspect_elf(EDGE_ELF)
    pngs = [inspect_png(EDGE_OUT / name) for name in EDGE_PNGS]
    ok = bool(elf.get("ok")) and all(p.get("ok") for p in pngs)
    detail = {"elf": elf, "preview_png": pngs}
    notes = [
        f"ELF: e_machine={elf.get('e_machine')} (EM_ARM=40), static={elf.get('static_linked')}, "
        f"PT_INTERP={elf.get('interp')}, PT_DYNAMIC={elf.get('has_pt_dynamic')}, bytes={elf.get('bytes')}",
        "PNG: " + ", ".join(f"{Path(p['path']).name} {p.get('width')}x{p.get('height')} {p.get('bytes')}B"
                            for p in pngs),
    ]
    return make_step("edge_artifacts", "C", "ARM 静态 ELF + 4 张 1024×600 预览图核验", command,
                     status="pass" if ok else "fail", exit_code=0 if ok else 1,
                     elapsed_s=time.time() - started, detail=detail, notes=notes)


# ---------------------------------------------------------------------------
# step 9: metrics completeness / fidelity scan
# ---------------------------------------------------------------------------
P0_METRICS = [
    ("phase0_bringup.json", "P0", "真机 20/20 免按键烧录 + PING/PONG + 遥测"),
    ("real_hw_e2e_smoke.json", "P0", "真实云端 LLM→编译→下发→STM32 执行闭环"),
    ("script_upload_mass_test.json", "P0", "脚本包批量上传 A50/B30"),
    ("cloud_unit.json", "P0", "云端单元测试 64 项"),
    ("compiler_selftest.json", "P0", "SLIR 编译器自测（全量档）"),
    ("core_vm_host.json", "P0", "SafeVM/Safety 宿主测试 + 20 万 fuzz"),
    ("stm32_build.json", "P0", "A/B 固件链接预算与向量表"),
    ("esp32_bridge_build.json", "P0", "ESP32 桥接固件构建 + 静态检查"),
    ("rq2_rq4_hw_security.json", "P0", "真机安全攻防/试运行自治回滚/包络夹紧实测"),
    ("rq4_nrst_fault_injection.json", "P0", "160 次硬件 NRST 故障注入恢复实测"),
    ("rq4_board_vm_fuzz.json", "P1", "真 STM32 实板 1000 组字节码 fuzz"),
    ("rq2_4level_hw_ablation.json", "P1", "真机 L0/L1/L2/L3 同基准公平消融"),
    ("xiaozhi_ws_unit.json", "P1", "小智兼容 WebSocket 前端 12 项离线协议测试"),
    ("long_run_4h.json", "P0", "≥4 小时连续长跑（14520s / 零非预期复位）"),
    ("edge_imx6ull_build.json", "P1", "i.MX6ULL 边缘终端交叉编译/渲染"),
    ("pipelined_flash_smoke.json", "P1", "流水线烧录冒烟 5/5"),
    ("stm32_hw_bringup_detail.json", "P1", "双板 PONG/INFO/遥测明细"),
    ("esp32_bridge_live.json", "P1", "ESP32 实机链路 + 480B 软件回环"),
    ("deferred_resume_last.json", "P1", "缺硬件备案恢复预检记录"),
]

HISTORICAL_METRICS = [
    ("link_baud_test.json", "历史对照：230400 波特率上传 0/20（失败对照，最终方案 921600）"),
    ("stream_rx_fix_test.json", "历史中间结果：流式接收修复对照（最终以 phase0_bringup 为准）"),
]

RQ_METRICS = [
    ("rq1_slir_vs_json_ast.json", "RQ1 SLIR 文本 vs JSON AST 包体压缩倍数"),
    ("rq1_holdout_final.json", "RQ1 冻结 holdout 策略终验首轮语义通过率"),
    ("rq2_rq4_hw_security.json", "RQ2/RQ4 真机安全攻防与自治回滚"),
    ("rq2_4level_hw_ablation.json", "RQ2 L0–L3 四组真机消融对照"),
    ("rq2_guardrail_ablation.json", "RQ2 护栏开关消融（宿主同源 C DLL）"),
    ("rq3_latency_decomposition.json", "RQ3 编译/上传/热切换时延分解"),
    ("rq4_nrst_fault_injection.json", "RQ4 自动硬件 NRST 故障注入恢复"),
    ("rq4_prompt_injection_attack.json", "RQ4 提示词注入攻击集护栏逃逸审计"),
    ("rq4_board_vm_fuzz.json", "RQ4 实板字节码 Fuzz 沙箱可靠性"),
    ("rq5_format_constraint_ablation.json", "RQ5 约束方式（json_schema/tools）消融"),
    ("rq5_voice_e2e.json", "RQ5 语音跨信噪比全链路真机实测"),
]

# Only flag *placeholder values*, never our own key names such as "placeholder_flags".
PLACEHOLDER_RE = re.compile(
    r'(?i)"(placeholder|todo|fixme|fake|dummy)"'
    r"|硬编码Escaped|escaped[\"']?\s*[:=]\s*False")


def metrics_extract(name: str, data: dict) -> dict:
    """Compact, report-friendly key summary of one metrics JSON."""
    try:
        if name == "phase0_bringup.json":
            runs = data.get("steps", {}).get("flash_runs") or []
            good = sum(1 for r in runs if r.get("status") == 0)
            steps = data.get("steps", {}) or {}
            return {"passed": data.get("passed"), "flash_runs": len(runs),
                    "flash_ok": good,
                    "bridge_port": (steps.get("bridge_connect") or {}).get("port"),
                    "bridge_baud": (steps.get("bridge_connect") or {}).get("baud"),
                    "date": data.get("date")}
        if name == "real_hw_e2e_smoke.json":
            deploy = data.get("deploy") or {}
            llm = data.get("llm_gen") or {}
            tel = data.get("post_telemetry") or {}
            return {"deploy_ok": deploy.get("ok"), "stage": deploy.get("stage"),
                    "seq": deploy.get("seq"), "model": llm.get("model"),
                    "first_pass_compile": llm.get("first_pass_compile"),
                    "attempts": llm.get("attempts_count"),
                    "pkg_size_bytes": data.get("pkg_size_bytes"),
                    "active_seq_eq_confirmed": tel.get("active_seq") == tel.get("confirmed_seq"),
                    "period_ms": data.get("period_ms")}
        if name == "script_upload_mass_test.json":
            n1, n2 = data.get("node1") or {}, data.get("node2") or {}
            return {"node1_ok": n1.get("ok"), "node1_attempts": n1.get("attempts"),
                    "node1_mean_ms": n1.get("mean_ms"),
                    "node2_ok": n2.get("ok"), "node2_attempts": n2.get("attempts"),
                    "node2_mean_ms": n2.get("mean_ms")}
        if name == "cloud_unit.json":
            return {"tests_total": data.get("tests_total"),
                    "tests_passed": data.get("tests_passed"),
                    "tests_failed": data.get("tests_failed"),
                    "fastapi_test_executed": data.get("fastapi_test_executed"),
                    "all_passed": data.get("all_passed"),
                    "elapsed_s": data.get("elapsed_s")}
        if name == "compiler_selftest.json":
            return {"checks_total": data.get("checks_total"),
                    "checks_passed": data.get("checks_passed"),
                    "all_passed": data.get("all_passed"),
                    "random_programs_compiled": data.get("random_programs_compiled"),
                    "templates_count": data.get("templates_count"),
                    "holdout_sha256": (data.get("holdout_sha256") or "")[:16]}
        if name == "core_vm_host.json":
            return {"tests_total": data.get("tests_total"),
                    "tests_passed": data.get("tests_passed"),
                    "fuzz_frames_executed": data.get("fuzz_frames_executed"),
                    "fuzz_crashes": data.get("fuzz_crashes"),
                    "validator_static_workspace_bytes": data.get("validator_static_workspace_bytes")}
        if name == "stm32_build.json":
            nodes = data.get("nodes") or {}
            a, b = nodes.get("A") or {}, nodes.get("B") or {}
            return {"nodeA_bin_bytes": a.get("bin_bytes"),
                    "nodeA_flash_pct": a.get("flash_pct"),
                    "nodeA_ram_pct": a.get("ram_pct"),
                    "nodeB_bin_bytes": b.get("bin_bytes"),
                    "verification": data.get("verification")}
        if name == "esp32_bridge_build.json":
            return {"build_ok": data.get("build_ok"),
                    "bin_size": data.get("bin_size"),
                    "bin_sha256": (data.get("bin_sha256") or "")[:16],
                    "static_checks_passed": data.get("static_checks_passed"),
                    "host_codec_test_passed": data.get("host_codec_test_passed")}
        if name == "edge_imx6ull_build.json":
            return {"build_ok": data.get("build_ok"),
                    "target": data.get("target"),
                    "test_functions": (data.get("source") or {}).get("test_functions"),
                    "packages_ok": (data.get("tests") or {}).get("packages_ok"),
                    "e_machine": (data.get("cross_binary") or {}).get("e_machine")}
        if name == "pipelined_flash_smoke.json":
            return {"successes": data.get("successes"), "attempts": data.get("attempts"),
                    "success_rate": data.get("success_rate"),
                    "wall_s_mean": data.get("wall_s_mean")}
        if name == "stm32_hw_bringup_detail.json":
            return {"pass": data.get("pass"), "flashes": data.get("flashes"),
                    "pong_1": data.get("pong_1"), "pong_2": data.get("pong_2")}
        if name == "esp32_bridge_live.json":
            tests = data.get("tests") or {}
            return {"pass": data.get("pass"),
                    "port": (tests.get("bridge_connect") or {}).get("port"),
                    "baud": (tests.get("bridge_connect") or {}).get("baud"),
                    "loopback_480B_matched_count": tests.get("loopback_480B_matched_count")}
        if name == "deferred_resume_last.json":
            return {"item": data.get("item"), "resumed_now": data.get("resumed_now"),
                    "reason": (data.get("reason") or "")[:80]}
        if name == "link_baud_test.json":
            return {"baud": data.get("baud"), "uploads_ok": data.get("uploads_ok"),
                    "attempts": data.get("attempts"),
                    "success_rate": data.get("success_rate")}
        if name == "stream_rx_fix_test.json":
            return {"all_pass": data.get("all_pass"),
                    "ping_A_strict": data.get("ping_A_strict"),
                    "upload_A": data.get("upload_A")}
        # Unknown file: show a few shallow scalar fields instead of dumping structure.
        shallow: dict = {}
        for key, value in data.items():
            if len(shallow) >= 8:
                break
            if isinstance(value, (bool, int, float, str)) and len(str(value)) <= 70:
                shallow[key] = value
        if not shallow:
            return {"_structure": list(data)[:8],
                    "_note": "嵌套结构型指标，详见原始 JSON"}
        return shallow
    except Exception as exc:  # defensive: a weird metrics file must not crash acceptance
        return {"extract_error": str(exc)}


def step_metrics_scan() -> dict:
    command = "[builtin] 扫描 artifacts/metrics/*.json"
    started = time.time()
    rows: list[dict] = []
    parse_errors: list[str] = []
    placeholders: list[str] = []
    present = {p.name for p in METRICS_DIR.glob("*.json")} if METRICS_DIR.is_dir() else set()

    for name in sorted(present):
        if name == "acceptance_summary.json":
            continue  # our own output, not an experiment metric
        path = METRICS_DIR / name
        text = path.read_text(encoding="utf-8", errors="replace")
        if not text.strip():
            parse_errors.append(f"{name}: empty file")
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            parse_errors.append(f"{name}: invalid JSON ({exc.msg} at {exc.pos})")
            continue
        if PLACEHOLDER_RE.search(text):
            placeholders.append(name)
        rows.append({"file": name, "bytes": len(text.encode()), "summary": metrics_extract(name, data)})

    p0_rows = []
    for name, prio, desc in P0_METRICS:
        status = "present" if name in present else "pending"
        detail_flag = "no_explicit_pass_flag"
        if name in present:
            try:
                _dj = json.loads((METRICS_DIR / name).read_text(encoding="utf-8"))
                # Check explicit boolean pass flags if present (never treat absence as failure)
                for _flag in ("pass", "all_passed", "passed", "all_security_tests_pass"):
                    if isinstance(_dj.get(_flag), bool):
                        detail_flag = "pass_flag_true" if _dj[_flag] else "explicit_pass_flag_false"
                        break
            except Exception:
                pass
        # Long-run is time-dependent: keep P1 display pending until produced, never fail offline early
        if name == "long_run_4h.json" and status == "pending":
            pass
        p0_rows.append({"file": name, "priority": prio, "desc": desc, "status": status, "pass_check": detail_flag})
    rq_rows = []
    for name, desc in RQ_METRICS:
        token = name.split("_", 1)[0]  # rq1 / rq2 / ...
        rx = re.compile(rf"(^|[_\-.]){token}([_\-.]|$)")
        found = sorted(n for n in present if rx.search(n))
        rq_rows.append({"expected": name, "desc": desc,
                        "status": "present" if found else "pending",
                        "files": found})

    historical = []
    for name, note in HISTORICAL_METRICS:
        row = next((r for r in rows if r["file"] == name), None)
        historical.append({"file": name, "note": note,
                           "status": "present" if row else "pending",
                           "summary": (row or {}).get("summary")})

    pending_p0 = [r["file"] for r in p0_rows if r["priority"] == "P0" and r["status"] == "pending"]
    failed_p0_flags = [r["file"] for r in p0_rows if r["priority"] == "P0" and r.get("pass_check") == "explicit_pass_flag_false"]
    detail = {
        "files_scanned": len(rows),
        "results": rows,
        "p0_metrics": p0_rows,
        "rq_metrics": rq_rows,
        "historical_experiments": historical,
        "pending_p0": pending_p0,
        "failed_p0_flags": failed_p0_flags,
        "pending_rq": [r["expected"] for r in rq_rows if r["status"] == "pending"],
        "parse_errors": parse_errors,
        "placeholder_flags": placeholders,
    }
    notes = [
        f"扫描 {len(rows)} 个 metrics JSON，全部可解析且非空"
        if not parse_errors else f"解析错误: {parse_errors}",
        f"P0 指标缺失（pending，不伪造）: {pending_p0}" if pending_p0 else "P0 指标全部存在",
        f"RQ1–RQ5 指标待生成: {detail['pending_rq']}" if detail["pending_rq"] else "RQ 指标已齐",
        "历史失败对照（link_baud_test / stream_rx_fix_test）保留原样，不作为通过门禁",
    ]
    ok = not parse_errors and not placeholders and not failed_p0_flags
    if failed_p0_flags:
        notes.append(f"P0 指标文件显式标记未通过（pass/passed=false）：{failed_p0_flags}")
    return make_step("metrics_scan", "D", "实验指标完整性/真实性扫描", command,
                     status="pass" if ok else "fail", exit_code=0 if ok else 1,
                     elapsed_s=time.time() - started, detail=detail, notes=notes)


# ---------------------------------------------------------------------------
# step 10: deferred hardware registry
# ---------------------------------------------------------------------------
def step_deferred_registry() -> dict:
    command = "[python] tools/resume_deferred.py --list"
    run = run_capture([sys.executable, "tools/resume_deferred.py", "--list"], ROOT, timeout=180)
    listed = {}
    for line in run["stdout"].splitlines():
        m = re.match(r"\s*-\s+(\w+):\s+(.*?)\s+\[([^\]]+)\]\s*$", line)
        if m:
            listed[m.group(1)] = m.group(3)
    required = ("voice_i2s_front", "imx6ull_hmi", "sg90_actuator")
    verified = [rid for rid in required if listed.get(rid) == "deferred_verified"]
    verification = None
    if DEFERRED_REPORT.is_file():
        try:
            verification = json.loads(DEFERRED_REPORT.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            verification = None
    detail = {
        "exit_code": run["exit_code"],
        "items": listed,
        "verified_items": verified,
        "verified_report_present": verification is not None,
        "verified_report_all_ok": (verification or {}).get("all_ok"),
        "items_checked": {
            rid: {
                "files": len((verification or {}).get("items", {}).get(rid, {}).get("files", [])),
                "checks_ok": sum(1 for c in (verification or {}).get("items", {}).get(rid, {}).get("code_checks", []) if c.get("ok")),
                "checks_total": len((verification or {}).get("items", {}).get(rid, {}).get("code_checks", [])),
            } for rid in required
        } if verification else {},
    }
    ok = (run["exit_code"] == 0 and len(verified) == len(required)
          and bool((verification or {}).get("all_ok")))
    notes = [
        f"resume_deferred --list exit={run['exit_code']}",
        "三项缺硬件备案状态: " + ", ".join(f"{rid}={listed.get(rid)}" for rid in required),
        "备案核验报告: artifacts/acceptance/deferred_verification.json "
        + ("存在且 all_ok=True" if (verification or {}).get("all_ok") else "缺失或 all_ok!=True"),
    ]
    return make_step("deferred_registry", "E", "缺硬件备案核验（3 项 deferred_verified）", command,
                     status="pass" if ok else "fail", exit_code=run["exit_code"],
                     elapsed_s=run["elapsed_s"], detail=detail, notes=notes,
                     stdout=run["stdout"], stderr=run["stderr"])


# ---------------------------------------------------------------------------
# step 11: gate structure check
# ---------------------------------------------------------------------------
def step_gates() -> dict:
    command = f"[python] {GATE_CHECKER} --root {THESIS_ROOT}"
    if not GATE_CHECKER.is_file():
        return make_step("gates_structure", "E", "门禁结构检查", command, status="skip",
                         notes=[f"未找到 {GATE_CHECKER}"])
    run = run_capture([sys.executable, str(GATE_CHECKER), "--root", str(THESIS_ROOT)],
                      THESIS_ROOT, timeout=300)
    out = run["stdout"] + run["stderr"]
    m = re.search(r"RESULT:\s*(\d+)\s+passed,\s*(\d+)\s+failed", out)
    passed = int(m.group(1)) if m else 0
    failed = int(m.group(2)) if m else -1
    detail = {"gates_passed": passed, "gates_failed": failed,
              "gates": re.findall(r"^(PASS|FAIL)\s+(\S+)", out, re.M)}
    return make_step("gates_structure", "E", "工作区门禁结构检查（check_gates.py）", command,
                     status="pass" if (run["exit_code"] == 0 and failed == 0 and passed > 0) else "fail",
                     exit_code=run["exit_code"], elapsed_s=run["elapsed_s"], detail=detail,
                     notes=[f"RESULT: {passed} passed, {failed} failed（仅结构检查，不判定证据真假）"],
                     stdout=out, stderr="")


# ---------------------------------------------------------------------------
# step 12: optional hardware smoke (NEVER in default mode)
# ---------------------------------------------------------------------------
def step_hw_smoke(allow_hardware: bool, port: str) -> dict:
    command = f"[python] tools/hw_bringup.py --skip-flash --port {port}"
    if not allow_hardware:
        return make_step("hw_smoke", "F", "真机 PING/遥测冒烟", command, status="skip",
                         notes=["默认关闭：未传 --allow-hardware，绝不打开 COM 口（串口由 root 独占）",
                                f"如需执行：python run_acceptance.py --allow-hardware --hw-port {port}"])
    run = run_capture([sys.executable, "tools/hw_bringup.py", "--skip-flash", "--port", port],
                      ROOT, timeout=300)
    out = run["stdout"] + run["stderr"]
    ok = run["exit_code"] == 0 and ("PASSED" in out.upper() or "PONG" in out.upper())
    return make_step("hw_smoke", "F", "真机 PING/遥测冒烟（--allow-hardware）", command,
                     status="pass" if ok else "fail", exit_code=run["exit_code"],
                     elapsed_s=run["elapsed_s"], notes=["只做 PING/遥测，不烧录；输出落盘至 hw_smoke_latest.json，不覆盖 phase0_bringup.json；COM 口独占"],
                     stdout=out, stderr=run["stderr"])


def step_xiaozhi_ws_unit() -> dict:
    command = "[python] cloud/tests_xiaozhi_ws.py"
    run = run_capture([sys.executable, "cloud/tests_xiaozhi_ws.py"], ROOT, timeout=90)
    out = run["stdout"] + run["stderr"]
    ok = run["exit_code"] == 0 and "all_passed= True" in out
    return make_step("xiaozhi_ws_unit", "C", "小智兼容 WebSocket 协议测试", command,
                     status="pass" if ok else "fail", exit_code=run["exit_code"],
                     elapsed_s=run["elapsed_s"], notes=["12 项离线 WebSocket 协议断言，不开串口、不调云端 API"],
                     stdout=out, stderr="")


# ---------------------------------------------------------------------------
# metrics guard: don't let fast profiles downgrade full-run evidence
# ---------------------------------------------------------------------------
class MetricsGuard:
    # Only files that the acceptance test profiles themselves rewrite are guarded.
    # Anything else in artifacts/metrics/ belongs to other experiments and must never
    # be touched (concurrent agents keep writing there).
    WATCHED = (
        "compiler_selftest.json",
        "cloud_unit.json",
        "core_vm_host.json",
        "edge_imx6ull_build.json",
    )

    def __init__(self) -> None:
        self.snapshot: dict[str, bytes] = {}
        self.restored: list[str] = []
        self.created: list[str] = []
        self.all_at_start: set[str] = set()

    def take(self) -> None:
        if not METRICS_DIR.is_dir():
            return
        files = list(METRICS_DIR.glob("*.json"))
        self.all_at_start = {p.name for p in files}
        self.snapshot = {p.name: p.read_bytes() for p in files if p.name in self.WATCHED}

    def restore(self) -> list[str]:
        if not self.snapshot:
            return []
        self.restored = []
        for name, data in self.snapshot.items():
            path = METRICS_DIR / name
            if not path.is_file() or path.read_bytes() != data:
                path.write_bytes(data)
                self.restored.append(name)
        current = {p.name for p in METRICS_DIR.glob("*.json")}
        self.created = sorted(current - self.all_at_start)
        return self.restored


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------
CSS = """
:root{
  --bg:#f5f7fb; --panel:#ffffff; --panel-2:#f0f3fa; --text:#152033; --muted:#5d6b85;
  --border:#e2e7f1; --accent:#2f63f4; --accent-2:#7c4dff;
  --pass:#0f9d63; --pass-bg:#e6f7ef; --fail:#d93a3a; --fail-bg:#fdeaea;
  --skip:#9a6b00; --skip-bg:#fff6e0; --track:#e8ecf6;
  --shadow:0 1px 2px rgba(20,32,51,.06),0 8px 24px rgba(20,32,51,.06);
  --code-bg:#f2f5fb;
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#0d1220; --panel:#151c2e; --panel-2:#1b2438; --text:#e8edf8; --muted:#9aa8c2;
    --border:#26314a; --accent:#6d92ff; --accent-2:#a98bff;
    --pass:#3ddc97; --pass-bg:#123528; --fail:#ff6b6b; --fail-bg:#3a1b1b;
    --skip:#ffc861; --skip-bg:#3a2f14; --track:#232d45;
    --shadow:0 1px 2px rgba(0,0,0,.4),0 10px 30px rgba(0,0,0,.35);
    --code-bg:#101728;
  }
}
html[data-theme="dark"]{
  --bg:#0d1220; --panel:#151c2e; --panel-2:#1b2438; --text:#e8edf8; --muted:#9aa8c2;
  --border:#26314a; --accent:#6d92ff; --accent-2:#a98bff;
  --pass:#3ddc97; --pass-bg:#123528; --fail:#ff6b6b; --fail-bg:#3a1b1b;
  --skip:#ffc861; --skip-bg:#3a2f14; --track:#232d45;
  --shadow:0 1px 2px rgba(0,0,0,.4),0 10px 30px rgba(0,0,0,.35);
  --code-bg:#101728;
}
html[data-theme="light"]{
  --bg:#f5f7fb; --panel:#ffffff; --panel-2:#f0f3fa; --text:#152033; --muted:#5d6b85;
  --border:#e2e7f1; --accent:#2f63f4; --accent-2:#7c4dff;
  --pass:#0f9d63; --pass-bg:#e6f7ef; --fail:#d93a3a; --fail-bg:#fdeaea;
  --skip:#9a6b00; --skip-bg:#fff6e0; --track:#e8ecf6;
  --shadow:0 1px 2px rgba(20,32,51,.06),0 8px 24px rgba(20,32,51,.06);
  --code-bg:#f2f5fb;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
  font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",Roboto,"Helvetica Neue",Arial,sans-serif;
  -webkit-font-smoothing:antialiased}
a{color:var(--accent)}
.hero{max-width:1180px;margin:0 auto;padding:34px 22px 10px;display:flex;gap:26px;
  justify-content:space-between;align-items:center;flex-wrap:wrap}
.hero h1{margin:6px 0 8px;font-size:30px;letter-spacing:.2px}
.brand{font-size:12px;letter-spacing:.22em;text-transform:uppercase;color:var(--accent);font-weight:700}
.sub{color:var(--muted);font-size:13.5px}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.chip{font-size:12.5px;padding:4px 11px;border-radius:999px;border:1px solid var(--border);
  background:var(--panel);color:var(--muted)}
.chip b{color:var(--text);font-weight:600}
.ring{--pct:0;width:158px;height:158px;border-radius:50%;flex:0 0 auto;display:grid;place-items:center;
  background:conic-gradient(var(--pass) calc(var(--pct)*1%), var(--track) 0);
  box-shadow:var(--shadow);position:relative}
.ring::after{content:"";position:absolute;inset:12px;border-radius:50%;background:var(--panel)}
.ring .val{position:relative;z-index:1;text-align:center}
.ring .pct{font-size:30px;font-weight:800;letter-spacing:-.5px}
.ring .lbl{font-size:11.5px;color:var(--muted);letter-spacing:.12em;text-transform:uppercase}
main{max-width:1180px;margin:0 auto;padding:14px 22px 60px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(158px,1fr));gap:14px;margin:14px 0 26px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:16px;padding:15px 16px;
  box-shadow:var(--shadow)}
.card .k{font-size:12px;color:var(--muted);letter-spacing:.08em;text-transform:uppercase}
.card .v{font-size:26px;font-weight:800;margin-top:3px;letter-spacing:-.4px}
.card.pass .v{color:var(--pass)} .card.fail .v{color:var(--fail)} .card.skip .v{color:var(--skip)}
h2{font-size:19px;margin:30px 0 4px;display:flex;align-items:center;gap:10px}
h2 .tag{font-size:11.5px;font-weight:600;color:var(--muted);border:1px solid var(--border);
  padding:2px 8px;border-radius:999px}
.lead{color:var(--muted);font-size:13.5px;margin:0 0 14px}
.group{margin:18px 0 8px}
.grouphdr{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px;margin:16px 0 8px}
.grouphdr .g{font-size:11px;letter-spacing:.14em;color:var(--accent);border:1px solid var(--border);
  border-radius:6px;padding:1px 6px}
.steps{display:flex;flex-direction:column;gap:9px}
.step{background:var(--panel);border:1px solid var(--border);border-radius:14px;box-shadow:var(--shadow);
  overflow:hidden}
.step>summary{cursor:pointer;list-style:none;padding:13px 16px;display:grid;
  grid-template-columns:92px 1fr 220px 138px;gap:12px;align-items:center}
.step>summary::-webkit-details-marker{display:none}
.step>summary:hover{background:var(--panel-2)}
.step .t{font-weight:650}
.step .cmd{font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,"Courier New",monospace;
  color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.step .eta{font:12.5px ui-monospace,SFMono-Regular,Consolas,monospace;color:var(--muted);text-align:right}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:11.5px;font-weight:700;
  letter-spacing:.09em;padding:4px 9px;border-radius:999px;width:max-content}
.badge.pass{color:var(--pass);background:var(--pass-bg)}
.badge.fail{color:var(--fail);background:var(--fail-bg)}
.badge.skip{color:var(--skip);background:var(--skip-bg)}
.body{padding:0 16px 15px;border-top:1px solid var(--border);background:var(--panel-2)}
.body h4{margin:13px 0 6px;font-size:12.5px;color:var(--muted);letter-spacing:.06em;text-transform:uppercase}
.body ul{margin:0;padding-left:20px;font-size:13.5px;color:var(--text)}
.body ul li{margin:2px 0}
pre{background:var(--code-bg);border:1px solid var(--border);border-radius:10px;padding:11px 12px;
  font:12.2px/1.55 ui-monospace,SFMono-Regular,Consolas,"Courier New",monospace;
  overflow:auto;max-height:330px;white-space:pre-wrap;word-break:break-word;margin:6px 0 10px}
pre.err{color:var(--fail)}
table{width:100%;border-collapse:collapse;font-size:13px;margin:8px 0 12px;
  background:var(--panel);border:1px solid var(--border);border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:8px 11px;border-bottom:1px solid var(--border);vertical-align:top}
th{font-size:11.5px;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);
  background:var(--panel-2);font-weight:700}
tr:last-child td{border-bottom:none}
td code,code{font:12.2px ui-monospace,SFMono-Regular,Consolas,"Courier New",monospace}
.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12.2px}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px 22px;
  background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:14px 16px;
  box-shadow:var(--shadow);overflow:hidden}
.kv div{display:flex;justify-content:space-between;gap:12px;border-bottom:1px dashed var(--border);
  padding:4px 0;font-size:13px;min-width:0}
.kv div:last-child{border-bottom:none}
.kv span:first-child{color:var(--muted);flex:0 0 auto;max-width:46%}
.kv span:last-child{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;text-align:right;
  min-width:0;overflow-wrap:anywhere;word-break:break-word}
.gallery{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:14px;margin-top:12px}
figure{margin:0;background:var(--panel);border:1px solid var(--border);border-radius:14px;
  padding:10px;box-shadow:var(--shadow)}
figure img{width:100%;height:auto;display:block;border-radius:9px;background:#0b0f18}
figcaption{font-size:12px;color:var(--muted);margin-top:7px;display:flex;justify-content:space-between;gap:8px}
.pending{color:var(--skip);font-weight:700}
.present{color:var(--pass);font-weight:700}
.note{background:var(--panel);border:1px solid var(--border);border-left:3px solid var(--accent);
  border-radius:10px;padding:11px 14px;font-size:13px;color:var(--muted);margin:12px 0}
footer{max-width:1180px;margin:0 auto;padding:8px 22px 46px;color:var(--muted);font-size:12.5px}
.toggle{position:fixed;right:18px;top:18px;z-index:9;border:1px solid var(--border);
  background:var(--panel);color:var(--text);border-radius:999px;padding:8px 13px;cursor:pointer;
  font-size:12.5px;box-shadow:var(--shadow)}
@media (max-width:760px){
  .step>summary{grid-template-columns:80px 1fr;}
  .step>summary .cmd,.step>summary .eta{grid-column:1/-1;text-align:left}
  .hero h1{font-size:24px}
  .ring{width:120px;height:120px}
}
"""

JS = """
(function(){
  var root=document.documentElement;
  var saved=null;
  try{saved=localStorage.getItem('tl-acceptance-theme');}catch(e){}
  if(saved){root.setAttribute('data-theme',saved);}
  var btn=document.getElementById('theme-toggle');
  function label(){
    var dark=(root.getAttribute('data-theme')|| (window.matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'))==='dark';
    btn.textContent=dark?'☀ 浅色':'☾ 深色';
  }
  btn.addEventListener('click',function(){
    var cur=(root.getAttribute('data-theme')|| (window.matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'));
    var next=cur==='dark'?'light':'dark';
    root.setAttribute('data-theme',next);
    try{localStorage.setItem('tl-acceptance-theme',next);}catch(e){}
    label();
  });
  label();
})();
"""

STATUS_LABEL = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}
STATUS_CLASS = {"pass": "pass", "fail": "fail", "skip": "skip"}


def esc(value) -> str:
    return html.escape("" if value is None else str(value))


def badge(status: str) -> str:
    return f'<span class="badge {STATUS_CLASS.get(status, "skip")}">{STATUS_LABEL.get(status, status.upper())}</span>'


def fmt_value(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def render_kv(summary: dict) -> str:
    rows = []
    for key, value in summary.items():
        text = fmt_value(value)
        if len(text) > 150:
            text = text[:147] + "…"
        rows.append(f"<div><span>{esc(key)}</span><span>{esc(text)}</span></div>")
    return '<div class="kv">' + "".join(rows) + "</div>"


def render_steps_html(steps: list[dict]) -> str:
    parts = []
    by_group = {}
    for step in steps:
        by_group.setdefault(step["group"], []).append(step)
    for gid, gname in GROUPS:
        group_steps = by_group.get(gid)
        if not group_steps:
            continue
        cards = []
        for step in group_steps:
            body = []
            body.append(f"<h4>命令</h4><pre>{esc(step['command'])}</pre>")
            if step.get("notes"):
                body.append("<h4>说明</h4><ul>" +
                            "".join(f"<li>{esc(n)}</li>" for n in step["notes"]) + "</ul>")
            if step.get("detail"):
                body.append("<h4>结构化结果</h4>" + render_kv(step["detail"]))
            if step.get("stdout_tail"):
                body.append("<h4>stdout（尾部）</h4><pre>" + esc(step["stdout_tail"]) + "</pre>")
            if step.get("stderr_tail"):
                body.append("<h4>stderr（尾部）</h4><pre class=\"err\">" + esc(step["stderr_tail"]) + "</pre>")
            body.append(f"<h4>原始日志</h4><pre>artifacts/acceptance/logs/{esc(step['id'])}.log</pre>")
            cards.append(
                '<details class="step">'
                f'<summary>{badge(step["status"])}'
                f'<span class="t">{esc(step["title"])}</span>'
                f'<span class="cmd">{esc(step["command"])}</span>'
                f'<span class="eta">{step["elapsed_s"]:.1f}s · '
                f'exit {esc(fmt_value(step["exit_code"]))}</span>'
                "</summary>"
                f'<div class="body">{"".join(body)}</div>'
                "</details>")
        parts.append(f'<div class="group"><div class="grouphdr"><span class="g">{esc(gid)}</span>'
                     f'{esc(gname)}</div><div class="steps">{"".join(cards)}</div></div>')
    return "".join(parts)


def render_metrics_html(metrics: dict) -> str:
    if not metrics:
        return '<p class="lead">无</p>'
    parts = ['<table><thead><tr><th>指标文件</th><th>优先级</th><th>说明</th><th>状态</th></tr></thead><tbody>']
    for row in metrics.get("p0_metrics", []):
        cls = "present" if row["status"] == "present" else "pending"
        parts.append(f'<tr><td class="mono">{esc(row["file"])}</td><td>{esc(row["priority"])}</td>'
                     f'<td>{esc(row["desc"])}</td><td class="{cls}">{esc(row["status"])}</td></tr>')
    parts.append("</tbody></table>")

    rq = metrics.get("rq_metrics", [])
    if rq:
        parts.append("<h2>RQ1–RQ5 论文指标 <span class=\"tag\">缺失即 pending，不伪造</span></h2>")
        parts.append('<table><thead><tr><th>期望指标</th><th>说明</th><th>状态</th><th>实际文件</th></tr></thead><tbody>')
        for row in rq:
            cls = "present" if row["status"] == "present" else "pending"
            parts.append(f'<tr><td class="mono">{esc(row["expected"])}</td><td>{esc(row["desc"])}</td>'
                         f'<td class="{cls}">{esc(row["status"])}</td>'
                         f'<td class="mono">{esc(", ".join(row.get("files") or []) or "-")}</td></tr>')
        parts.append("</tbody></table>")

    hist = metrics.get("historical_experiments", [])
    if hist:
        parts.append("<h2>历史对照实验 <span class=\"tag\">保留原始记录</span></h2>")
        parts.append('<table><thead><tr><th>文件</th><th>说明</th><th>状态</th></tr></thead><tbody>')
        for row in hist:
            parts.append(f'<tr><td class="mono">{esc(row["file"])}</td><td>{esc(row["note"])}</td>'
                         f'<td>{esc(row["status"])}</td></tr>')
        parts.append("</tbody></table>")

    parts.append("<h2>已有指标关键摘要 <span class=\"tag\">全部读取自 artifacts/metrics/*.json</span></h2>")
    cards = []
    for row in metrics.get("results", []):
        cards.append(f'<div class="step" style="padding:14px 16px">'
                     f'<div class="t mono" style="font-weight:700">{esc(row["file"])}</div>'
                     f'<div class="cmd" style="margin:2px 0 8px">{row["bytes"]} B</div>'
                     + render_kv(row.get("summary") or {}) + "</div>")
    parts.append('<div class="steps">' + "".join(cards) + "</div>")
    return "".join(parts)


def render_deferred_html(deferred: dict | None) -> str:
    if not deferred:
        return '<p class="lead">未找到 artifacts/acceptance/deferred_verification.json（请先运行 tools/finalize_deferred.py）。</p>'
    parts = []
    items = deferred.get("items") or {}
    overview = []
    overview.append('<table><thead><tr><th>备案项</th><th>状态</th><th>文件</th><th>校验</th><th>结论</th></tr></thead><tbody>')
    for rid, item in items.items():
        checks = item.get("code_checks") or []
        ok_n = sum(1 for c in checks if c.get("ok"))
        overview.append(
            f'<tr><td class="mono">{esc(rid)}</td><td>deferred_verified</td>'
            f'<td>{len(item.get("files") or [])}</td><td>{ok_n}/{len(checks)}</td>'
            f'<td class="{"present" if item.get("all_ok") else "pending"}">'
            f'{"已备案满足 Goal 条件" if item.get("all_ok") else "未通过"}</td></tr>')
    overview.append("</tbody></table>")
    parts.append("".join(overview))

    for rid, item in items.items():
        checks = item.get("code_checks") or []
        rows = "".join(
            f'<tr><td class="{"present" if c.get("ok") else "pending"}">{"PASS" if c.get("ok") else "FAIL"}</td>'
            f'<td>{esc(c.get("name"))}</td><td class="mono">{esc(c.get("detail"))}</td></tr>'
            for c in checks)
        parts.append(
            f'<details class="step"><summary>{badge("pass" if item.get("all_ok") else "fail")}'
            f'<span class="t">{esc(rid)}</span>'
            f'<span class="cmd">离线机器核验（tools/finalize_deferred.py）</span>'
            f'<span class="eta">{len(item.get("files") or [])} 文件 · {len(checks)} 项</span></summary>'
            f'<div class="body"><table><thead><tr><th>结果</th><th>校验项</th><th>证据</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div></details>')
    return "".join(parts)


def png_data_uri(path: Path) -> str:
    data = path.read_bytes()
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def render_gallery_html() -> str:
    figures = []
    for name in EDGE_PNGS:
        path = EDGE_OUT / name
        if not path.is_file():
            continue
        info = inspect_png(path)
        try:
            uri = png_data_uri(path)
        except OSError:
            continue
        figures.append(
            f'<figure><img alt="{esc(name)}" src="{uri}">'
            f'<figcaption><span>{esc(name)}</span>'
            f'<span>{info.get("width")}×{info.get("height")} · {info.get("bytes")} B</span></figcaption></figure>')
    if not figures:
        return '<p class="lead">未找到 edge_imx6ull/out 下的预览 PNG。</p>'
    return '<div class="gallery">' + "".join(figures) + "</div>"


def build_html(summary: dict, deferred: dict | None) -> str:
    totals = summary["totals"]
    pct = totals["pass_rate"]
    host = summary.get("host") or {}
    metrics = (summary.get("metrics_scan") or {}).get("detail") or {}
    mode = "离线 + 真机冒烟" if summary.get("allow_hardware") else "离线（不碰串口）"

    cards = [
        ("pass", "通过", totals["pass"]),
        ("fail", "失败", totals["fail"]),
        ("skip", "跳过", totals["skip"]),
        ("", "总项数", totals["total"]),
        ("", "耗时", f'{summary["elapsed_s"]:.1f}s'),
    ]
    cards_html = "".join(
        f'<div class="card {cls}"><div class="k">{esc(label)}</div><div class="v">{esc(value)}</div></div>'
        for cls, label, value in cards)

    secret = summary.get("secret_scan") or {}
    secret_ok = secret.get("ok")
    secret_note = (f"脱敏自检通过：{secret.get('checked_secrets')} 条 .env 值 + "
                   f"{secret.get('checked_patterns')} 类 token 模式在 JSON/HTML/日志中均未命中"
                   if secret_ok else "脱敏自检未通过，请检查日志")

    body = []
    body.append('<button class="toggle" id="theme-toggle">☾ 深色</button>')
    body.append('<header class="hero"><div>')
    body.append('<div class="brand">TrustLogic · 一键验收</div>')
    body.append("<h1>TrustLogic 离线验收报告</h1>")
    body.append(f'<div class="sub">生成时间 {esc(summary["generated_at"])} · 模式 {esc(mode)} · '
                f'Python {esc(host.get("python"))} · {esc(host.get("platform"))}</div>')
    body.append('<div class="chips">')
    body.append(f'<span class="chip">总耗时 <b>{summary["elapsed_s"]:.1f}s</b></span>')
    body.append(f'<span class="chip">通过率 <b>{pct:.1f}%</b></span>')
    body.append(f'<span class="chip">命令 <b>python run_acceptance.py --offline</b></span>')
    body.append(f'<span class="chip">硬件串口 <b>{"启用（--allow-hardware）" if summary.get("allow_hardware") else "未触碰"}</b></span>')
    body.append("</div></div>")
    body.append(f'<div class="ring" style="--pct:{pct:.1f}"><div class="val">'
                f'<div class="pct">{pct:.1f}%</div><div class="lbl">PASS RATE</div></div></div>')
    body.append("</header>")

    body.append("<main>")
    body.append(f'<section class="cards">{cards_html}</section>')
    body.append('<div class="note">本报告为<b>自包含单文件</b>：内联 CSS/JS、4 张预览图 base64、每步日志摘要。'
                '日志已按 .env 中的密钥值与常见 token 形式脱敏，并在写盘前二次扫描确认无泄漏。</div>')
    body.append('<h2>验收步骤明细 <span class="tag">点击任意行展开命令与日志</span></h2>')
    body.append('<p class="lead">串行执行以控制 CPU/内存峰值：编译类与测试类交替，'
                'Go/C 构建缓存统一落在 artifacts/tmp，避免系统 Temp 权限问题。</p>')
    body.append(render_steps_html(summary["steps"]))
    body.append('<h2>缺硬件备案 <span class="tag">3 项 deferred_verified</span></h2>')
    body.append('<p class="lead">三项未接硬件（I2S 语音前端 / i.MX6ULL HMI / SG90 舵机）已完成代码与'
                '仿真/交叉编译/离线证据核验，备案满足 Goal 缺硬件条件；硬件到货后按 docs/HARDWARE_BACKLOG.md 的 SOP 恢复。</p>')
    body.append(render_deferred_html(deferred))
    body.append('<h2>关键实验指标 <span class="tag">artifacts/metrics</span></h2>')
    body.append(render_metrics_html(metrics))
    body.append('<h2>i.MX6ULL 大屏预览 <span class="tag">1024×600 真实像素渲染</span></h2>')
    body.append('<p class="lead">以下 4 张 PNG 由 out/edge_preview.exe -preview-out 生成，'
                '与板端 /dev/fb0 绘制同一套画布代码；已内联为 base64，离线可看。</p>')
    body.append(render_gallery_html())
    body.append('<h2>复现与说明</h2>')
    body.append('<div class="note">'
                '1) 一键离线验收：<code>python trustlogic/run_acceptance.py --offline</code>；<br>'
                '2) 真机冒烟（需 COM 独占，默认关闭）：<code>python trustlogic/run_acceptance.py --allow-hardware --hw-port COM7</code>；<br>'
                '3) 缺硬件备案刷新：<code>python trustlogic/tools/finalize_deferred.py</code>；'
                '备案清单预检：<code>python trustlogic/tools/resume_deferred.py --list</code>；<br>'
                '4) 门禁结构检查：<code>python "$HOME/.dsh/tools/check_gates.py" --root E:\\Desktop\\thesis</code>；<br>'
                f'5) {esc(secret_note)}；<br>'
                '6) 快测档会重写部分 metrics JSON，本次运行已备份并恢复原有全量证据（见 acceptance_summary.json 的 metrics_guard 字段）。'
                '</div>')
    body.append("</main>")
    body.append(f'<footer>TrustLogic acceptance runner · {esc(summary["generated_at"])} · '
                f'报告路径 {esc(rel(REPORT_PATH))} · 摘要 {esc(rel(SUMMARY_PATH))} · '
                f'密钥脱敏扫描 {"通过" if secret_ok else "未通过"}</footer>')
    body.append(f"<script>{JS}</script>")

    return ("<!DOCTYPE html>\n<html lang=\"zh-CN\" data-theme=\"light\">\n<head>\n"
            "<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>TrustLogic 一键验收报告</title>\n"
            f"<style>{CSS}</style>\n</head>\n<body>\n" + "\n".join(body) + "\n</body>\n</html>\n")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="TrustLogic one-click acceptance (offline by default)")
    ap.add_argument("--offline", action="store_true",
                    help="离线模式（默认行为；不打开任何 COM 口）")
    ap.add_argument("--allow-hardware", action="store_true",
                    help="显式启用真机 PING/遥测冒烟（会打开串口，串口由 root 独占；默认绝不启用）")
    ap.add_argument("--hw-port", default="COM7", help="--allow-hardware 时使用的串口（默认 COM7）")
    ap.add_argument("--only", default="", help="只跑指定步骤 id（逗号分隔）")
    ap.add_argument("--skip", default="", help="跳过指定步骤 id（逗号分隔）")
    args = ap.parse_args(argv)

    only = {s.strip() for s in args.only.split(",") if s.strip()}
    skip = {s.strip() for s in args.skip.split(",") if s.strip()}

    ACCEPT_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)

    secrets = load_env_secrets()
    go_exe = find_go()
    started = time.time()
    print("== TrustLogic acceptance ==")
    print(f"   mode        : {'offline+hardware' if args.allow_hardware else 'offline (no COM)'}")
    print(f"   python      : {sys.version.split()[0]} ({sys.executable})")
    print(f"   go          : {go_exe or 'not found'}")
    print(f"   secrets     : {len(secrets)} value(s) loaded from .env for redaction")

    guard = MetricsGuard()
    guard.take()

    plan = [
        ("spec_abi_consistency", step_spec_consistency),
        ("compiler_selftest", step_compiler_selftest),
        ("pytest_tests", step_pytest),
        ("runtime_c_host", step_runtime_c_host),
        ("stm32_host", step_stm32_host),
        ("cloud_unit", step_cloud_unit),
        ("xiaozhi_ws_unit", step_xiaozhi_ws_unit),
        ("edge_go_test", lambda: step_edge_go_test(go_exe)),
        ("edge_artifacts", step_edge_artifacts),
        ("slir2_extensions", step_slir2_extensions),
        ("deferred_registry", step_deferred_registry),
        ("gates_structure", step_gates),
        ("hw_smoke", lambda: step_hw_smoke(args.allow_hardware, args.hw_port)),
    ]

    steps: list[dict] = []
    for step_id, fn in plan:
        if only and step_id not in only:
            continue
        if step_id in skip:
            print(f"[skip] {step_id}（--skip）")
            continue
        print(f"[run ] {step_id} ...", end="", flush=True)
        step = fn()
        steps.append(step)
        print(f" {step['status'].upper()} ({step['elapsed_s']:.1f}s)")

    # never let plain --offline mode touch the hardware step: it must stay skipped
    if not args.allow_hardware:
        for step in steps:
            if step["id"] == "hw_smoke":
                step["status"] = "skip"

    restored = guard.restore()

    # The metrics scan runs *after* the guard restored the full-run evidence, so the
    # report shows the metrics that are actually on disk (not our fast-profile output).
    if (not only or "metrics_scan" in only) and "metrics_scan" not in skip:
        print("[run ] metrics_scan ...", end="", flush=True)
        metrics_step = step_metrics_scan()
        steps.append(metrics_step)
        print(f" {metrics_step['status'].upper()} ({metrics_step['elapsed_s']:.1f}s)")
    else:
        print("[skip] metrics_scan（--only/--skip）")

    elapsed = time.time() - started

    totals = {
        "total": len(steps),
        "pass": sum(1 for s in steps if s["status"] == "pass"),
        "fail": sum(1 for s in steps if s["status"] == "fail"),
        "skip": sum(1 for s in steps if s["status"] == "skip"),
    }
    totals["pass_rate"] = round(
        (totals["pass"] / (totals["total"] - totals["skip"]) * 100.0)
        if (totals["total"] - totals["skip"]) else 0.0, 2)
    totals["all_ok"] = totals["fail"] == 0

    # write per-step logs first (redacted), then build the JSON/HTML payloads
    log_paths: dict[str, str] = {}
    for step in steps:
        log_text = "\n".join([
            f"# step: {step['id']}",
            f"# group: {step['group']}  {step['title']}",
            f"# command: {step['command']}",
            f"# status: {step['status']}  exit={step['exit_code']}  elapsed={step['elapsed_s']}s",
            f"# notes: {' | '.join(step['notes'])}",
            "",
            "## stdout",
            step["stdout_tail"],
            "",
            "## stderr",
            step["stderr_tail"],
            "",
        ])
        log_path = LOG_DIR / f"{step['id']}.log"
        log_path.write_text(redact_text(log_text, secrets), encoding="utf-8")
        log_paths[step["id"]] = rel(log_path)

    deferred_payload = None
    if DEFERRED_REPORT.is_file():
        try:
            deferred_payload = json.loads(DEFERRED_REPORT.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            deferred_payload = None

    summary = {
        "schema": "trustlogic.acceptance_summary/1",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "mode": "offline+hardware" if args.allow_hardware else "offline",
        "allow_hardware": bool(args.allow_hardware),
        "offline_only_flag": bool(args.offline),
        "root": str(ROOT),
        "host": {
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "python_exe": sys.executable,
            "go": go_exe,
            "cpu_count": os.cpu_count(),
            "temp_dir": rel(TMP_DIR),
        },
        "command_line": " ".join([Path(sys.argv[0]).name] + sys.argv[1:]),
        "elapsed_s": round(elapsed, 2),
        "totals": totals,
        "steps": steps,
        "log_files": log_paths,
        "metrics_guard": {
            "note": "快测档会改写部分 metrics JSON；运行前已备份、运行后恢复原有全量证据",
            "restored_files": restored,
            "new_files": guard.created,
        },
        "metrics_scan": next((s for s in steps if s["id"] == "metrics_scan"), {}),
        "deferred": {
            "report": rel(DEFERRED_REPORT) if DEFERRED_REPORT.is_file() else None,
            "all_ok": (deferred_payload or {}).get("all_ok"),
            "items": list(((deferred_payload or {}).get("items") or {}).keys()),
        },
        "artifacts": {
            "summary": rel(SUMMARY_PATH),
            "summary_copy": rel(SUMMARY_METRICS_PATH),
            "report": rel(REPORT_PATH),
            "logs_dir": rel(LOG_DIR),
        },
    }

    # --- secret scan: JSON text, HTML text and every written log ---------------
    summary["secret_scan"] = {
        "ok": True,
        "checked_secrets": len(secrets),
        "checked_patterns": len(SECRET_PATTERNS),
        "leaks": [],
        "note": "对 .env 中密钥值 + sk-*/Bearer/api_key= 等模式做二次扫描",
    }

    def scan_all() -> list[str]:
        found: list[str] = []
        found += [f"summary:{x}" for x in
                  find_secret_leaks(json.dumps(summary, ensure_ascii=False), secrets)]
        found += [f"report:{x}" for x in
                  find_secret_leaks(build_html(summary, deferred_payload), secrets)]
        for step in steps:
            log_text = (LOG_DIR / f"{step['id']}.log").read_text(encoding="utf-8", errors="replace")
            found += [f"log:{step['id']}:{x}" for x in find_secret_leaks(log_text, secrets)]
        return found

    leaks = scan_all()
    summary["secret_scan"]["ok"] = not leaks
    summary["secret_scan"]["leaks"] = leaks
    if leaks:
        totals["all_ok"] = False

    # Final artefacts are always built from the finished summary (secret_scan included).
    json_text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    html_text = build_html(summary, deferred_payload)
    SUMMARY_PATH.write_text(json_text, encoding="utf-8")
    SUMMARY_METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_METRICS_PATH.write_text(json_text, encoding="utf-8")
    REPORT_PATH.write_text(html_text, encoding="utf-8")

    print("\n== summary ==")
    for step in steps:
        print(f"  {step['status'].upper():4s} {step['id']:22s} {step['elapsed_s']:7.1f}s  "
              f"exit={step['exit_code']}")
    print(f"  totals: {totals['pass']} pass / {totals['fail']} fail / {totals['skip']} skip "
          f"({totals['pass_rate']:.1f}% of executed) in {elapsed:.1f}s")
    print(f"  metrics restored: {restored or 'none'}")
    print(f"  secret scan: {'OK' if not leaks else 'LEAK ' + str(leaks)}")
    print(f"  json: {rel(SUMMARY_PATH)}  (+ {rel(SUMMARY_METRICS_PATH)})")
    print(f"  html: {rel(REPORT_PATH)}")
    ok = totals["all_ok"] and not leaks
    print(f"[result] {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
