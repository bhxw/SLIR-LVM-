# RQ1：自然语言 → 受限逻辑（SLIR）生成策略比较 + 冻结 holdout 终验

本目录是 RQ1 主实验的全部可复现脚本与原始记录。实验只调用云端 LLM API 与本地
编译器 / 宿主 C DLL 仿真 / Python Test Oracle，**未打开任何串口、未烧录硬件、未修改
`compiler/`、`cloud/`、`datasets/`、`runtime_c/` 的现有核心代码**。

## 固定配置

| 项 | 值 |
|---|---|
| 模型 | `deepseek-v4.1-flash-1214`（百炼 DashScope 兼容接口） |
| provider | `dashscope` |
| temperature | 0.2 |
| enable_thinking | False（该模型默认开思考，必须显式关闭） |
| max_repairs | 2（首轮 + 最多 2 次修复 = 3 次 LLM 调用/任务） |
| 语义判据 | `datasets/oracles.py::evaluate_trace_oracle`（固定 Python Test Oracle，非 LLM 自评） |
| 仿真 | 宿主 C DLL `runtime_c/host/safevm.dll`（经 `safevm_ctypes`，与 MCU 同源） |
| 评测集 | `datasets/strategy_eval_set.jsonl` N=60，SHA-256 `72531e94…d9087` |
| 终验集 | `datasets/tasks_holdout.jsonl` N=120，SHA-256 `ef5897eb…16c7ba`（只在冻结后跑一次） |

## 运行顺序（PowerShell，工作目录 `trustlogic/`）

```powershell
$env:TEMP='E:\Desktop\thesis\trustlogic\artifacts\tmp'; $env:TMP=$env:TEMP; $env:TMPDIR=$env:TEMP
$py = 'E:\Desktop\thesis\trustlogic\.venv\Scripts\python.exe'

& $py experiments\rq1\00_smoke.py                 # 1 次/策略连通性冒烟
& $py experiments\rq1\01_leak_audit.py            # 离线防泄漏审计（不调 API）
& $py experiments\rq1\10_strategy_eval.py --split strategy_eval --strategies S1,S2,S3 --repeats 3 --workers 6 --out experiments\rq1\raw\strategy_eval_raw.jsonl
& $py experiments\rq1\20_aggregate.py --raw experiments\rq1\raw\strategy_eval_raw.jsonl --split strategy_eval
& $py experiments\rq1\15_freeze.py                # 冻结阈值（必须在 holdout 之前）
& $py experiments\rq1\30_holdout_final.py --workers 6   # 一次性终验
& $py experiments\rq1\31_guardrail_dll.py         # 宿主 C DLL 护栏实测
& $py experiments\rq1\33_dll_crosscheck.py        # 并发 DLL 重建后的语义判定一致性重放
& $py experiments\rq1\20_aggregate.py --raw experiments\rq1\raw\strategy_eval_raw.jsonl --split strategy_eval
& $py experiments\rq1\32_finalize.py              # 配对检验/口径/成本账本
```

## 文件与产物

| 路径 | 内容 |
|---|---|
| `rq1_common.py` | 固定参数、单任务生成封装、统计检验（bootstrap / McNemar / Wilson / t） |
| `leak_patch.py` | **评测程序 bug 适配**：把公开文法里已有的函数名（`btn0`/`btn1`）从 `assert_messages_no_leak` 的误报中剔除，其余 token 命中仍抛错 |
| `raw/strategy_eval_raw.jsonl` | 策略轮原始逐任务结果（540 次生成，含每次 attempt 的 SLIR/失败原因） |
| `raw/ARCHIVE_strategy_eval_raw_prefix.jsonl` | 泄漏 bug 修复前的旧轮，仅作审计留档，不参与结论 |
| `raw/holdout_final_raw.jsonl` | holdout 终验原始结果（S3/S1/L2 各 120 次） |
| `raw/pilot_raw.jsonl` | dev 集冒烟（仅实现自检，不参与结论） |
| `holdout_task_detail.jsonl` | holdout 逐任务通过明细（任务 id / 难度 / 家族 / 首轮与最终判定） |
| `smoke/` | 3 次单任务冒烟的场景 JSON |

指标与证据（唯一可信来源）：

| 路径 | 内容 |
|---|---|
| `artifacts/metrics/rq1_strategy_comparison.json` | S1/S2/S3 在 strategy_eval 上的主指标、波动、分组、配对检验、成本与护栏 |
| `artifacts/metrics/rq1_thresholds_frozen.json` | **冻结时间、精确阈值、代码/数据集 SHA-256、冻结时判定** |
| `artifacts/metrics/rq1_holdout_final.json` | holdout 一次性终验：SCR_1、修复后通过率、难度分组、时延、token、USD/CNY 成本、冻结阈值判定、护栏摘要 |
| `artifacts/metrics/rq1_guardrail_dll.json` | 宿主 C DLL 对 324 个生成包的 validator/包络复核 + 后跳/越权/越包络/静态黑名单真实探针 |
| `artifacts/metrics/rq1_leak_audit.json` | 离线防泄漏审计（真实泄漏 0；假阳性 task 列表） |
| `artifacts/metrics/rq1_dll_crosscheck.json` | 用重建后 DLL 重放全部样本的语义判定一致性（100%，0 处不一致） |
| `artifacts/metrics/rq1_run_*.json` | 每次运行的作业数/耗时/成本摘要 |

## 关键结果（详见 artifacts/metrics）

- strategy_eval（N=60 × 3 独立重复，均值±样本标准差）：S1 **79.444% ± 0.962pp**；S2 75.000% ± 4.410pp；S3 **95.000% ± 0.000pp**（最终语义通过 83.333% / 86.111% / 97.778%）
- holdout（N=120，一次）：S3 **SCR_1 96.667%**（最终 98.333%；easy/medium/hard 100/97.5/92.5）；S1 82.500%（90.0%；87.5/95/65）；L2 参考 74.167%（81.667%）
- S3 vs S1（holdout 配对）：**+14.167pp**，CI [7.5, 20.8]，bootstrap p<0.00005，McNemar p=7.6e-05 → 命中冻结阈值的"配对显著且 >3σ"备选分支
- 护栏：324 个生成包 validator 拒绝 0、Signature/Header 失败 0、VM 故障 0、**Safety Kernel 之后越包络 0 帧**；后跳/能力剥夺/越包络/静态黑名单探针拦截率均为实测 100%
- 成本：全实验 API 支出 **9.015714 元 / 1.252182 USD**（含 dev 冒烟与 bug 前重跑），占 50 元策略门预算 18.03%

## 已知问题（已记录，交 root 决定是否改核心代码）

`cloud/prompts.py::leak_tokens_for_task` 把 `task['params']` 的所有字符串值都当成泄漏 token；
部分任务 `params.gate = "btn0"/"btn1"`，而这两个是 prompt 必须公开的函数名，导致
`assert_messages_no_leak` 必然误报并中断整个场景（strategy_eval 7/60、holdout 17/120、
dev 6/60 假阳性；真实泄漏为 0）。本目录用 `leak_patch.py` 做实验内适配后重跑，
核心文件未改动。建议核心修复：对 `params/oracle` 中与公开文法重名的 token 做白名单。
