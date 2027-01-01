# TrustLogic ESP32-S3 网关固件（bridge_fw）

> 目标芯片：**ESP32-S3 N16R8**（16 MB Flash，8 MB PSRAM 但本固件**不使用** PSRAM）
> 工具链：**ESP-IDF v6.0.3**（xtensa-esp-elf-gcc 15.2.0）
> 角色：PC 只通过**一根 Type-C 串口**接 ESP32；ESP32 负责帧路由、可信文件下发与
> STM32-A/B 的 AN3155 烧录。**本目录的所有脚本都不会烧录 ESP32，也不会打开 COM 口。**

---

## 1. 构建

```bat
REM 在本机已验证有效（自动 source export.bat、关闭 ccache）
trustlogic\esp32\build_bridge.bat

REM 需要彻底重配时：
trustlogic\esp32\build_bridge.bat clean
```

脚本只执行 `idf.py set-target esp32s3`（仅首次）与 `idf.py build`，**从不执行
`idf.py flash` / esptool / OpenOCD**。产物：

```
bridge_fw/build/trustlogic_bridge.bin     (app，写入 ota_0 @0x20000)
bridge_fw/build/bootloader/bootloader.bin
bridge_fw/build/partition_table/partition-table.bin
```

静态审计 + 主机侧交叉验证（都不依赖硬件、不碰串口）：

```bat
python trustlogic\esp32\selfcheck_static.py                     REM 19 项静态/产物断言
python trustlogic\esp32\selfcheck_static.py --write-metrics     REM 同上 + 写 metrics JSON
python trustlogic\esp32\host_test\run_host_tests.py             REM 用 MinGW gcc 编译真实 frame codec，
                                                                REM 与 Python 参考实现逐字节比对
```

`host_test/` 用 `shim/` 里 5 个极小桩头文件（FreeRTOS mutex、`uart_write_bytes`、
`ESP_LOG*`）把**真实的** `bridge_proto.c` + 共享 `cobs.c`/`crc16.c` 编到 PC 上跑：
10 组用例（payload 0/4/64/204/254/255/484/512 B、含 0x00/0xFF 段）的线上字节与
`trustlogic/wire/frame.py` 的 `encode_frame()` **逐字节一致**，并验证
ACK 4 字节布局、单字节被篡改的帧被 CRC 拒绝。

引脚唯一来源是 `trustlogic/config/board_pins.json`；改动后重新生成头文件：

```bat
python trustlogic\esp32\gen_pins_header.py
```

### 1.1 给负责烧录的人（root）——本模块不执行

构建已完成，烧录命令由 IDF 在成功时打印（**ESP32-S3 bootloader 在 0x0**）：

```bat
cd /d trustlogic\esp32\bridge_fw
python -m esptool --chip esp32s3 -b 460800 --before default-reset --after hard-reset ^
  write-flash --flash-mode dio --flash-size 16MB --flash-freq 80m ^
  0x0     build\bootloader\bootloader.bin ^
  0x8000  build\partition_table\partition-table.bin ^
  0x10000 build\ota_data_initial.bin ^
  0x20000 build\trustlogic_bridge.bin
```

首次启动会格式化 8 MB 的 `storage` SPIFFS 分区（几秒），期间 PC 端应先只发
`BR_PING` 握手、等 `BR_PONG` 正常后再上传文件。

## 2. Flash 布局（`partitions.csv`，16 MB）

| Name | Type | Offset | Size | 用途 |
|---|---|---|---|---|
| nvs | data/nvs | 0x009000 | 0x006000 | 预留（当前未使用） |
| phy_init | data/phy | 0x00F000 | 0x001000 | RF 校准 |
| ota_data | data/ota | 0x010000 | 0x002000 | 为 ESP32 自身 OTA 预留 |
| ota_0 | app/ota_0 | 0x020000 | **0x400000 (4 MB)** | 当前运行的 app |
| ota_1 | app/ota_1 | 0x420000 | **0x400000 (4 MB)** | 为 ESP32 自身 OTA 预留 |
| storage | data/spiffs | 0x820000 | 0x7E0000 | SPIFFS，挂载到 `/files` |

结束地址 `0x820000 + 0x7E0000 = 0x1000000`，正好 16 MB。SPIFFS 用 ESP-IDF 内置
`esp_spiffs`（不引入外部 LittleFS 组件，避免离线拉包失败）；文件替换策略是
**先写临时文件 → fflush/fsync/fclose → remove 旧文件 → rename** 原子替换。

## 3. UART 与引脚

| 链路 | UART | TX | RX | 应用态 | ISP 态 |
|---|---|---|---|---|---|
| PC（Type-C/CH343） | UART0 | GPIO43 | GPIO44 | 115200 8N1，可协商 921600 | — |
| STM32-A | UART1 | GPIO17 | GPIO18 | 460800 8N1 | 115200 **8E1** |
| STM32-B | UART2 | GPIO12 | GPIO13 | 460800 8N1 | 115200 **8E1** |

BOOT0：A=GPIO8，B=GPIO10（推挽输出）；NRST：A=GPIO9，B=GPIO11（开漏输出+内部上拉）。
I2S：INMP441 WS=4/SCK=5/DIN=6，MAX98357A DOUT=7/BCLK=15/LRCK=16（默认**不启动**）。

UART0 的 RX 环形缓冲 16 KB（`uart_driver_install(UART_NUM_0, 16384, 0, ...)`）；
UART1/2 各 4 KB。所有 `uart_write_bytes` 都经过 `bridge_proto.c` 的**每口互斥锁**，
保证多任务写同一 UART 时二进制帧不会交错。

**日志抑制**：启动阶段保留 `ESP_LOG` 文本；收到 PC 发来的**第一个合法帧**后立即
`esp_log_level_set("*", ESP_LOG_NONE)`，UART0 上只剩二进制帧。诊断信息同时写入
32 条固定长度的 RAM 环形缓冲，可用 `BR_GET_LOG` 读出（PC 解析器另有 magic+CRC
过滤，"双保险"）。

## 4. 帧格式（与 `runtime_c/proto` 共享实现）

```
内层帧：54 4C 01 | src | dst | type | seq(2,LE) | len(2,LE) | payload(len) | crc16(2,LE)
线上：  COBS(内层帧) + 0x00
```
COBS/CRC16 直接编译 `runtime_c/proto/cobs.c` 与 `crc16.c`（CMake 引用，未复制、
未修改）。payload ≤ 512 B，内层帧 ≤ 524 B。

路由（严格按 `spec/wire_and_semantics.md` §1）：

- UART0 收到：`dst==1` 本地处理；`dst==2/3` 原样转发到 UART1/UART2；`dst==255` 两路都发。
- UART1/2 收到：**始终**原样转发一份到 UART0；`dst==1` 时本地记录（烧录后心跳判定）。

## 5. Bridge 命令（`dst = ADDR_ESP32 = 1`）

| type | 名称 | payload | 响应 |
|---|---|---|---|
| 0x40 | BR_PING | 空/任意 | `BR_PONG` 16B `'<IIII'`：bridge_ver, 当前波特率, free_heap, fs_free |
| 0x42 | BR_SET_BAUD | u32（921600 或 115200） | `MSG_ACK`（旧波特率）→ 60 ms 后切换 |
| 0x43 | BR_FILE_BEGIN | u32 file_id, u32 total, sha256 32B, name | `MSG_ACK` |
| 0x44 | BR_FILE_CHUNK | u32 file_id, u32 offset, data ≤480 | `MSG_ACK`（offset 必须连续） |
| 0x45 | BR_FILE_END | u32 file_id | `MSG_ACK`；SHA/长度不符回 `MSG_NACK ST_ERR_BAD_CRC` |
| 0x46 | BR_FLASH_STM32 | `'<IBBH'` file_id, node(1/2), opts, reserved | 先 `MSG_ACK`，再 `BR_FLASH_PROGRESS`…`BR_FLASH_RESULT` |
| 0x47 | BR_GET_STATUS | 空 | 32B：uptime, host_frames, A/B 转发数, errs, heap, fs_free, last_flash_status |
| 0x4A | BR_SET_APP_BAUD | u32 | `MSG_ACK`，同时改 UART1/2 应用态波特率 |
| 0x4B | **BR_AUDIO_CTRL** | `[cmd u8, param u8]` | `MSG_ACK` |
| 0x4C | **BR_GET_LOG** | `[start u8, count u8]` | 同 type，payload `[total,start,count]` + `[len,text]...` |

`MSG_ACK`/`MSG_NACK` payload 固定 4 B：`[ack_type, ack_seq lo, ack_seq hi, status]`，
**帧头 seq 回显请求 seq**（冻结规则）。

ESP32 主动发出：`BR_FLASH_PROGRESS (0x48)` 8B `<BBBBI`（stage, pct, node, rsv,
elapsed_ms）、`BR_FLASH_RESULT (0x49)` 直接是 `safevm_abi.h` 的 **`BrFlashResult` 32 B
packed 结构**（`status, stage_done, node, rollback_done, sync_ms, erase_ms, write_ms,
verify_ms, boot_check_ms, total_ms, reserved`，`reserved=0`）。

### 5.1 上传约定

1. `BR_FILE_BEGIN` 打开 `/files/tmp_<file_id>`，并记录声明长度与 SHA-256；
2. `BR_FILE_CHUNK` 必须 **offset==已写字节数** 顺序追加（乱序即整体作废，需重传）；
3. `BR_FILE_END` 关闭临时文件，**重新读盘计算 SHA-256** 并与声明值比对，长度一致才
   `rename` 成 `/files/f_<file_id>.bin`。

### 5.2 BR_FLASH_STM32 的 opts

| bit | 含义 |
|---|---|
| 0x1 | `skip_boot_check`：跳过复位后的应用心跳等待（只测烧录时序） |
| 0x2 | 强制更新 golden：成功后把本次镜像原子复制为 `/files/confirmed_<node>.bin` |
| 0x4 | 跳过"像不像 STM32 向量表"的防砖校验（默认开启该校验） |

- 正常模式（未设 bit0）**默认更新 golden**（`allow_golden = bit1 || !bit0`）。
- 任一阶段失败且存在旧的 `/files/confirmed_<node>.bin` → 自动重新进 ROM ISP 把旧
  镜像刷回，`rollback_done=1`，`total_ms` 含回滚耗时。
- 状态码（`BrFlashResult.status`，0=成功）：`1 ARG, 2 UART, 3 SYNC, 4 GET, 5 PID,
  6 READ_PROTECTED, 7 ERASE, 8 WRITE, 9 VERIFY, 10 BOOT_CHECK, 11 NACK, 12 TIMEOUT,
  13 FORBIDDEN, 14 SIZE, 15 ROLLBACK`。

## 6. AN3155 烧录器的安全防护

1. **命令白名单硬编码**：全工程只有 `an3155_send_cmd()` 一个函数能发出命令字节，
   函数第一段就是 `switch(cmd)` 白名单（`0x00/0x01/0x02/0x11/0x21/0x31/0x43/0x44`），
   `default: return AN_ERR_FORBIDDEN;`。白名单之外没有任何命令路径。
2. **没有任何解保护/读保护操作**：`an3155.c/h` 中不存在相关 opcode 字面量；源码注释
   只写策略声明（"RDP/protection commands are permanently forbidden"）。静态审计
   `selfcheck_static.py` 会对整个模块做禁用字面量扫描，并断言"整个模块只有 1 处
   `uart_write_bytes`、且就在 `an_write()` 里"。
3. **擦除范围钳制**：页数 = `ceil(size/1024)`，`last_page = min(59, pages-1)`，
   `an_cmd_erase()` 里再判一次 `first/last > APP_LAST_PAGE → AN_ERR_FORBIDDEN`。
   **页 60–63 是 STM32 脚本槽区，任何路径都擦不到。** 每批 ≤32 页。
4. **擦写前预检**：`GET` 读命令位图（决定用 `0x44` 扩展擦除还是 `0x43` 经典擦除，
   二者都用 XOR 校验）→ `GVR` 读版本（仅记录）→ `GID` 读 PID **必须等于 `0x0410`**
   → `READ_MEMORY 0x11` 读 `0x08000000` 4 字节探测读保护。PID 不符或读保护命中，
   **立即中止且不执行任何擦写**（直接返回，不做任何"修复/解锁"）。
5. **写后全量回读比对**：`0x31` 写（≤256 B/块、4 字节对齐、尾部补 `0xFF`、
   `N-1`+数据+XOR 校验），再用 `0x11` **全量回读逐字节比对**；不一致即 `VERIFY` 失败。
6. **启动检查**：恢复 460800 8N1、BOOT0=0、脉冲 NRST，在 10 s 内等待 COBS 解码后
   CRC 正确的 `MSG_PONG (0x02)` 或 `MSG_TELEMETRY (0x10)`；期间 ESP32 每 500 ms 以
   `src=ADDR_ESP32` 发 `MSG_PING` 主动询问。记录 `boot_check_ms`。
7. **失败自动回滚**：见 §5.2。
8. **URL 之外的兜底**：烧录全程持有该链路 UART 的互斥锁（路由任务让出串口），
   任何退出路径都调用 `an3155_restore_app_mode()`（460800 8N1、BOOT0=0、NRST 释放），
   不会把 STM32 留在 ISP 模式。

## 7. 音频模块（无麦/备案支撑）

默认**不启动**任何 I2S 通道（无模块时不会刷错误日志），由 `BR_AUDIO_CTRL (0x4B)` 控制：

| cmd | 动作 |
|---|---|
| 0 | 停止采麦（任务退出、通道 disable） |
| 1 | 开始采麦：I2S_NUM_0 RX ← INMP441，16 kHz，32 bit slot 右移 14 bit 取 16 bit，满 480 B 发一帧 |
| 2 | 开始播放：I2S_NUM_1 TX → MAX98357A，16 kHz 16 bit 单声道 |
| 3 | 停止播放并关闭通道 |
| 4 | **loopback**（param=0 关）：把下行 `0x51` PCM 包原样当作上行 `0x50` 回传 |

帧格式（本固件追加的保留 type，不改冻结编号）：

- 上行 `0x50`（ESP32→PC）：`[sample_rate u16 LE][frame_idx u16 LE][pcm ≤480]`
- 下行 `0x51`（PC→ESP32）：同上

`cmd=4` 的 loopback 用于**当前没有麦克风模块**时验证"音频帧协议封装/转发通道"。
详见 `../voice_fw/README_XIAOZHI_ADAPT.md`（小智 `xiaozhi-esp32` 适配备忘）。

## 8. 明确未做的事

- 未运行 `idf.py flash` / esptool / OpenOCD，**未打开任何 COM 口**（烧录由 root 负责）。
- 未修改 `runtime_c/`、`stm32/`、`compiler/`、`cloud/`、`spec/`、`config/` 任何文件；
  `runtime_c/proto/{cobs.c,crc16.c}` 仅通过 CMake 引用编译。
- 未使用 mbedTLS（改用自带 `sha256_mini.c`），避免 IDF v6 的 mbedTLS API 变动风险；
  启动时用 NIST 向量做一次自检并写进诊断环。
