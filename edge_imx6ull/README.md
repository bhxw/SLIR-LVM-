# edge_imx6ull — i.MX6ULL 纯 Go 静态边缘终端 HMI

正点原子 ALPHA i.MX6ULL（Cortex-A7，内核 4.1.15，512 MB RAM，7 寸 1024×600 屏，
出厂 rootfs 为 Python 3.5 / 无 systemd）上的**边缘终端界面程序**。它是本项目
"云端 LLM 生成 → 确定性编译 → 安全下发 → 双 STM32 沙箱执行"链路的**操作员终端**：
轮询云端编排服务，展示节点状态 / 待审批版本 / 版本回滚 / 安全攻防演示，并把
操作员的触摸意图回传到 `cloud/api.py`。

> **硬件状态：本期未接线。** 代码已完成 PC 单测、4 页 1024×600 真实像素 PNG 渲染验收、
> ARM 交叉编译验证（ELF `e_machine=40`、静态链接）。板子恢复后执行
> `deploy_imx6ull.sh` 一键部署上屏。

## 关键设计

| 关注点 | 方案 |
|---|---|
| 语言/依赖 | **纯 Go 标准库，零第三方 module，`CGO_ENABLED=0`** → 单文件静态二进制，4.1.15 老内核无 glibc 兼容问题 |
| 显示 | `syscall.Mmap` 映射 `/dev/fb0`，零拷贝直接画进扫描内存；支持 **RGB565 (16bpp)** 与 **BGRA8888/RGBA8888 (32bpp)** |
| 中文显示 | **离线预生成 1-bit 点阵字体**（SimHei 16px/24px + Consolas 8×16/12×24），生成 `internal/fb/font_bitmap_gen.go`，板端零字体引擎、零运行时依赖 |
| 触摸 | Linux evdev，`struct input_event` **16B（32 位 ARM）/24B（64 位）自适应**，ABS_X/Y、ABS_MT_POSITION、BTN_TOUCH，200 ms 防抖，`touch_calib.json` 校准 |
| 断网 | 1 s 轮询 + 状态缓存；断线顶部红色 `离线缓存` 灯，按钮意图入队（≤16 条），恢复后自动重放 |
| 并发 | `AppState`（读写锁）与不可变 `StateData`（渲染快照）分离，渲染 10 Hz 永不读到半帧 |
| 可测试性 | 坐标映射 `touch.MapToScreen`、命中测试 `ui.HitTest`、画布绘制、JSON 客户端、断网切换全部纯函数 + 单测；`-preview-out` 在 PC 直接出 4 张 PNG |

## 目录

```
edge_imx6ull/
├── go.mod                       module trustlogic/edge_imx6ull（无 require 行）
├── cmd/edge/main.go             板端入口 + -preview-out 预览模式
├── internal/fb/                 画布/图元/点阵字体/PNG导出/Linux fb0（+非 Linux stub）
├── internal/ui/                 4 个页面、控件、主题、AppState、命中测试、预览数据
├── internal/touch/              校准映射、点击检测、evdev 读取（+非 Linux stub）
├── internal/api/                HTTP 客户端 + 1s 轮询器 + 离线意图队列
├── tools_gen_font.py            PC 端用 Pillow 预渲染字模（重新生成字体）
├── tools_verify_build.py        ELF/PNG/测试证据校验 + 写 metrics JSON
├── build_and_test.ps1           一键：字体 → vet → test → 预览 → 交叉编译 → 验证
├── deploy_imx6ull.sh            板端一键部署（scp + rc.local 开机自启）
└── out/                         预览 PNG、`edge_preview.exe`、`edge_linux_arm`
```

## 构建与验收（PC，无需硬件）

```powershell
# 一键全流程（生成字模、vet、测试、4 张 PNG、ARM 交叉编译、写 artifacts/metrics）
powershell -ExecutionPolicy Bypass -File edge_imx6ull\build_and_test.ps1
```

产物：

* `out/page0_dashboard.png` … `out/page3_security.png`：1024×600 RGB565 真实像素预览
* `out/edge_linux_arm`：静态 ARM 二进制（`ET_EXEC`，`e_machine=40`，无 `PT_INTERP`/`PT_DYNAMIC`）
* `artifacts/metrics/edge_imx6ull_build.json`：Go 版本、测试包/用例数、PNG 尺寸与大小、
  ELF 校验结果、SHA256、硬件备案状态

单独运行：

```powershell
go vet ./...                  # 必须为 0 输出
go test ./...                 # 覆盖绘图/映射/命中/JSON/断网
go run ./cmd/edge -preview-out ./out
$env:CGO_ENABLED=0; $env:GOOS="linux"; $env:GOARCH="arm"; $env:GOARM="7"
go build -trimpath -ldflags="-s -w" -o out/edge_linux_arm ./cmd/edge
```

## 板端运行（硬件恢复后）

```bash
# 板子上（rootfs 无 systemd，用 rc.local / init.d 自启）
/root/edge_linux_arm -server http://192.168.1.23:8000 -fb /dev/fb0 -v
```

参数 / 环境变量：

| 参数 | 默认 | 说明 |
|---|---|---|
| `-server` | `$SERVER_URL` 或 `http://127.0.0.1:8000` | 云端编排服务地址（板端填 PC 局域网 IP:8000） |
| `-fb` | `/dev/fb0` | framebuffer 设备 |
| `-touch` | 空=自动扫描 `/dev/input/event0..7` 中支持 `EV_ABS` 的节点 | evdev 设备 |
| `-calib` | `touch_calib.json` | 触摸校准（缺失用默认 0..1023 / 0..599） |
| `-fps` | `10` | 重绘频率 |
| `-poll` | `1s` | 云端轮询周期 |
| `-preview-out` | 空 | PC 预览模式：输出 4 张 PNG 后退出（不打开任何设备） |

触摸校准文件示例（`touch_calib.json`）：

```json
{
  "min_x": 0, "max_x": 1023, "min_y": 0, "max_y": 599,
  "invert_x": false, "invert_y": false, "swap_xy": false,
  "screen_w": 1024, "screen_h": 600
}
```

## 接口契约（与 `cloud/api.py` 对齐）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/health` | 服务模式、桥接状态、节点摘要 |
| GET | `/api/v1/telemetry` | 双节点遥测（`mpu_pitch_cdeg`/`mpu_roll_cdeg`/`active_seq`…） |
| GET | `/api/v1/versions?node=1&limit=8` | 最近版本（`pending` 自动进审批页） |
| POST | `/api/v1/versions/{vid}/approve` | 批准发布 |
| POST | `/api/v1/versions/{vid}/reject` | 拒绝 |
| POST | `/api/v1/nodes/{node}/rollback` | 回滚（body `{"target_version_id": null}` = 上一版本） |
| POST | `/api/v1/safety/attack_demo` | `{"kind":"tamper"|"replay"|"malicious_loop"|"stale_sensor"}` |

HTTP 客户端 `Timeout = 4 s`；任一请求失败即切换离线态并保留缓存，不做假数据冒充在线。

## 字体生成说明

`tools_gen_font.py` 扫描本目录全部 `.go` 源码收集界面用字（当前 481 个 rune），用
`trustlogic/.venv` 的 Pillow 从 Windows 系统字体 `simhei.ttf`（汉字 16×16 / 24×24）与
`consola.ttf`（ASCII 8×16 / 12×24）栅格化为 1-bit 点阵，base64 内联进 Go 源码。
**只分发点阵覆盖位图，不分发字体文件**；字形仅用于本样机界面显示。修改界面文案后
重跑 `tools_gen_font.py` 即可补齐新字（缺失字会以 `?` 兜底并在生成时告警）。

## 已知边界

* 未接硬件：`/dev/fb0` 与 evdev 的实机行为（面板 stride、触摸轴向）需上板首测后
  用 `touch_calib.json` 校准；`fb_linux.go` 已按 `FBIOGET_VSCREENINFO` + sysfs 双路探测。
* 32 bpp 假定 ARM 小端 `BGRX`（i.MX6ULL LDB 常见），如面板为 RGBX 需切换 `fb.Format`。
* 界面为 1024×600 固定设计分辨率；其它分辨率需调整 `internal/ui/theme.go` 常量。
