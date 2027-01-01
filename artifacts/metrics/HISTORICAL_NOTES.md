# 指标目录历史对照文件说明（非当前通过性指标）

本目录下绝大多数 JSON 为当前系统实测通过证据；以下两个文件为早期真机联调排障期的历史对照快照，仅用于证明调试历程，**不作为当前验收通过性指标**（`run_acceptance.py` 的 `HISTORICAL_METRICS` 中亦明确标注）：

- `link_baud_test.json`：早期尝试把 STM32 应用串口跑在 230400 波特率下上传出现 0/20 失败的历史对照。后续已将应用波特率统一固定为 115200，并把 ESP32 桥的 `app_baud` 用 `BR_SET_APP_BAUD` 自动同步为 115200（见 `phase0_bringup.json` 20/20 通过）。
- `stream_rx_fix_test.json`：修复 STM32 `poll_one_uart` 跨轮询组装缓冲索引局部变量清零 bug 过程中的中间迭代测试记录（其中严格序号 PING 曾达 50/50、30/30，文件整体 `all_pass=false` 源于当时早期上传尚未调通）。上传最终指标以 `script_upload_mass_test.json`（80/80）和 `phase0_bringup.json` 为准；硬复位恢复指标以 `rq4_nrst_fault_injection.json`（160/160，`pass=true`）为准。

其它所有标注 `pass: true` / `passed: true` / `all_passed: true` 的 RQ 实验文件均由真实运行脚本自动落盘。
