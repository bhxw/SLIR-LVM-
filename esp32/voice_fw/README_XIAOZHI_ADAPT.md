# 小智 `78/xiaozhi-esp32` 适配备忘（voice_fw 备案路径）

> 本文件是**技术备案**，不构成本期交付的编译依赖。本期只交付
> `bridge_fw`（可信下发 + AN3155 烧录网关）并保证其交叉编译通过；
> 语音功能用 `bridge_fw/main/i2s_audio.c` 的独立实现支撑，**不强依赖小智全家桶**。
>
> 记录目的：如果后续决定把"可信链路"挂到小智固件里做端侧语音实验，这里是
> 已核实的板型/引脚/协议事实与接入步骤，避免重新踩坑。

## 1. 上游事实（已核对）

| 项 | 值 | 来源 |
|---|---|---|
| 仓库 | `78/xiaozhi-esp32`（约 3.5 万 ★，MIT） | 上游仓库 |
| 固件要求 | ESP-IDF **≥ 6.0.1**；本机 **v6.0.3** 满足 | 上游 README |
| 板型目录 | `main/boards/bread-compact-wifi/`（面包板 DIY 方案） | 上游板型配置 |
| 适用基线 | 固件 **v2.6.0**（commit `4de00aed…`）的文档与代码 | [docs.xiaozhi.me WebSocket 参考](https://docs.xiaozhi.me/en/reference/websocket.html) |
| 协议文档 | `docs/websocket.md`、`docs/websocket_zh.md` | [78/xiaozhi-esp32 docs/websocket.md](https://github.com/78/xiaozhi-esp32/blob/94d1c33b3343b07957c692d110f57c8b637503d1/docs/websocket.md) |

## 2. `bread-compact-wifi` 引脚（与 `config/board_pins.json` 完全一致）

官方面包板方案使用**分离的输入/输出 I2S**（不是共用 BCLK/WS 的接法）：

| 模块 | 信号 | ESP32-S3 GPIO | 备注 |
|---|---|---|---|
| INMP441 麦克风 | WS | **GPIO4** | 3V3 供电，L/R 接 GND（左声道） |
| INMP441 麦克风 | SCK | **GPIO5** | |
| INMP441 麦克风 | SD (DIN) | **GPIO6** | |
| MAX98357A 功放 | DIN (DOUT) | **GPIO7** | 5V 供电，SD 使能拉高 |
| MAX98357A 功放 | BCLK | **GPIO15** | |
| MAX98357A 功放 | LRC (LRCK/WS) | **GPIO16** | |
| BOOT 按键 | PTT | **GPIO0** | 半双工按键说话（按下开通道，松开结束） |

参考：[基础 ESP32-S3 面包板小智](https://docs.xiaozhi.me/zh/hardware/breadboard-esp32-s3.html)、
[小智 AI 硬件搭建指南](https://xiaozhi.dev/docs/usage/hardware-guide/)。

> 注意：网上有些改成"mic 与 speaker 共用 BCLK/WS（4/5）"的接线图，那是另一种接法，
> 与本项目 `board_pins.json` 不符。本项目沿用官方分离接法，因此
> `bridge_fw` 用 I2S_NUM_0(RX) + I2S_NUM_1(TX) 双控制器。

## 3. `docs/websocket.md` 协议要点

设备端与服务器之间：**一条 WebSocket 连接**，两类载荷：

1. **二进制帧** = Opus 编码的音频（16 kHz 单声道，典型 60 ms 一帧）；
2. **文本帧** = JSON（聊天状态、STT/TTS 事件、MCP 工具调用）。

建立会话（`OpenAudioChannel()`）时设备端带请求头：

```
Authorization: Bearer <token>
Protocol-Version: 1
Device-Id: <MAC>
Client-Id: <uuid>
```

服务器回 `{"type":"hello","transport":"websocket",...}`，可选 `session_id`；
**10 s 内没收到合法 hello 即判定连接失败**并触发网络错误回调。

设备端状态机要点：`Idle → Connecting → Listening → Speaking`；PTT/唤醒词开通道，
`{"type":"listen","state":"start|stop|detect"}` 控制录音，TTS 用
`{"type":"tts","state":"start|stop|sentence_start"}`。音频上下行都是 Opus 二进制帧，
所以**必须以 16 kHz 单声道为基准**（本项目 `i2s_audio.c` 的采样率即 16 kHz）。

对本项目的直接意义：我们自研的 `0x50/0x51` PCM 帧是**未压缩 16 kHz PCM**，
若将来接小智 WebSocket，需要在中间加 Opus 编解码（ESP32-S3 上有现成的
`esp_opus` / 上游 `OpusEncoderWrapper`），或者把自研帧当作"调试旁路"。

## 4. 把自研 `trusted_link` 作为组件挂进小智固件的步骤

前提：小智固件已能在本机用 IDF v6.0.3 编译通过（上游要求 ≥6.0.1，满足）。

1. **拉取上游**（一次性，需联网；本期不执行）：
   ```bat
   git clone --depth 1 https://github.com/78/xiaozhi-esp32.git trustlogic\esp32\voice_fw\xiaozhi-esp32
   ```
2. **把可信链路做成 IDF 组件**：在 `xiaozhi-esp32/main/` 下新建
   `components/trusted_link/`，放入
   - `bridge_proto.c/h`（帧编解码，可直接复用）
   - `bridge_core.c/h`（路由 + 文件下发 + 烧录编排）
   - `an3155.c/h`（AN3155 烧录器，安全红线不变）
   - `sha256_mini.c/h`
   - `CMakeLists.txt`：`idf_component_register(SRCS ... INCLUDE_DIRS ".")`
     —— 与 `bridge_fw/main/CMakeLists.txt` 基本一致，注意把
     `runtime_c/proto/{cobs.c,crc16.c}` 的路径改成相对 `trusted_link/` 的路径，
     或复制成上游组件内的 `shared/proto/`（**但那时必须保证与 STM32 侧同源**，
     建议仍用相对路径引用 `trustlogic/runtime_c/proto/`）。
3. **避免与小智的 I2S/音频栈冲突**：小智的 `bread-compact-wifi` 板型自己会初始化
   I2S（mic/speaker），与 `bridge_fw/main/i2s_audio.c` 二选一：
   - 方案 A（推荐，改动最小）：**不要**把小智的 `AudioCodec` 编进来，仅保留
     `trusted_link` 组件 + 自定义板型，用 `i2s_audio.c` 直接驱动 I2S；
   - 方案 B：保留小智音频栈，把 `i2s_audio.c` 的收发挂到小智 `AudioService`
     的 PCM 回调上（`OnAudioInput`/`OnAudioOutput`），`trusted_link` 只做帧封装。
4. **接线复用**：引脚完全一致（§2），不需要改 `board_pins.json`；只需确保
   `trusted_link` 组件里的 `board_pins_gen.h` 与小智板型宏一致，避免两边各写一份。
5. **UART 冲突检查**：小智固件默认把 UART0 当控制台（115200）。`trusted_link`
   要求 `BR_PING` 后关闭 `ESP_LOG` 文本输出，因此必须在 `app_main` 早期
   `setvbuf(stdout, NULL, _IONBF, 0)` 并在桥接层初始化后调用
   `bridge_suppress_console_logs()`；小智若有自己的日志回流（`esp_log_set_vprintf`），
   要改成写入 RAM 环形缓冲（`bridge_log` 已经这么做）。
6. **编译与验证**（不烧录）：`idf.py build` → 检查 `.bin` < 4 MB。
7. **回归项**：小智原有 PTT/唤醒词/WebSocket 会话必须仍可用；`BR_*` 命令与
   AN3155 烧录流程用 `selfcheck_static.py` 的同一套静态断言复查（尤其是
   "命令白名单 + 擦除页号 ≤ 59" 两条红线）。

## 5. 什么时候重评

- 上游 IDF 要求升到 ≥ 6.1 或改用 mbedTLS 4 API 时；
- 小智板型目录 `bread-compact-wifi` 的引脚定义变更时；
- 需要真正的端侧语音（Opus 编解码 + 唤醒词）而不是当前 PCM 旁路时。
