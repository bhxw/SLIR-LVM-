# 精选 GitHub 开源仓库清单（`repos_table.md`）

> 核实方式：下表中的每一个仓库均通过 `https://api.github.com/repos/<owner>/<repo>` 发起真实 HTTP 请求并返回 **HTTP 200**，Stars、许可证与最近推送时间均取自 API 返回值（2027-01-01 实测）。**本目录绝不克隆、保存这些仓库的源码。**

| 编号 | 仓库全名（owner/repo） | GitHub 官方地址 | 许可证（API 实测） | Stars / 活跃度（API 实测） | 项目简介与社区地位 | 对 TrustLogic SLIR 2.0 的借鉴点与许可证合规边界 |
|---|---|---|---|---|---|---|
| R01 | **MYJ-GOD/lir-lvm** | https://github.com/MYJ-GOD/lir-lvm | MIT | 0 stars（新发表期刊 artifact，2026-10-20 推送） | 论文 P01（JSA 2026 LIR+LVM）官方实验复现包 | **直接对标基线项目**：我们前期只读审计过其本地快照，确认其 varint 编码紧凑但权限自声明、无跳转校验与掉电回滚；SLIR 2.0 扩展后我们的 IR 表达力更强且安全更完备（仅借鉴思想与规范引用其论文，不照搬其代码） |
| R02 | **CarrollAdmin/IoTPilot** | https://github.com/CarrollAdmin/IoTPilot | **未声明（null）** → 默认保留全部版权 | 6 stars，2026-08-04 推送 | MobiSys 2025 论文 P02 的官方原型代码（含 RIOT/FreeRTOS/Zephyr/Contiki 任务基准与 RAG 文档） | **只读参考设计思路，严禁复制源码**：借鉴其“API 文档约束与自纠错提示组织方式”的思路，自写中文物理量纲知识卡 |
| R03 | **icip-cas/EmbedAgent** | https://github.com/icip-cas/EmbedAgent | **未声明（null）** → 默认保留全部版权 | 9 stars，2026-01-22 推送（论文 v3 期更新） | 中科院软件所等机构论文 P03（EmbedAgent / EmbedBench）的官方代码与基准目录 | **只读参考基准设计思路，严禁复制源码**：借鉴其“硬件行为验证替代字符串匹配”的评测分类维度，自建周期/计数 Test Oracle |
| R04 | **wasm-micro-runtime/wasm-micro-runtime** (WAMR) | https://github.com/wasm-micro-runtime/wasm-micro-runtime | Apache-2.0 | **6,286 stars**，2026-12-24 推送 | Bytecode Alliance 旗舰级嵌入式 WebAssembly 运行时，嵌入式沙箱事实标杆之一 | **对标对比与边界论证**：不引入为依赖（解释器体积超 64KB Flash 预算），在论文对比表中引用其体积与通用性特征，反证自研微型 SLIR VM 在 C8T6 上的不可替代性 |
| R05 | **wasm3/wasm3** | https://github.com/wasm3/wasm3 | MIT | **8,129 stars**，2026-09-30 推送 | 超轻量 WASM 解释器（社区极高人气，“最通用的 WASM 解释器”） | 同上，作为嵌入式 WASM 代表项目引用其内存开销结论（Middleware 2022 实测），不直接集成 |
| R06 | **node-red/node-red** | https://github.com/node-red/node-red | Apache-2.0 | **24,062 stars**，2026-12-23 推送 | IBM 发起的开源低代码流式编程平台，IoT 事件驱动编排工业界事实标杆 | **语义与产品交互借鉴（只借鉴抽象概念，不引入 Node.js 运行时）**：借鉴其“Inject 定时注入节点（周期可配、支持小数秒与多路并行）”与“可在线修改节点配置参数”的设计哲学，映射到 SLIR 2.0 的 `every` 周期块与参数热微调功能 |
| R07 | **berry-lang/berry** | https://github.com/berry-lang/berry | MIT | **1,089 stars**，2026-11-11 推送 | 专为微控制器设计的超轻量嵌入式动态脚本语言（Tasmota 默认脚本引擎） | **对比论证与垃圾回收风险分析**：其面向灵活性设计了动态对象与 GC，字节码驻 RAM 且无硬步数预算，LLM 生成死循环可能拖垮主控；反衬 SafeVM 零 `malloc`、无 GC 停顿、协程 `YIELD` 硬唤醒与 DAG 步数证明的安全优势 |
| R08 | **technoblogy/ulisp** (uLisp) | https://github.com/technoblogy/ulisp | MIT | **419 stars**，2026-03-02 推送 | 面向 Arduino/AVR 等微型单片机的精简 Lisp 解释器 | 微型交互式解释器存储压缩参考；同时指出其解释执行模型与递归深度难做严格静态有界证明，佐证静态验证 IR 的学术价值 |
| R09 | **structuredllm/syncode** (SynCode 官方主仓库) | https://github.com/structuredllm/syncode | MIT | **345 stars**，2026-01-19 推送 | 论文 P08（TMLR 2025 SynCode）的官方开源实现（已通过 GitHub API `parent` 字段核实这是原版而非 fork） | 参考其用简洁 EBNF 文法描述语法结构的表达方式优化我们 prompt 里的文法摘要，并在论文中讨论未来结合“本地受限解码器 + 云端语义生成”的混合路线（不引入本地 LLM 推理负担） |
| R10 | **epfl-dlab/GCD** | https://github.com/epfl-dlab/GCD | MIT | **61 stars**，2025-03-07 推送（2026-11 有关注更新） | 论文 P09（EMNLP 2023 Grammar-Constrained Decoding）官方实验代码（EPFL DLAB） | 同上，学术引用与文法形式化描述参考，本项目通过云端 `json_object/json_schema` 与自研强类型文法校验器落地 |
| R11 | **RIOT-OS/RIOT** | https://github.com/RIOT-OS/RIOT | LGPL-2.1 | **5,857 stars**，2027-01-01 推送 | 面向低功耗 IoT 设备的开源操作系统（内含 femto-container / 定时器 / 传感器事件子系统） | 只读参考其非阻塞定时器事件与传感器周期采样设计语义，不链接、不修改其源码 |
| R12 | **mcu-tools/mcuboot** | https://github.com/mcu-tools/mcuboot | Apache-2.0 | **2,254 stars**，2026-12-23 推送 | Linux 基金会旗下 32 位 MCU 安全启动与镜像升级事实标准 | 对比论证：mcuboot 负责整片固件安全启动；我们的“ROM AN3155 + ESP32 网关恢复”负责整片级兜底，而 SLIR 字节码负责日常秒级热更新，两者互补 |

### 检索过程中主动剔除的不真实/重复仓库记录（诚信留痕）
- `RIOT-OS/rbpf`：API 返回 **404**，该仓库路径不存在 → 未列入清单（Femto-Container 的 rBPF 包含在 RIOT 代码树与官方论文 artifact Zenodo `7351673` 中，Zenodo artifact 仅作说明不下载源码）。
- `RIOT-OS/FemtoContainers`：API 返回 **404** → 未列入。
- `stg-tud/syncode`：GitHub API 显示它是 `fork: true`（stars=0 的学生 fork），已通过其返回体中的 `parent.full_name` 字段找到真正的官方原版 `structuredllm/syncode` 并列入 R09。
- `microsoft/SynCode`：API 返回 **404**（非微软项目）→ 未列入。
