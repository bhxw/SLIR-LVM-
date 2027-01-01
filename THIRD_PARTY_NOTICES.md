# 第三方组件与许可证说明（TrustLogic）

本项目在设计和实现中参考了公开论文与开源仓库的思想。以下列出所有第三方组件及其许可证义务，便于学术诚信审查与合规分发。

## 1. 本地只读引用的嵌入式官方库与工具链

| 组件 | 来源路径 / 版本 | 许可证（经官方包内 SBOM/LICENSE 核实） | 使用方式 |
|---|---|---|---|
| CMSIS Core | `C:\Users\dead_fish__\STM32Cube\Repository\STM32Cube_FW_F1_V1.8.7` (v1.8.7) | **Apache-2.0**（包内 `Drivers/CMSIS/LICENSE.txt` 与 `Package_license.md` 核实） | CMake/构建脚本只读引用头文件与设备启动文件，不修改源目录 |
| CMSIS Device (ST) | 同上，`startup_stm32f103xb.s`、`stm32f103xb.h` | **Apache-2.0** | 编译进 STM32 固件 |
| STM32F1xx HAL Driver | 同上，`Drivers/STM32F1xx_HAL_Driver` | **BSD-3-Clause**（包内 `LICENSE.txt` 与 SBOM 核实） | 编译进 STM32 固件，保留版权头与许可证副本（`trustlogic/third_party/`） |
| FreeRTOS Kernel | 同上，`Middlewares/Third_Party/FreeRTOS/Source` | **MIT**（Amazon 2020 版权头与 LICENSE 文件） | 编译进 STM32 固件，许可证副本已存 `trustlogic/third_party/FreeRTOS_LICENSE.txt` |
| xPack GNU Arm Embedded GCC | `E:\tools\arm-gnu\xpack-arm-none-eabi-gcc-13.3.1-1.1` (13.3.1) | **GPL-3.0+ with GCC Runtime Library Exception**（GCC 工具链本身；编译生成的 STM32 用户固件不因链接运行库例外而受 GPL 传染） | 交叉编译工具链，sha256 校验安装 |
| ESP-IDF | `C:\Espressif\v6.0.3\esp-idf` (v6.0.3) | 主体 **Apache-2.0**（各组件附许可证，详见 IDF 目录） | ESP32-S3 固件编译 SDK |
| MinGW-w64 GCC | `C:\mingw64\bin\gcc.exe` (16.1.0) | GPL-3.0+ with Runtime Exception | 编译宿主端测试 `safevm.dll` |

## 2. 学术参考文献与协议规范

- **LIR+LVM**（Ma Y., Ma M., Zhao S., Liu P., *Journal of Systems Architecture* 181:104013, 2026, DOI `10.1016/j.sysarc.2026.104013`）及其 MIT 复现包 `MYJ-GOD/lir-lvm`：本项目**引用其双层解耦与 varint 紧凑编码思想**并在论文中显式标注对标与差异（如能力自声明 vs 外部签名 Manifest 等）；核心 SLIR 文法、编译器与 SafeVM C 内核为**本课题自研实现**，若复用其少量工具函数或测试样本片段则保留 MIT 版权头与“改编自”标注（当前自研主线未复制其 C 源码）。
- **ST AN3155 / AN2606 / AN4838**、**IETF RFC 9019 / RFC 9124**：公开技术标准/协议规范。AN3155 命令码与协议帧格式属于标准规范事实，代码为本项目自写实现；**未复制 GPL-2.0 许可的 `stm32flash` 源代码**。
- **xinnan-tech / 78 等小智生态**（`78/xiaozhi-esp32` MIT；`xinnan-tech/xiaozhi-esp32-server` MIT）：仅参考其公开 WebSocket 协议文档与无 codec 音频引脚约定（INMP441 + MAX98357A 接线与 PTT 半双工交互模式）；若将来切换集成小智固件源码，将保留其 MIT LICENSE 并锁定 commit。

## 3. 学术诚信声明口径（写入论文时遵循）

- 不将 LIR+LVM 原论文的“2KB RAM、8000 逃逸 0、9.8×”直接写成本系统实测结果；区分“文献报告值”与“本系统在 STM32F103C8T6 上实测值”。
- 所有系统指标均由本仓库脚本在真机/固定测试集上运行产生并落盘于 `trustlogic/artifacts/metrics/*.json`。
- 云端模型生成的 SLIR/代码候选均作为被测样本记录其模型 ID、温度与提示版本，最终编译与执行结果由确定性工具链产生。
