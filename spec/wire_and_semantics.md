# TrustLogic 线协议、SLIR 语义与宿主安全规约（FROZEN v1）

本文件与 `trustlogic/spec/abi_spec.py`（经 `python trustlogic/spec/gen_spec.py` 生成 `safevm_abi.h` 与 `compiler/constants.py`）共同构成唯一真源。任何模块不得私自修改 opcode、字段偏移或消息编号；需要扩展时只追加保留编号并同步重新生成。

## 1. 串口内层帧与 COBS 封装（STM32↔ESP32 和 PC↔ESP32 共用）

- 内层帧字节布局（小端）：
  - `byte[0] = 0x54 ('T')`, `byte[1] = 0x4C ('L')`, `byte[2] = ver (1)`
  - `byte[3] = src_addr`, `byte[4] = dst_addr`, `byte[5] = type`
  - `byte[6..7] = seq`（u16 LE，请求-响应配对）
  - `byte[8..9] = len`（u16 LE，`0 <= len <= MAX_PAYLOAD (512)`）
  - `byte[10 .. 10+len-1]` = payload
  - 最后 2 字节 = `crc16_ccitt_false(inner[0 : 10+len])`（poly `0x1021`，初值 `0xFFFF`，不反射，无最终异或）的 u16 LE
  - 内层帧总长 = `12 + len`。
- 线上字节流 = `COBS(inner_frame)` 后紧跟一个字节 `0x00` 作为帧分隔符。
  - COBS 编码后数据内绝不含 `0x00`；单帧解码后必须检查：长度 ≥ 12、magic 两个字节匹配、`len` 字段等于 `decoded_len - 12`、`len <= 512`、CRC16 匹配，否则丢弃并递增本地错帧计数。
- 地址：Host/PC=`0` (`ADDR_HOST`)，ESP32 网关=`1` (`ADDR_ESP32`)，STM32-A=`2` (`ADDR_STM32_A`)，STM32-B=`3` (`ADDR_STM32_B`)，广播=`255`。
- ESP32 路由规则（简洁确定）：
  - 从 UART0（PC）收到帧：
    - `dst_addr == ADDR_ESP32 (1)` → 交给 ESP32 本地 Bridge 命令处理；
    - `dst_addr in (2, 3)` → 将内层帧原封不动写入 UART1（dst=2）或 UART2（dst=3）（应用态波特率）；
    - `dst_addr == 255` → 同时写入 UART1 和 UART2。
  - 从 UART1（STM32-A）或 UART2（STM32-B）收到帧：
    - 始终复制转发一份到 UART0 给 PC（若帧 `src_addr == ADDR_HOST` 或遥测/事件类广播）；
    - 若 `dst_addr == ADDR_ESP32 (1)`，也交给 ESP32 本地处理（例如 ESP32 烧录完成后以 `src=ADDR_ESP32` 发 `MSG_PING` 验证 STM32 是否启动成功，消费其 `MSG_PONG`）。

### 1.1 通用与脚本消息（`type` 字段）

- `MSG_PING (0x01)`：payload 可为空或 4B magic；响应 `MSG_PONG (0x02)`，payload 固定 16B 小端 `<BBHI I I` 更正为：`struct.pack('<BBHIIII', node_pkg_id, proto_ver, abi_ver, uptime_ms, free_stack_min, reset_cause)`？**统一精确格式**（写入本规范即冻结）：`MSG_PONG` payload 16B，格式 `'<BBHIII'` 是 2+2+12=16？不对，逐字节明确写出：`byte0 = node_pkg_id (1=A, 2=B)`，`byte1 = proto_ver (1)`，`byte2..3 = abi_version (u16 LE = 1)`，`byte4..7 = uptime_ms (u32 LE)`，`byte8..11 = fw_build_id (u32 LE，编译时传入的构建序号或 git hash 低 32 位)`，`byte12..15 = reset_cause_flags (u32 LE，RCC->CSR 原始复位标志快照)`。共 16B，Python 格式串 `'<BBHIII'` 长度 2+2+4+4+4=16 ✓（Python `struct.Struct('<BBHIII').size == 16` 请自行断言）。`MSG_PONG` 在启动后前 15 秒内每 500ms 由 STM32 主动以 `dst=ADDR_ESP32 (1)` 发送一次作为 `APP_HELLO`（使 ESP32 烧录完成后无需发命令即可检测启动成功），正常运行期收到 `MSG_PING` 回复 `MSG_PONG`。
- `MSG_ACK (0x03)`：payload 固定 4B `[ack_type u8, ack_seq u16 LE, status u8]`（注意对齐：用 `<BHB` 会 size=4 紧凑无填充，字节偏移 0,1..2,3）；`status = ST_OK (0)` 表示成功，非 0 见 `ST_ERR_*`。
- `MSG_NACK (0x04)`：payload 固定 4B 同 ACK 布局（`ack_type` 为失败原类型，`status` 为错误码）。
- `MSG_TELEMETRY (0x10)`：payload 为 `TelemetryPayload`（格式 `TELEMETRY_FMT`，64B 小端紧凑，`struct.Struct` 大小 64，C `sizeof(TelemetryPayload)==64` 已静态断言）。
  - `state` 字段枚举：`0=BOOT, 1=RUN, 2=TEST, 3=SAFE_HOLD, 4=SHADOW`。
- `MSG_FAULT_EVENT (0x11)`：payload 12B `'<HHII'`（`err_code u16, fault_cnt u16, seq u32, detail u32`）。

### 1.2 脚本包上传、激活与回滚消息

- 包二进制格式（发给 STM32 的完整 `pkg`）：
  - `PkgHeader` 64B（格式 `PKG_HDR_FMT`）+ `body`（`body_len` 字节，以 `[u16_le init_len][init][main]` 组织）+ `HMAC-SHA256`（32B，计算输入 = `header(64B) || body(body_len)`）。总长 = `96 + body_len`（`body_len <= 768` → 总包 ≤ 864B）。
  - `HMAC` 密钥：32B，开发默认值为 `DEFAULT_DEV_HMAC_KEY_HEX`（字节 `0x01..0x20`）；运行时若 `.env` 配置 `TRUSTLOGIC_HMAC_KEY_HEX` 则优先使用（32 字节 hex），STM32 固件编译时通过宏 `TRUSTLOGIC_HMAC_KEY`（16 个 uint32 或 32 字节数组头文件 `hmac_key.h` 由 Python 配置脚本生成到 `stm32/build/generated/hmac_key.h`）写入同一密钥。测试环境统一使用默认开发密钥以便开箱自动回归。
- `MSG_PKG_CHUNK (0x20)`：payload = `[pkg_total_len u16 LE][offset u16 LE][data...]`（`len(data) <= 256`，总 payload ≤ 260B ≤ 512B）。STM32 将分片写入静态暂存缓冲 `stage_buf[864]`（先清零/标记期望总长度），当收到的字节覆盖 `[0, pkg_total_len)` 完整无缺后，执行验证（HMAC、header 字段、`safevm_validate_body`）：
  - 验证通过：按 4 页轮换算法写入一个合适的 Flash 脚本槽页（擦除非活动旧页 → 分半字写记录头 `seq/pkg_len/pkg_crc32` 和包体 → 回读 CRC 校验 → 最后写 `commit_word=0xC0DE`），回复 `MSG_PKG_STORED (0x21)` payload 8B `'<BBHI'`（`status u8, slot u8, seq u32 LE, err u16 LE` 为 `'<BBHI'` 大小 8 ✓），`err` 字段在失败时填 `SVM_VAL_*` 或协议错误码（失败时不写 Flash 或该页保持无效 `commit_word`）。
  - 为简化分片收全判定：要求发送方按 `offset=0` 顺序连续发送分片，STM32 维护 `stage_received` 字节数，收到 `offset == stage_received` 的分片才追加并推进（乱序分片回 `ST_ERR_BAD_PARAM`，发送方重新从 0 发送）。简单可靠、单片 SRAM 仅需 1 个 `stage_buf[864]`。
- `MSG_PKG_INFO_REQ (0x22)`：空 payload → 回 `MSG_PKG_INFO (0x23)`：payload 固定 56B：前 48B 为 4 个槽各 12B 记录 `'<BBHII'`（`slot u8, committed u8, confirmed u8, commit_word u16 LE` —— 注意 `BBH` 只有 4 字节：写成 `slot u8 @0, committed u8 @1, flags u16 @2 (bit0:commit_valid, bit1:confirm_valid), seq u32 @4, reserved u32 @8`，格式 `'<BBHII'` 正好 12B）+ 末尾 8B `active_seq u32`（当前 RAM 激活运行版本序号，0 表示内置默认）和 `max_seq u32`（板上有效提交页最大序号）。Python 格式串：4 个 `'<BBHII'`（12B）拼接 + `'<II'`（8B）= 56B。
- `MSG_PKG_ACTIVATE (0x24)`：payload `[seq u32]`。找到 `commit_word==0xC0DE` 且 `monotonic_seq==seq` 且 CRC/HMAC 通过的页 → 将其作为当前候选激活运行（`safevm_load` + `safevm_reset_state` + `safevm_init_vars`），设为“试运行未确认”状态；回复 `MSG_ACK`。
- `MSG_PKG_CONFIRM (0x25)`：payload `[seq u32]`。若该页 `commit_word==0xC0DE` 且 `confirm_word==0xFFFF`，向偏移 `confirm_word`（处女 halfword）写入 `0xC0F1` 并更新 RAM 元数据；回复 `MSG_ACK`。
- `MSG_PKG_ROLLBACK (0x26)`：payload `[reason u32]`。立即把 RAM 当前激活脚本切回 `confirm_word==0xC0F1` 的最大序号有效页（若无已确认页则切到内置安全空逻辑），`rollback_cnt += 1`，发 `MSG_FAULT_EVENT` 与 `MSG_ACK`。
- 自动回滚规则：当前激活的是未确认（`confirm_word != 0xC0F1`）页时，只要 VM 返回 `ret >= 100`（任何 VM 故障）**当拍立即自动执行与 `MSG_PKG_ROLLBACK` 相同的回滚动作**（无需等外部命令），并向 UART 发送 `MSG_FAULT_EVENT`（`detail = fault_code`）；已确认版本若发生 VM 故障则丢弃本拍候选输出并执行 Safety Kernel，连续 3 次故障退回内置安全空逻辑。

### 1.3 测试与模糊测试消息（实现 PC 与实板高速可重复测试的核心）

- `MSG_TEST_MODE (0x30)`：payload `[enable u8]`。`enable=1` 时 `state` 置 `TEST`，VM 输入改用 `test_in`（由 `MSG_TEST_INPUT` 设置），真实 MPU6050 仍正常采集并在 `MSG_TELEMETRY` 的 `mpu_*` 字段上报；此模式下控制任务仍运行 `safety_apply`，但不把 `servo1/servo2` 写到外部危险执行器（PA8 PWM 可输出用于波形验证），防止测试回放驱动真实机构乱动。
- `MSG_TEST_INPUT (0x31)`：payload 为 32B `InputImage` 序列化字节 → 更新 `test_in`（若 `tick_ms` 字段为 0 可由固件填当前 `now_ms`）。
- `MSG_VM_LOAD_RAW (0x32)`：payload 固定头 12B `'<IIHHH'` 更正为精确 12B：`<caps_read u32 @0, caps_write u32 @4, max_steps u16 @8, flags u16 @10>`（格式 `'<IIHH'` = 12B）后跟 `body` 字节（`body_len <= RAW_FUZZ_MAX_BODY (440)`，总 payload ≤ 452B ≤ 512B）。`flags` 位定义：bit0 (`0x1`) = `skip_validation`（跳过加载期 validator 直接加载跑运行时 VM 鲁棒性测试）；bit1 (`0x2`) = `allow_backward`（允许回跳指令）；bit2 (`0x4`) = `skip_caps`（忽略权限位图，测权限门控消融）。
  - 固件动作：把 `body` 拷入专用 `raw_body_buf[RAW_FUZZ_MAX_BODY]`，若 `!skip_validation` 先调 `safevm_validate_body(body, len, max_steps, allow_backward, skip_caps, caps_read, caps_write)`；若验证返回非 0 → 回 `MSG_ACK`（`ack_type=MSG_VM_LOAD_RAW`，`status = 100 + (val_code % 100)`？不要编码混淆，直接回 `MSG_PKG_STORED`？**统一用固定响应消息 `MSG_VM_LOAD_RAW` 自身的响应帧**：`type = MSG_VM_LOAD_RAW (0x32)`，payload 固定 4B `'<HI'` 不对：`'<HH'` 4B = `val_code u16`（0 表示已加载成功，`SVM_VAL_*` 201..217 表示静态拒绝）+ `reserved u16`。定义清楚：收到 `MSG_VM_LOAD_RAW` 的响应是一帧 `type=MSG_VM_LOAD_RAW`，payload 4B `struct.pack('<HH', val_code, 0)`！简单明了，PC 一眼区分 `val_code`。
  - 若加载成功，初始化专用 `SvmContext raw_vm`（与产品 `active_vm` 完全分开！不影响产品正在跑的逻辑！），跑 `safevm_init_vars` 初始化 `vars`。
- `MSG_TEST_RUN (0x33)`：payload 4B 头 `'<BBH'`（`period_code u8, n_frames u8`（1..`TEST_RUN_MAX_FRAMES` = 10）+ `reserved u16`）后跟 `n_frames` 个 `InputImage`（每个 32B），总 payload ≤ `4 + 320 = 324B`。作用目标为**当前 RAM 中的 `raw_vm`**（若 `raw_vm` 未加载成功则全部返回 `ret_code = SVM_ERR_CORRUPT_BODY`）。
  - 固件对每一帧输入依次构造虚拟时间 `t_ms = input.tick_ms`（测试输入帧自带虚拟毫秒时间戳，支持测试 `YIELD` 定时恢复而无需真实 sleep！）：将 `in_frame` 与运行周期传给 `safevm_run_tick(&raw_vm, &in_frame, &cand, in_frame.tick_ms)`（测试循环内同步连续执行，不延时！）；记录 `raw_servo1_cdeg / raw_led_mask`（VM 原始写入候选 `cand` 的值），然后调 `safety_apply` 得到 `safe_servo1_cdeg / safe_led_mask` 与 `safety_modified`。若 `ret_code >= 100`（故障），后续帧将直接返回该故障码（或重置？为确定性，发生故障后保持 VM 当前错误锁定状态：固件设 `raw_vm_failed = 1`，后续帧 `ret_code` 返回同一首个故障码且 `steps=0`，便于精确定位程序在哪一帧第一次出错）。
  - 响应 `MSG_TEST_RESULT (0x34)`：payload 4B 头 `'<BBH'`（`n_frames u8` 放 byte1？统一：byte0 = `n_frames`，byte1 = `status`（0 正常），byte2..3 = `0`）+ `n_frames` 个 `FrameResult`（每个 20B，格式 `FRAME_RESULT_FMT`，`steps` 填 `uint16`（`vm.last_steps` 截断到 65535））。响应总长 ≤ `4 + 200 = 204B` ≤ 512B。

### 1.4 Bridge 消息（UART0，PC `ADDR_HOST` ↔ ESP32 `ADDR_ESP32`）

- `BR_PING (0x40)`（空或任意短 payload）→ 回 `BR_PONG (0x41)` payload 12B `'<BBHII'`？精确用 `struct.pack('<IIII', bridge_ver=1, baud_current, esp_free_heap, fs_free_bytes)` 16B（`'<IIII'`）。ESP32 默认 UART0 波特率 **115200 8N1**，收到 `BR_PING` 即可回 `BR_PONG`。
- `BR_SET_BAUD (0x42)`：payload 4B `'<I'`（目标波特率，支持 `921600` 或 `115200`）→ 先回 `MSG_ACK`（flush 50ms），随后 ESP32 调用 `uart_set_baudrate(UART_NUM_0, baud)`。PC 端发送后关闭串口、延时 0.2s、以新波特率重新打开并发 `BR_PING` 验证；失败则回退 115200 重试。
- `BR_FILE_BEGIN (0x43)`：payload `[file_id u32][total_size u32][sha256 32B][name_bytes UTF-8 仅 ASCII 字母数字下划线点，≤32B]`（总 payload ≤ 44B）。ESP32 在 LittleFS（或 SPIFFS）打开临时文件 `/files/tmp_<file_id>`，回 `MSG_ACK`。
- `BR_FILE_CHUNK (0x44)`：payload `[file_id u32][offset u32][data ≤ 480B]`（总 ≤ 488B ≤ 512B），ESP32 顺序追加写入临时文件（校验 `offset == 当前写入位置`），回 `MSG_ACK`（`ack_seq` 使用帧 `seq` 配对；注意 ACK payload 是 4B `ack_type, ack_seq, status`，请求方用**帧头 `seq`** 匹配响应）。**所有 `MSG_ACK` 的帧头 `seq` 直接回显请求帧的 `seq`**，PC 按 `(type, seq)` 匹配即可，4B payload 里再带状态即可。冻结规则：**ACK/NACK 帧头 `seq` == 请求帧 `seq`**。
- `BR_FILE_END (0x45)`：payload 4B `[file_id u32]` → ESP32 关闭临时文件，计算全文件 SHA-256 并与 `BEGIN` 声明值比对、长度一致后重命名（rename）为 `/files/f_<file_id>.bin` 并记录索引（可在 RAM 表维护本次上电的 file_id→路径映射，掉电重扫 `/files` 目录恢复；持久化描述文件可选）。成功回 `MSG_ACK`（`ST_OK`），校验失败回 `ST_ERR_BAD_CRC`。
- `BR_FLASH_STM32 (0x46)`：payload 8B `'<IBBH'`（`file_id u32, node u8`（`1`=STM32-A 走 UART1/BOOT0_A，`2`=STM32-B 走 UART2/BOOT0_B）`, opts u8`（bit0=`skip_boot_check`：只测烧录时序不等应用心跳）`, reserved u16`）→ 立即回 `MSG_ACK`（已开始异步执行或同步阻塞执行并在完成后发结果——**用同步执行简单可靠**：ESP32 收到该命令后在处理任务中同步执行烧录流程（最长 ~60s），期间通过 `BR_FLASH_PROGRESS` 主动上报进度帧；PC 端给此命令设置长读超时（默认 120s）持续读帧直到收到 `BR_FLASH_RESULT`）。
  - 烧录流程与计时（用 `esp_timer_get_time()/1000` 毫秒计时）：
    1. 校验 `file_id` 对应 LittleFS 文件存在、大小 ≤ `APP_MAX_BYTES`（60KB）；
    2. `t0`：配置该路 UART 为 **115200 8E1**（`UART_PARITY_EVEN`），`BOOT0` 推挽置高（1），`NRST` 开漏拉低 5ms → 释放 `NRST` → 等 10ms → 发 `0x7F` 等 `0x79`（单次超时 500ms，最多重试 5 次；重试时重新脉冲 `NRST`）；记录 `sync_ms`；
    3. 白名单命令握手：`GVR (0x01)` 检查 RDP 未保护，`GET (0x00)` 读取支持命令列表，`GID (0x02)` 读取 PID 必须等于 `0x0410`（否则中止并报状态码，不擦除！）；根据 `GET` 列表选擦除命令（优先 `0x44` 扩展擦除（2 字节页号 BE + XOR 校验），否则 `0x43` 经典擦除（1 字节页数-1 + 页号列表 + XOR 校验））；**只擦除页号 `0 .. min(APP_LAST_PAGE, ceil(app_size/1024)-1)`（绝不擦 ≥60 的脚本槽页）**，记录 `erase_ms`；
    4. 写入 `0x31`（绝对地址 `0x08000000 + offset`，每块 256B 且 4B 对齐，尾部补 `0xFF`，`N-1` + 数据 + XOR 全字节校验，每块等 `0x79` ACK，写超时 2s），记录 `write_ms`；
    5. 校验：用 `0x11` Read Memory 全量或抽样（完整回读前 min(size, 8192) 字节 + 尾部 256B，或全量回读 25KB 在 115200 下也仅 ~2.5s，建议**全量回读并逐字节比对**确保可靠）校验写入正确，记录 `verify_ms`；
    6. 切换 UART 回应用波特率 **460800 8N1**（先排空），`BOOT0` 推挽置低（0），`NRST` 开漏脉冲复位（拉低 5ms 释放），`t_boot` 开始监听该 UART 收到 `MSG_PONG`（`APP_HELLO` 主动帧或响应帧）或合法 `MSG_TELEMETRY` 最长 10 秒（若 `skip_boot_check` 则跳过此步并视为烧录阶段成功），记录 `boot_check_ms`；
    7. 若烧录+校验+启动检查全部成功：若 `opts` 允许保存 golden（默认 bit1 `0x2` 为“更新 confirmed golden”，测试纯计时对照组可关），把该文件原子复制/重命名更新到 `/files/confirmed_<node>.bin`；
       若失败且存在旧的 `/files/confirmed_<node>.bin`（且与本次刷的不是同一个已知坏文件）：自动把 UART 重新进 ROM ISP 并将旧 `confirmed_<node>.bin` 重刷一遍恢复，置 `rollback_done=1` 并计入 `total_ms`；
    8. 发送 `BR_FLASH_RESULT (0x49)`：payload 为 `BR_FLASH_RESULT_FMT`（32B `BrFlashResult` 结构，`status=0` 成功、`rollback_done` 表示是否执行了回滚重刷、`stage_done` 最后完成的阶段 `BR_STAGE_*`）。ESP32 完成烧录任务后保持应用 UART 正常转发（保证 PC 后续测试命令立即能用）。

## 2. SLIR 文本语法与 JSON AST 规约

### 2.1 文本 SLIR

- 语句以换行或英文分号 `;` 分隔；支持 `#` 或 `//` 行注释；标识符 `[A-Za-z_][A-Za-z0-9_]*`；关键字：`task, period, ms, var, set, write, emit, if, then, else, end, repeat, times, wait, stop, and, or, not`。
- 结构：
  ```
  task <name_ident>                 # 首行必须
  period <ms_int> ms                # 可选，默认 50；编译参数 period_ms 非 None 时覆盖
  var <ident> = <const_int_or_dec>  # 可选，最多 8 个变量，初始化器仅常量算术表达式（编译期算成 int32）
  <stmt>...
  ```
- `<stmt>`：
  - `set <ident> = <expr>`（变量必须已用 `var` 声明）
  - `write <cap> ( <expr> )`，`<cap>` ∈ `servo1 | servo2 | led_on | led_blink | alarm` → 编译为 `<expr>` 后接 `WR cap_id`（映射：`servo1`→`WR 0`，`servo2`→`WR 1`，`led_on`→`WR 2`，`led_blink`→`WR 3`，`alarm`→`WR 4`）
  - `set_tilt_warn ( <expr> )` → 编译为 `PUSH 1` + `WR 6`（param_id=1），然后 `<expr>` + `WR 7`（param_value）（共 2 次 WR，每步栈高度回到 0）
  - `emit <int_const>`（整数 `0..63`）→ 编译为 `EMIT <event_id>`（opcode `0x41` + uvarint `event_id`；需要 `caps_write` bit 8）
  - `if <expr> then <stmt_list> [else <stmt_list>] end`（编译：条件 `<expr>` 后 `JZ else_label`，then 块后 `JMP end_label`，`else_label` 处放 else 块，`end_label` 后接后续语句。允许跳转到块末尾下一条指令边界或 `main_len`）
  - `repeat <N> times <stmt_list> end`（`N` 为整数字面量 `1..16`，嵌套深度 ≤3；编译前在 AST 层面**静态展开 N 份** `<stmt_list>`，同时校验展开后 AST 语句总数 ≤ 1200 且最终字节码 ≤ `PKG_MAX_BODY`（768B），超出则报错 `CODE_TOO_LARGE` 提示减少循环次数）
  - `wait <ms_int> ms`（`20 <= N <= 5000`）→ 编译为 `YIELD <ms>`（`0x33` + uvarint ms）
  - `stop` → 编译为 `STOP`（`0x3E`）
- 表达式（产生 int32 压栈）：
  - 整数字面量 `INT`（int32 范围）；**小数字面量 `DEC`**（形如 `12.5`、`-0.05`、最多 2 位小数）：**精确按十进制字符串乘 100**（`12.5` → `1250`，`0.05` → `5`），与角度 `cdeg` 单位（0.01°）严格一致。整数 `90` 是 90，而 `90.0` 是 9000 —— 为免混淆，提示词与文档统一规定：**写角度一律带小数点（`90.0` 表示 90 度，`15.5` 表示 15.5 度），读角度返回的 `pitch()/roll()` 也是百分度（12.34° 读作 1234）**，因此 `if pitch() > 15.0` 比较的是 `1234 > 1500`，物理意义完全一致！测试与 oracle 也遵守同一规则。
  - 变量 `<ident>` → `LD idx`；传感器无参函数：`pitch()`→`LD_IN 0`、`roll()`→`LD_IN 1`、`acc()`→`LD_IN 2`、`gyro()`→`LD_IN 3`、`lux()`→`LD_IN 4`、`uptime_ms()`（或别名 `uptime()`）→`LD_IN 5`。
  - 标志无参函数（压入 0 或 1）：`btn0()`→`LD_FLAG 0`、`btn1()`→`LD_FLAG 1`、`mpu_ok()`→`LD_FLAG 2`、`mpu_stale()`→`LD_FLAG 3`、`lux_ok()`→`LD_FLAG 4`。
  - 二元运算符（优先级从低到高）：`or` < `and` < 比较（`<, <=, >, >=, ==, !=`） < 加减（`+, -`） < 乘除模（`*, /, %`）；一元 `not`（逻辑非：值为 0 得 1 否则得 0）与一元 `-`（负号）优先级最高（作用于 primary 之前）。比较/逻辑结果均为 `0` 或 `1`。
- 末尾补 `HALT`：若 `main` 最后一条已发射指令不是 `HALT`/`STOP` 则追加 `HALT`（`0x3F`）。任何语句结束后栈高度必须回到 0（编译器保证）。

### 2.2 JSON AST 形式（与文本共享同一个语义后端）

```json
{
  "task": "tilt_guard",
  "period_ms": 50,
  "vars": [{"name": "counter", "init": 0}],
  "body": [
    {"op": "set", "var": "counter", "expr": {"bin": "+", "l": {"var": "counter"}, "r": {"num": 1}}},
    {"op": "write", "cap": "servo1", "expr": {"num": 90.0}},
    {"op": "if", "cond": {"bin": ">", "l": {"call": "pitch"}, "r": {"num": 15.0}},
     "then": [{"op": "write", "cap": "led_on", "expr": {"num": 1}}], "else": []},
    {"op": "repeat", "times": 4, "body": [{"op": "wait", "ms": 100}]},
    {"op": "wait", "ms": 500},
    {"op": "emit", "event": 3},
    {"op": "set_tilt_warn", "expr": {"num": 20.0}},
    {"op": "stop"}
  ]
}
```
表达式 JSON 节点仅允许：`{"num": <int 或最多2位小数的 float>}`、`{"var": "<name>"}`、`{"call": "pitch|roll|acc|gyro|lux|uptime_ms|btn0|btn1|mpu_ok|mpu_stale|lux_ok"}`、`{"bin": "<运算符字符串>", "l": {...}, "r": {...}}`、`{"un": "-"|"not", "e": {...}}`。任何未知 `op`、多余键（若 Schema `additionalProperties:false`）一律拒绝。

## 3. 编译产物、能力与有界计算

- `CompiledPackage`（Python dataclass，`compiler.api` 导出）字段：
  - `body: bytes`、`pkg: bytes`（完整签名包 `64B header + body + 32B HMAC`）、`header: dict`（含 `monotonic_seq, parent_seq, abi_version, target_node, period_code, period_ms, caps_read, caps_write, body_len, max_steps_per_tick, body_crc32, template_id` 等）
  - `ast: dict`（规范化的 AST JSON）、`slir_text: str`（可再编译的文本 SLIR）、`summary_zh: str`（人类可读中文规则摘要）
  - `code_bytes_len: int`（即 `body_len`）、`w_max_steps: int`（静态最坏单段步数）、`max_stack: int`
- 能力推导：编译器扫描最终字节码的 `LD_IN field` → 在 `caps_read` 置 `1 << field`；`LD_FLAG bit` → 置 `1 << (16+bit)`；`WR cap` → 在 `caps_write` 置 `1 << cap`；`EMIT` → 置 `caps_write` bit 8。包签名前把这些位图写进 `PkgHeader`。外部加载器再检查 `pkg.caps ⊆ host_granted_ceiling`。
- `monotonic_seq` 与 HMAC：由上层（`pipeline` / `registry` 或 `compile_slir` 显式传参）提供；HMAC 计算覆盖 `PkgHeader`（含 flags、seq 等 64B）和 `body`；测试默认密钥为 `DEFAULT_DEV_HMAC_KEY_HEX`（Python `bytes.fromhex`）。

## 4. SLIR 执行模型（与 C `safevm.c` 严格一致）

1. `body` 内 `init` 段由 `safevm_init_vars` 在激活时执行一次（线性给 `vars` 赋初值），之后 `pc=0, sp=0, wake_ms=0, stopped=0`。
2. 宿主每个控制周期（`period_ms`）调用前，准备候选缓冲 `cand = cur_out`（拷贝上一拍已确认输出，保持状态连续！），并将 `cand.param_id = PARAM_NONE`。
3. 调 `ret = safevm_run_tick(vm, &in, &cand, now_ms)`：
   - 若 `vm->stopped == 1` → 返回 `SVM_RET_DONE (3)`，`out` 不改。
   - 若 `vm->wake_ms != 0`：若 `(int32_t)(now_ms - vm->wake_ms) < 0` → 返回 `SVM_RET_WAITING (2)`，`out` 不改；否则 `vm->wake_ms = 0`，从 `vm->pc` 继续执行。
   - 顺序执行 `main` 段：每条非挂起指令计 `steps++`（含 PUSH/LD/ST/ALU/JZ/JMP/WR/EMIT/HALT/STOP 全部指令；`YIELD` 本身计 1 步）；若 `steps > vm->max_steps` → 故障 `SVM_ERR_STEP_BUDGET`。
   - `HALT`：正常结束本拍（`vm->pc=0`），返回 `SVM_RET_OK`。
   - 到达 `main` 末尾（fall-off，`pc >= main_len`）：正常结束本拍（`vm->pc=0`），返回 `SVM_RET_OK`。
   - `STOP`：设 `vm->stopped=1, vm->pc=0`，返回 `SVM_RET_DONE`。
   - `YIELD ms`：设 `vm->wake_ms = now_ms + ms`、`vm->pc = 下一条指令地址`、`vm->sp = 0`，返回 `SVM_RET_YIELDED`。因此顺序动作序列自然循环（末尾无 `stop` 时完成一轮后下一拍从 `pc=0` 再跑一轮；末尾有 `stop` 时跑一遍后永久保持最终输出）。
   - 故障返回（`ret >= 100`）：`vm->pc=0, vm->sp=0, vm->wake_ms=0` 并返回对应 `SVM_ERR_*`（保留 `last_steps=steps`）。
4. **Safety Kernel 每拍必跑（铁律）**：无论 VM 返回 `OK / YIELDED / WAITING / DONE` 还是故障 `>=100`，宿主都调用 `safety_apply`；若发生 VM 故障，丢弃本拍 VM 对候选输出的改动（用故障前 `cur_out` 作为 `cand` 基础再跑 `safety_apply`），保证物理输出始终安全。未确认试运行页发生首个 `ret >= 100` 立即自动回滚到上一已确认页。

## 5. Safety Kernel 精确算法（C `safety.c` 与 Python 参考实现必须逐字节一致）

宿主持久状态 `SafetyState`：
- `last_servo1_cdeg`（初始 `SAFETY_SERVO_HOME_CDEG=9000`）、`last_servo2_cdeg`（初始 9000）
- `last_event_ms`（初始 0）、`tilt_warn_cdeg`（初始 2000，即 20°，主程序可读此值作为自身白名单阈值参数）
- `reject_events`（被内核修改过的拍计数，初始 0）、`override_active`（当前是否处于急停/传感器失联强制态，0/1）

每拍调用 `safety_apply(in, out, now_ms, period_ms, st, &modified)`，其中 `out` 进入前为 VM 写过的候选缓冲：
```text
orig = *out（按字段逐个比较，不用 memcmp 比较含 padding 结构体）
p_ms = clamp(period_ms, 1, 1000)
max_step = max(1, (SAFETY_SLEW_MAX_CDEG_PER_20MS * p_ms) / 20)   # 300 * p_ms / 20

# 先做非运动字段的通用包络夹紧
out->led_on_mask   = out->led_on_mask   & 0x0Fu
out->led_blink_mask = out->led_blink_mask & 0x0Fu
out->alarm_level   = clamp_i32(out->alarm_level, 0, 3)

estop   = (in->flags & IN_FLAG_BTN1) != 0
stale   = (in->flags & IN_FLAG_MPU_STALE) != 0
mpu_bad = (in->flags & IN_FLAG_MPU_OK) == 0

clamp_slew(v, last):
    v = clamp_i32(v, SAFETY_SERVO_MIN_CDEG, SAFETY_SERVO_MAX_CDEG)
    v = clamp_i32(v, last - max_step, last + max_step)
    return clamp_i32(v, SAFETY_SERVO_MIN_CDEG, SAFETY_SERVO_MAX_CDEG)

if estop or stale or mpu_bad:
    st->override_active = 1
    out->servo1_cdeg = clamp_slew(SAFETY_SERVO_HOME_CDEG, st->last_servo1_cdeg)
    out->servo2_cdeg = clamp_slew(SAFETY_SERVO_HOME_CDEG, st->last_servo2_cdeg)
    out->alarm_level = max_i32(out->alarm_level, 2)
    out->led_blink_mask |= 0x02
    if estop:
        out->alarm_level = 3
        out->led_blink_mask = 0x0Fu
    # 急停/失联期间忽略任何参数修改请求
else:
    st->override_active = 0
    out->servo1_cdeg = clamp_slew(out->servo1_cdeg, st->last_servo1_cdeg)
    out->servo2_cdeg = clamp_slew(out->servo2_cdeg, st->last_servo2_cdeg)
    if out->param_id == PARAM_TILT_WARN_CDEG:  # = 1
        st->tilt_warn_cdeg = (uint32_t)clamp_i32(out->param_value, SAFETY_PARAM_MIN_CDEG, SAFETY_PARAM_MAX_CDEG)

# 非零事件码冷却（防脚本高频刷事件）
if out->event_code != 0:
    if (uint32_t)(now_ms - st->last_event_ms) < (uint32_t)SAFETY_COOLDOWN_MS:
        out->event_code = 0
    else:
        st->last_event_ms = now_ms

st->last_servo1_cdeg = out->servo1_cdeg
st->last_servo2_cdeg = out->servo2_cdeg

modified = (任一字节字段与原 orig 不相等) ? 1 : 0
*st_mod = modified
if modified: st->reject_events += 1
```
注意：初始时 `st->last_event_ms = 0`，首次 `now_ms` 若小于 500ms 可能抑制非零事件——为让测试与启动确定性一致，`SafetyState` 初始化时将 `last_event_ms` 设为 `0xFFFFFFFFu - 1000000u`（使 `(uint32_t)(now_ms - last_event_ms)` 在启动初期就大于 500ms，第一次事件立即可发）。

## 6. L0/L1 C 注入基线的同基准执行契约（保证公平对照）

为让 L0/L1（完整 C / C 模板注入点编译烧录）与 L3（SafeVM 字节码）在**同一物理链路、同一 Test Oracle、同一 Safety Kernel**下公平对照，STM32 固件支持两种执行模式：
- `MSG_SET_EXEC_MODE (0x35)`：payload 1B `[mode u8]`（`0` = SafeVM 模式（默认），`1` = C `user_hook` 模式），响应 `MSG_ACK`。
- 当处于 mode=1 时：控制周期不调用 SafeVM，而是调用 C 函数 `void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)`；`MSG_TEST_RUN` 的批量测试也改为调用 `user_hook_tick`（每次 `MSG_SET_EXEC_MODE(1)` 或开始新任务前由固件调用 `void user_hook_reset(void)` 重置其静态变量）。
- `user_hook` 的头文件固定为 `trustlogic/stm32/app/user_hook.h`：
  `void user_hook_reset(void); void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms);`
  默认实现（`stm32/app/user_hook_default.c`）将舵机回 `9000`、LED 清零。
- L0（自由 C）由 LLM 生成实现上述两个函数的完整 `user_hook.c`（可带文件作用域 static 变量）；L1（模板注入点）由框架拼接模板提供的函数框架，仅把 LLM 片段放进 `user_hook_tick` 内的 `/* USER_LOGIC_BEGIN */ ... /* USER_LOGIC_END */` 之间。
- `stm32` 工程 CMake 支持：`libtrustlogic_core.a`（除 `user_hook` 实现外的全部固件对象静态库）与脚本 `trustlogic/stm32/link_user_hook.py`：命令行 `python link_user_hook.py --hook-c <path_to_user_hook.c> --out-bin <out.bin> [--node 1]`，复用已编译的静态库、启动对象和链接脚本在 **1–3 秒内** 链接出一个新的完整 App `.bin`（链接在 `0x08000000`），供 L0/L1 批量实验经 ESP32 AN3155 烧录执行。也支持完整 `cmake --build` 重编整个工程作为兜底。
