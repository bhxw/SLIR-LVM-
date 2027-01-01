# SLIR 2.0 表达力扩展技术规格（冻结版 v1）

本文档是本轮表达力扩展的唯一接口契约。所有改动不得改变 `InputImage`（32B）、`OutputImage`（32B）、`PkgHeader`（64B）和 `TelemetryPayload`（64B）的字节布局。

**Safety Kernel 冻结声明**：`runtime_c/src/safety.c` 保持 SLIR 1.0 原始实现 100% 不变（不引入任何目标跟踪插补修改），确保 `stop` 立即冻结与 `wait` 挂起期间保持当前位置的原有安全语义，旧数据集参考实现与全部宿主测试零回归。周期往复动作推荐采用计时器条件循环范式 `if (uptime_ms() % T_ms) < half_ms then write ... else write ... end`（每拍刷新 `write` 触发 Safety 斜率限幅连续推进），或 `every` 块修改变量配合主段每拍 `write`。

## 1. 只读输入字段与扩展观测寄存器（`LD_IN`）

- `MAX_LOCAL_VARS`：从 8 改为 **16**（`spec/abi_spec.py` 修改后运行 `spec/gen_spec.py` 生成 `runtime_c/include/safevm_abi.h` 和 `compiler/constants.py`）。在 `MAX_LOCAL_VARS=16` 下 `sizeof(SvmContext)` 必须 ≤ 256B（预计 152+32=184B，若超 256 用 `static_assert` 立即拦截）。
- `IN_FIELD_COUNT`：从 6 改为 **16**。
- `LD_IN` 行为定义（STM32 固件 C `runtime_c/src/safevm.c`、宿主 C DLL 与 Python 参考 VM `compiler/reference_vm.py` 必须严格一致）：
  - `fid = 0..5`：与原定义**完全一致**，读取传入的 `InputImage` 结构体原字段：`0:pitch_cdeg, 1:roll_cdeg, 2:acc_mg, 3:gyro_z_dps10, 4:ext_lux, 5:tick_ms`。
  - `fid = 6..15`：读取宿主全局只读扩展输入数组 `svm_ext_inputs[16]`（`int32_t`），由 `runtime_c/include/safevm_abi.h` 声明、`runtime_c/src/safevm.c` 定义：`int32_t svm_ext_inputs[16];` 和辅助内联/函数 `svm_set_ext_input(uint32_t fid, int32_t value)`。
    - **宿主 C DLL `run_trace` 路径**：在每次 `safevm_run_tick` 调用前，ctypes 包装器根据该帧 `inputs` 字典中的对应键值写入 `svm_ext_inputs[fid]`；若 `inputs` 字典未给出该键，默认写入安全中性值（`lin_acc_mg=0`、`dt_ms=50` 或按 `period_ms`、其余陀螺/加速度分量默认 0），保证旧测试无扩展字段时行为完全可预期。
    - **STM32 固件路径**：`stm32/app/tasks_sensor.c` 在每拍传感器采集计算后调用 `svm_set_ext_input(fid, value)` 写入真实值；`test_mode` 下若 `MSG_TEST_INPUT` 只传 32B InputImage，`in->pitch_cdeg/roll_cdeg` 仍按原字段，`svm_ext_inputs` 保持由 `sensor_task` 或测试扩展帧（见下）填充。

| fid | 常量名（`IN_EXT_*`） | SLIR 函数名 | 物理含义与单位 | 映射的 `caps_read` 权限位 |
|---|---|---|---|---|
| 6 | `IN_EXT_ACC_X` | `acc_x()` | X 轴加速度 mg | bit 2（同 `acc`） |
| 7 | `IN_EXT_ACC_Y` | `acc_y()` | Y 轴加速度 mg | bit 2（同 `acc`） |
| 8 | `IN_EXT_ACC_Z` | `acc_z()` | Z 轴加速度 mg（平放约 +1000 mg） | bit 2（同 `acc`） |
| 9 | `IN_EXT_GYRO_X` | `gyro_x()` | X 轴角速度 dps10（1°/s = 10） | bit 3（同 `gyro`） |
| 10 | `IN_EXT_GYRO_Y` | `gyro_y()` | Y 轴角速度 dps10 | bit 3（同 `gyro`） |
| 11 | `IN_EXT_GYRO_ABS` | `gyro_abs()` | 三轴角速度合成幅值 dps10（`isqrt(gx²+gy²+gz²)`） | bit 3（同 `gyro`） |
| 12 | `IN_EXT_LIN_ACC` | `lin_acc()` | 去重力线加速度幅值 mg（`abs(acc_mg_total - 1000)` 或去重力矢量幅值，取 `lin_acc_mg`） | bit 2（同 `acc`） |
| 13 | `IN_EXT_DT_MS` | `dt_ms()` | 距上一拍采样间隔 ms（典型 20~50） | bit 5（同 `uptime_ms`） |
| 14 | `IN_EXT_ACC_ABS` | `acc_abs()` | 三轴加速度合成幅值 mg（即 `acc_mg`，提供语义直观命名） | bit 2（同 `acc`） |
| 15 | 保留扩展 | `ext15()`（内部调试别名） | 预留扩展槽 | bit 0 |

**权限位映射规则（C 与 Python validator 必须一致）**：在 `runtime_c/src/safevm.c` 和 `runtime_c/src/validator.c`（以及 `compiler/bytecode.py`）中定义一个小函数/映射表 `in_cap_bit_for_fid(fid)`：若 `fid < 6` 返回 `1u << fid`；否则按上表映射回 `acc`/`gyro`/`uptime` 对应的基础能力位（或 `ext15` 映射 bit 0），使 `caps_read` 包头 32 位格式与 `Host Ceiling` 无需任何改动！旧程序 `caps_read` 完全不受影响。

## 2. 语言文法扩展（编译为纯现有 32 个操作码）

1. **`wait` 扩展**：接受整数或小数后跟 `ms` 或 `s`（如 `wait 1300 ms`、`wait 1.3 s`、`wait 2 s`、`wait 500 ms`）。
   - 编译期精确换算为整数毫秒：`ms` 单位四舍五入到整数，`s` 单位乘以 1000 四舍五入（用 `Decimal(str(v))` 精确十进制计算避免浮点误差）。
   - 合法范围：**20 ≤ ms ≤ 60000**（即 0.02s..60s），超界报错 `WAIT_RANGE`。
2. **并行周期原语 `every <周期> [ms|s] do ... end`**（周期也支持小数与 `s` 单位，规则同 `wait`，范围 20..60000 ms）：
   - 语义：从脚本启动 `uptime_ms() >= T_ms` 后第一次触发，随后每 `T_ms` 毫秒触发一次块内语句（`k` 保存下次目标触发时刻，初值为 `T_ms`）。
   - 槽位规则：`every` 块每个占用一个隐藏物理变量槽 `k`（内部名 `__ev0, __ev1, ...`）。VM 物理槽共 `MAX_LOCAL_VARS = 16` 个，因此 **`用户显式 var 数量 + every 块总数 ≤ 16`**（在 `normalise()` 中硬校验，超出报错 `VAR_RANGE` 提示减少变量或合并周期）。
   - **锁定的精确展开指令序列**（已核对 `POP2(a,b)`：栈顶弹给 `b`、次顶弹给 `a`，因此 `now` 先压栈在下、`target` 后压栈在上，`LT` 计算 `now < target`）：
     ```
     LD_IN 5              # 压栈 now = uptime_ms()
     LD k                 # 压栈 target = k
     LT                   # POP2(a=now, b=target)，压入 (now < target) ? 1 : 0
     JNZ label_skip       # 若 now < target (未到点) 为 1，跳到 label_skip 跳过本块（正向跳转 off > 0）
     ... 块内语句 ...      # 执行触发动作（无 wait/stop，保证栈平衡为 0）
     LD k                 # 压栈当前 k
     PUSH T_ms            # 压栈周期常量 T_ms
     ADD                  # k + T_ms（下次触发时刻）
     ST k                 # 写回隐藏槽 k
     label_skip:
     ```
     所有跳转均为正向 `JNZ`（`off > 0`），保持严格 DAG 有界；即使块体不执行也不会增加栈高（分支合并点栈高均为 0）。
  - **约束**：`every ... end` 块内部**禁止 `wait` 和 `stop` 语句**（编译报错 `EVERY_BODY_RESTRICTED`），允许 `write/set/if/emit/report/repeat`。这样保证不会跨 `YIELD` 边界悬挂栈或破坏定时状态。
3. **`report(expr)`**：支持两种形式：`report 5` 或 `report(x + 1)` / `report x`（解析器统一接受 `report` 后接表达式或带括号表达式）。编译为：
   ```
   PUSH 254      # PARAM_USER_REPORT = 254
   WR 6          # param_id = 254
   <expr>
   WR 7          # param_value = expr
   ```
   能力位复用 `param`（与 `set_tilt_warn` 一致的写权限 `caps_write` bit）。Python validator 和 C validator 检查 `WR` cap_id=6/7 走原有 `param` 写权限位检查即可。
4. **带参纯函数**：`abs(x)`、`min(a, b)`、`max(a, b)`、`clamp(x, lo, hi)`。在 `ast_check` 中识别这些函数名并检查参数个数（1/2/2/3），codegen 依次求值各参数后发射现有 `OP_ABS`（1 参）、`OP_MIN`（2 参）、`OP_MAX`（2 参）、`OP_CLAMP`（3 参：压栈顺序 x, lo, hi，注意核对 `safevm.c:801` 的 `SVM_TICK_POP3(a,b,c)`：`POP3` 先弹出的赋给 `a` 再赋给 `b`、`c`——栈顶先弹，所以 `c` 是栈顶！必须核对并测试 `clamp(5, 0, 10)` 结果必须为 5，`clamp(20, 0, 10)` 为 10，`clamp(-3, 0, 10)` 为 0，在 `selftest` 写死断言这三个用例防弹栈顺序错）。
5. **`MAX_REPEAT` 与 `repeat`**：保留 `repeat N times`（N 范围 1..32，嵌套 ≤3 层），静态步数验证器仍会拦截展开后超出 `max_steps_per_tick` 的代码。

## 3. 数值上报通道（`PARAM_USER_REPORT = 254`、`MSG_USER_REPORT = 0x28`）

- `spec/abi_spec.py` 新增 `PARAM_USER_REPORT = 254` 与 `MSG_USER_REPORT = 0x28`（同步生成到 `compiler/constants.py` 与 `safevm_abi.h`）。
- `spec/gen_spec.py` 中 C 头文件输出逻辑里 `MSG_` 常量若未被生成，补充生成 `MSG_USER_REPORT`（检查 `abi_spec.py` 其它 `MSG_` 是否由 Python 端使用，避免破坏现有 C 消息枚举重名——先 grep `stm32/app/` 里的 `MSG_USER_REPORT` 和 `MSG_` 定义方式，若 STM32 `app_proto.h` 手写宏定义则在 `app_proto.h` 添加 `#define MSG_USER_REPORT 0x28`，`compiler/constants.py` 同步加 `MSG_USER_REPORT = 0x28`）。
- `safety.c` 只对 `param_id == PARAM_TILT_WARN_CDEG (1)` 处理内部参数更新；`param_id == 254` 不在 `safety.c` 中被夹到 `[500,4500]`，保持 `out->param_value` 原值透传（注意确认 `safety.c` 不会清空 `param_value`！）。
- `stm32/app/tasks_control.c`：在 `apply_outputs` 或 `control_tick` 末尾检查 `g_ctl.cur_out.param_id == PARAM_USER_REPORT`：若 `g_ctl.cur_out.param_value != last_report_val` 或 `now - last_report_ms >= 200`，则组包 `<IiI`（12B：int32 value, uint32 tick_ms, uint32 active_seq）通过 `app_send_frame(APP_UART_ESP32, MSG_USER_REPORT, ADDR_ESP32, ...)` 发出。计数实时准确不受 500ms 事件冷却影响。
- `tools/esp_bridge.py`：在接收解析循环里识别 `msg_type == 0x28`（注意桥的路由方向：STM32 → ESP32 → PC，确认 ESP32 `bridge_core.c` 对 STM32 上行非 ACK 帧如何转发给 UART0——若 ESP32 只转发特定 msg_type 的遥测/故障帧，需要在 ESP32 `bridge_core.c` 转发白名单里加入 `0x28`，属透传只读转发不触安全红线）。

## 4. 兼容性保护底线

- 所有原有 `SLIR1` 程序（不超出原语法约束）编译出的字节码与 C/Python 行为保持不变。
- `spec/wire_and_semantics.md` 与 `spec/compiler_api_contract.md` 补充 SLIR 2.0 扩展章节说明，标注“保留扩展字段 fid 6..15，原 fid 0..5 不变”。
- 原有测试中的旧契约点（如变量数 9 报错、wait 60000 报错）同步改为符合新约束的越界测试值（17 个变量、70000ms），绝直接删掉安全测试。
