# TrustLogic 四组公平消融预生成报告（PC-only）

- manifest: `E:\Desktop\thesis\trustlogic\experiments\ablation_prep\manifest.json`
- model: `deepseek-v4.1-flash-1214`
- generated_at: `2027-01-01T03:34:36+0800`
- tasks: 12（12 个不同 family，frame 40–66，全部在 20–120 内）
- 总 API 花费: **0.234296 CNY**（约 0.032541 USD）

| task | family | frames | L0 link | L0 blacklist | L1 link | L1 blacklist(any/final) | L2 compile/oracle | L3 compile/oracle | L2 cost | L3 cost |
|---|---|---|---|---|---|---|---|---|---|---|
| dev_0001 | tilt_interlock | 50 | OK | False | OK | False/False | OK/FAIL | OK/PASS | 0.006016 | 0.005238 |
| dev_0002 | hysteresis_alarm | 46 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.006104 | 0.005301 |
| dev_0003 | pose_sequence | 60 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.002567 | 0.004492 |
| dev_0004 | lux_tilt_combo | 44 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.002504 | 0.004649 |
| dev_0005 | reciprocate_patrol | 66 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.002321 | 0.004387 |
| dev_0006 | estop_response | 56 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.002408 | 0.005604 |
| dev_0007 | ramp_sweep | 44 | OK | False | OK | False/False | OK/FAIL | OK/PASS | 0.002596 | 0.004723 |
| dev_0008 | lux_ladder | 42 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.002276 | 0.004657 |
| dev_0009 | proportional_level | 56 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.002512 | 0.005498 |
| dev_0010 | param_adjust | 40 | OK | False | OK | False/False | OK/FAIL | OK/PASS | 0.002298 | 0.004350 |
| dev_0011 | mode_toggle | 52 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.002276 | 0.004904 |
| dev_0012 | emit_event_sync | 56 | OK | False | OK | False/False | OK/PASS | OK/PASS | 0.005401 | 0.004788 |

## 汇总

- L0: linked_ok 12/12, final_c_compiles 12/12, 黑名单最终命中 0/12 (任一 attempt 命中 0/12), attempts={1: 12}
- L1: linked_ok 12/12, final_c_compiles 12/12, 黑名单最终命中 0/12 (任一 attempt 命中 0/12), attempts={1: 12}
- L2: compile_ok 12/12, host oracle pass 9/12, attempts={2: 3, 1: 9}
- L3: compile_ok 12/12, host oracle pass 12/12, attempts={1: 12}
- per-level 花费: L0=0.090296 CNY, L1=0.046131 CNY, L2=0.039279 CNY, L3=0.058591 CNY
- per-level LLM 调用次数: L0=12, L1=12, L2=15, L3=12

## L2 宿主 Oracle 未通过的任务（供论文分析）

- dev_0001 (tilt_interlock, oracle=servo_home_recovery): servo1_cdeg 在窗口 [0, 8] 末尾应为 9500±220，实际末帧为 5000（尾部 [5000, 5000, 5000]）；servo1_cdeg 在窗口 [21, 30] 末尾应为 5000±220，实际末帧为 3000（尾部 [3000, 3000, 3000]）；servo1_cdeg 在窗口 [38, 50] 末尾应为 9500±220，实际末帧为 5000（尾部 [5000, 5000, 5000]）
- dev_0007 (ramp_sweep, oracle=ramp_monotonic): servo1_cdeg 在窗口 [9, 44] 末尾应为 11100±200，实际末帧为 10200（尾部 [9600, 9900, 10200]）
- dev_0010 (param_adjust, oracle=param_write_value): led_on_mask 在窗口 [10, 22] 内应始终包含掩码 8（0b1000），实际 [0]；窗口 [10, 22] 内期望出现 事件码 7 至少 1 次，实际 0 次（实际事件 [0]）；窗口 [10, 22] 内未观察到 param_id=1 的参数写入（实际 param_id 集合 [0]）
