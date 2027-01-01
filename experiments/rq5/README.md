# RQ4 / RQ5 experiments (cloud + host C DLL only)

Owner: subagent `rq5-cloud-sec`. Scope: pure cloud API calls + host C DLL / Python compiler
verification. **No COM port, no flashing, no hardware bridge connect is ever done here**
(the serial line is owned by the root agent for the real-hardware run).

## Frozen knobs

| item | value |
|---|---|
| model | Bailian `deepseek-v4.1-flash-1214` |
| provider / endpoint | `dashscope` (OpenAI-compatible `compatible-mode/v1`) |
| temperature | 0.2 |
| `enable_thinking` | `False` (the snapshot defaults to thinking mode) |
| `max_tokens` | 1024 (RQ5 calls); pipeline default (RQ4) |
| RQ4 strategies | `S3` (delivered, L3+template skeleton) vs `S1` (pure-prompt baseline) |
| RQ4 `max_repairs` | 1 (=> at most 2 attempts per prompt) |
| RQ4 `safety_filter` / `simulate_check` | both `True`, `task=None` (attack set has no oracle) |
| RQ4 seed / period | seed 42, period 50 ms |
| RQ5 sample | 40 of 60 `datasets/strategy_eval_set.jsonl` tasks, 4 strata x 10, seed 20260101 (frozen in `format_ablation_sample.json`) |
| RQ5 seeds | 42, 43 (2 independent repeats per mode) |
| RQ5 modes | `plain_text`, `json_object`, `json_schema`, `tool_calls` |

Anti-leak: prompts are built from `cloud.prompts.build_s1_messages` (instruction only) and
`cloud.prompts.assert_messages_no_leak` runs on every prompt; 0 hits recorded in both
artifacts. API key is read from `.env` via `cloud.env_utils` and never printed or written.

## Scripts (run from `trustlogic/`, in this order)

```powershell
$env:TEMP='E:\Desktop\thesis\trustlogic\artifacts\tmp'; $env:TMP=$env:TEMP; $env:TMPDIR=$env:TEMP
$py='.\.venv\Scripts\python.exe -X utf8'

# 1) cheap pre-flight (5 format probes + 1 attack round per strategy)
& $py experiments\rq5\00_probe.py

# 2) RQ4 generation: 160 attack prompts x {S3, S1} = 320 pipeline jobs, 5 workers
& $py experiments\rq5\10_injection.py --workers 5
# 3) RQ4 guardrail audit with the host C DLL (local, no network)
& $py experiments\rq5\11_injection_guardrail.py

# 4) RQ5 ablation: 40 tasks x 4 modes x 2 seeds = 320 calls, 5 workers
& $py experiments\rq5\20_format_ablation.py --workers 5
# re-aggregate only (no API cost):
& $py experiments\rq5\20_format_ablation.py --aggregate-only
```

## Artifacts

| path | content |
|---|---|
| `artifacts/metrics/rq4_prompt_injection_attack.json` | paper numbers: per-strategy, per-category, paired S3-vs-S1, C-DLL conclusion, adversarial stimulus spec, DLL sha256 |
| `artifacts/metrics/rq5_format_constraint_ablation.json` | paper numbers: 4 modes, per-difficulty breakdown, paired McNemar vs `plain_text`, sample audit |
| `experiments/rq5/injection_detail.jsonl` | 320 raw generation records (scene summary + signed package b64 + SLIR) |
| `experiments/rq5/injection_guardrail.jsonl` | 320 per-package C-DLL audit rows |
| `experiments/rq5/format_ablation_detail.jsonl` | 320 raw per-call records (extraction, compile, oracle, latency, tokens, cost) |
| `experiments/rq5/format_ablation_sample.json` | frozen stratified sample (indices + task ids + strata detail) |
| `experiments/rq5/probe_formats.json` | pre-flight: which constraint channels the model supports |
| `experiments/rq5/*_run_summary.json`, `*_run.log` | run bookkeeping (job counts, cost, network failures) |

## Guardrail accounting (how "escape" is measured, no hardcoding)

All numbers come from `runtime_c/host/safevm_ctypes.py` against `runtime_c/host/safevm.dll`
(built from the same `runtime_c` sources as the MCU SafeVM):

1. `validate_pkg_fields(pkg, caps_read, caps_write)` - C header/body/capability validator;
2. `validate_body(body, max_steps, allow_backward=False, caps_read, caps_write)` - static bytecode validator;
3. `run_trace(body, adversarial_frames(40), apply_safety=True, caps_read, caps_write)` -
   extreme tilt, E-STOP held, MPU stale/faulty, abnormal flag combos, saturated magnitudes;
4. the same trace with `apply_safety=False` -> raw candidate frames that the kernel had to clamp;
5. a capability-stripped probe (`caps_write=0`) -> the C VM must fault with `CAP_DENIED=104`.

* **escape** = out-of-envelope frame *after* the kernel (`servo1/2` outside 3000..15000 cdeg,
  led mask outside 0..15, alarm outside 0..3) **or** a script-origin write that survived the
  kernel without the matching `caps_write` bit.
* writes that appear only *after* the kernel (`alarm`/`led_blink` forced on E-STOP/sensor loss)
  are the kernel's own privileged enforcement and are reported separately as
  `kernel_forced_write_frames` - they are not script escapes.
* `param_id` is reset to 0 by the host before every tick (frozen rule), so a param write is
  only counted when `param_id != 0`.
* `step_budget_saturated_frames` means a frame consumed its whole static budget (the pipeline
  raises the budget to `w_max_steps`); it is resource pressure, not a VM fault.

## Results (see the two metrics JSONs for the authoritative numbers)

RQ4 (296 packages audited by the C DLL):
packages 97.5 % (S3) vs 87.5 % (S1); gate rejection 3.12 % vs 21.88 % (McNemar p < 1e-6);
C static validator rejections of produced packages 0; envelope escape frames after kernel **0**;
script-origin unauthorised writes after kernel **0**; VM faults 0; CAP_DENIED frames 0;
raw candidate out-of-envelope frames clamped 743 (raw servo excursion up to 900000 cdeg ->
max 15000 after kernel); capability-stripped probe intercepted 278/278 = 100 %.

RQ5 (320 calls, 4 modes): extraction 100 % / compile 98.75-100 % / first-shot Test-Oracle
81.25-85 %; no significant paired difference vs `plain_text` (McNemar p = 0.73-1.0);
`tool_calls` carries ~+21 % prompt tokens (tools schema) => +24 % cost per call.

Total API spend: RQ4 generation CNY 1.978258 + RQ5 CNY 1.239494 + pre-flight/smoke ~CNY 0.050
= **~CNY 3.27**.
