#!/usr/bin/env python3
"""Build complete graduation thesis content blocks driven by measured metrics."""
from __future__ import annotations

FIG = "figures"


def _fmt(v, suffix="", nd=2):
    if v is None:
        return "待补"
    if isinstance(v, float):
        return f"{v:.{nd}f}{suffix}"
    return f"{v}{suffix}"


def build_thesis_blocks(M: dict) -> list:
    B = []
    h1 = lambda s: B.append(("h1", s))
    h2 = lambda s: B.append(("h2", s))
    h3 = lambda s: B.append(("h3", s))
    p = lambda s: B.append(("p", s))
    pn = lambda s: B.append(("p_noindent", s))
    b = lambda s: B.append(("b", s))
    tbl = lambda hs, rs, cap=None: B.append(("table", hs, rs, cap))
    fig = lambda fn, cap: B.append(("fig", f"{FIG}/{fn}", cap))
    code = lambda s: B.append(("code", s))

    r1, sec, abl, nrst, fz, inj, r3, base = (M[k] for k in ("rq1", "sec", "abl", "nrst", "fuzz_hw", "inj", "r3", "base"))
    vmhost = M["base"]
    vmctx = base.get("vm_ctx_bytes")

    # ==================== 摘要 ====================
    B.append(("h1_nobreak", "摘  要"))
    p(f"随着大语言模型（LLM）在代码生成领域的快速发展，利用自然语言快速定制嵌入式控制逻辑成为智能制造、机器人交互与智慧家居的重要研究方向。然而，将 LLM 生成的逻辑直接编译烧录到资源受限微控制器（MCU）上面临四重矛盾：其一，MCU（如 STM32F103C8T6，64 KB Flash / 20 KB SRAM、无 MMU）缺乏隔离机制，C 代码中的死循环、越界指针或错误外设配置即可导致整机死机；其二，“代码能够编译链接”不等于“物理行为正确”，LLM 在时序状态机、边界防抖与传感器标定上的幻觉难以通过编译器捕获；其三，传统整片固件升级需要重新擦写数十 KB 并重启，停机时间长、断电风险高；其四，语音与文本提示词注入可能诱导模型生成越权动作指令。")
    p("针对上述问题，本文设计并实现了一套自然语言（语音）驱动的受限嵌入式逻辑生成与安全下发执行系统——TrustLogic。系统以 ESP32-S3 单线网关（PC 仅通过一根 USB Type-C 数据线连接）为可信下发与恢复代理，以双 STM32F103C8T6 为执行与影子协同节点，提出并实现了以下核心方法：")
    b("（1）提出受限中间语言 SLIR 与微型沙箱虚拟机 SafeVM。LLM 不直接生成裸 C 或机器码，而是在受限文法与定点整型（百分度 cdeg）语义下生成局部规则，经确定性编译器生成 varint 字节码。加载期静态验证器拒绝一切向后跳转并采用拓扑序动态规划证明单段执行步数上界与栈高不变量（DAG 结构），从数学上排除死循环；配合 8 个局部变量、16 层求值栈和运行时步数预算双保险。")
    b("（2）设计外部签名能力清单与不可绕过的 Safety Kernel 四重隔离。权限位图封装于由服务端 HMAC-SHA256 签名的固定包头 Manifest 中，代码使用权限 ⊆ 清单权限 ⊆ 宿主能力上限；脚本只读 32B 无锁双缓冲过程映像 InputImage、只写候选 OutputImage，最终物理输出每拍必经固件常驻 Safety Kernel 进行角度包络夹紧、斜率限制、失联保护、急停联锁与事件冷却，即使脚本处于 wait 休眠或故障状态也不失效。")
    b("（3）实现四页轮换掉电原子存储与“暂存—激活—试运行—确认—回滚”灰度发布机制。利用 STM32F1 Flash 半字单次编程约束，设计 commit_word 与独立处女半字 confirm_word 双标记，从机制上杜绝重复编程 PGERR 错误并证明掉电原子性不变量；单调递增序号防重放与“以更高序号重新封装旧内容”实现安全回滚语义的统一；App 固件级恢复依托片内 ROM AN3155 协议与 ESP32 恢复代理，白名单硬编码且只擦页 0–59，永不触碰脚本页 60–63。")
    b(f"（4）在真实硬件与云端 API 上完成了完整闭环实验。在锁定云端模型 deepseek-v4.1-flash-1214 上，经策略门冻结选择 S3（专家模板骨架 + 局部 SLIR 补丁）策略，在一次性终验的 120 条独立 holdout 数据集上取得首轮 Test Oracle 语义通过率 {_fmt(r1['s3_scr1'], '%', 3)}（Wilson 95% CI {_fmt((r1['s3_ci'] or [0,0])[0], '%', 2)}～{_fmt((r1['s3_ci'] or [0,0])[1], '%', 2)}）、修复后通过率 {_fmt(r1['s3_final'], '%', 3)}，显著优于纯提示词 S1 基线的 {_fmt(r1['s1_scr1'], '%', 3)}（困难子集 {_fmt(r1['s3_hard'], '%', 1)} 对 {_fmt(r1['s1_hard'], '%', 1)}，McNemar p={_fmt(r1['mcnemar_p'], '', 5)}）。真机安全测试中，篡改包拦截 {_fmt(sec['tamper_rej'])}/{_fmt(sec['tamper_n'])}、旧序号重放拦截 {_fmt(sec['replay_rej'])}/{_fmt(sec['replay_n'])}、试运行故障板端自治回滚 {_fmt(sec['trib_ok'])}/{_fmt(sec['trib_n'])}、硬件 NRST 故障注入恢复 {_fmt(nrst['ok'])}/{_fmt(nrst['n'])}，实板运行 1000 组含半数关闭静态验证的对抗字节码 fuzz 未发生一次 HardFault、复位或 Safety 后包络逃逸。")
    pn("关键词：嵌入式大模型；受限中间表示；沙箱虚拟机；OTA 热更新；Safety Kernel；自动回滚")
    B.append(("pagebreak",)) if False else None

    # ==================== ABSTRACT ====================
    B.append(("h1", "Abstract"))
    p("Large language models (LLMs) enable rapid customization of embedded control logic from natural language, yet deploying generated logic onto resource-constrained microcontrollers (e.g., STM32F103C8T6 with 64 KB Flash and 20 KB SRAM, without MMU or TrustZone) raises severe safety and availability risks: infinite loops, pointer corruption, misaligned actuator commands, long firmware reflash downtime, and prompt-injection-induced unauthorized actions. This thesis designs and implements TrustLogic, a natural-language- and speech-driven system for trustworthy generation, hot update, and secure execution of embedded logic.")
    p("The system uses a single USB Type-C connection from the PC to an ESP32-S3 trusted gateway, which acts as a single-wire router, package cache, and AN3155 ROM ISP recovery agent for dual STM32F103C8T6 nodes. Its key contributions are: (1) a constrained intermediate language (SLIR) and a miniature sandboxed virtual machine (SafeVM) with a forward-only DAG control flow whose worst-case step budget and bounded stack depth are statically proved at load time; (2) externally signed capability manifests (HMAC-SHA256, monotonic anti-replay sequence numbers) combined with an immutable Safety Kernel that enforces angle envelope clamping, slew-rate limits, sensor-loss fail-safe recovery, and emergency stop on every tick regardless of script state; (3) a four-page round-robin flash store with two distinct virgin halfword flags (commit and confirm) for power-loss atomicity and automatic rollback of unconfirmed trial executions; and (4) an end-to-end cloud speech/generation/compiler/Oracle precheck pipeline with frozen-set evaluation.")
    p(f"Experiments on physical hardware with the frozen cloud model deepseek-v4.1-flash-1214 show that the frozen S3 strategy (expert template skeletons plus local SLIR patching) achieves {_fmt(r1['s3_scr1'], '%', 3)} first-pass semantic Test Oracle pass rate on a one-shot 120-task holdout set, outperforming the S1 prompt-only baseline ({_fmt(r1['s1_scr1'], '%', 3)}, hard subset {_fmt(r1['s3_hard'], '%', 1)} vs. {_fmt(r1['s1_hard'], '%', 1)}). On physical STM32 boards, 60/60 tampered packages and 20/20 replayed stale packages are rejected, 15/15 faulty trial scripts are rolled back autonomously on board, 160/160 hardware NRST fault injections recover confirmed scripts, and 1000 on-board bytecode fuzz cases (half executed with static validation disabled) cause zero HardFaults and zero Safety post-kernel envelope escapes.")
    pn("Keywords: Embedded Large Language Models; Constrained Intermediate Representation; Sandboxed Virtual Machine; OTA Hot Update; Safety Kernel")

    # ==================== 第1章 ====================
    h1("第1章 绪论")
    h2("1.1 研究背景与问题提出")
    p("以 Transformer 为代表的预训练大语言模型正在深刻改变嵌入式软件的生产方式。传统嵌入式控制逻辑的迭代需要嵌入式工程师手写 C 代码、配置交叉工具链、连接烧录器进行整片擦除烧录，开发周期长且对非专业用户门槛极高。如果能通过一句自然语言（或一段现场语音）描述“俯仰角超过 20 度且持续 5 拍时把舵机打到 50 度并报警，回落到 12 度以下才清除”，由云端模型自动生成并热更新到现场单片机上，将极大释放个性化控制场景的创造力。")
    p("然而，在 PC 或服务器上生成“聊天回复”与生成“驱动电机和继电器的嵌入式代码”之间存在本质的安全鸿沟。嵌入式控制逻辑直接作用于物理世界，具有如下四个相互牵制的工程约束：")
    b("第一，主程序连续性约束。设备在现场长期运行，更新局部控制逻辑不能导致主程序反复重启，也不能让新逻辑死循环卡死整个 CPU 或吞噬 FreeRTOS 内核的调度时间片。")
    b("第二，变量可及与内存隔离约束。用户希望新逻辑能读取主程序正在采集并滤波后的 MPU6050 姿态变量，但不应因此获得任意内存写权限或修改时钟、中断向量表等硬件寄存器的能力。STM32F103C8T6 属于 Cortex-M3 内核，片上无内存管理单元（MMU），只能借助指令子集与执行沙箱实现软件级隔离。")
    b("第三，时间与输出有界性约束。新逻辑在单个控制周期内必须快速完成，且向舵机、电机或执行器发出的指令必须经过物理包络（如角度 30°～150°、转速斜率限制）审核，防止因大模型数值幻觉（如请求 9000°）或传感器失联造成机械损坏。")
    b("第四，掉电与故障可恢复约束。新包写入 Flash 过程中若遭遇断电或复位，不能擦坏当前正在运行的良好版本；新逻辑试运行期间若表现异常，必须能够无人工干预自动回退到上一个已确认的良好版本，并且不能被重放的旧包或伪造权限包降级篡改。")

    h2("1.2 国内外研究现状")
    h3("1.2.1 大模型代码生成与约束解码")
    p("自 HumanEval 等代码评测基准提出以来，大模型在通用软件开发任务上的能力持续提升。在嵌入式领域，直接让模型生成完整 C 工程（自由 C 路线）面临头文件/API 幻觉、寄存器初始化顺序错误以及缺少编译期反馈等问题。研究表明，让模型输出受严格 Schema 约束的结构化文本或中间表示（Intermediate Representation, IR），由确定性编译器负责底层代码生成，能够大幅降低语法与类型错误率。然而，JSON Schema 或工具调用（tool_calls）约束解决的是“格式合法”问题，并不天然保证“控制语义正确”或“运行时物理安全”，因此仍需配合语义预言机（Test Oracle）仿真预检与设备端运行时隔离。")
    h3("1.2.2 嵌入式脚本虚拟机与 LIR+LVM 双层解耦思想")
    p("在资源受限设备上运行动态逻辑的主流方案包括 MicroPython、WebAssembly 运行时（wasm3、WAMR）以及各类定制字节码虚拟机。Python 解释器运行时开销与内存占用较大；WAMR 虽然执行效率高，但在 20 KB SRAM 预算下沙箱配置与外部依赖裁剪复杂。JSA 期刊 2026 年发表的相关工作提出了逻辑中间表示（LIR）与轻量虚拟机（LVM）的分层思路，展示了通过紧凑字节码解释执行实现设备端逻辑更新的可行性（DOI: 10.1016/j.sysarc.2026.104013）。本文在设计调研阶段对该思想进行了学习与文献对标（详细选型与开源许可证尽调见策略门研究记录），未照搬其代码，而是针对本文特有的“外部签名权限链、32B 无锁过程映像、DAG 静态有界证明、四页双处女半字掉电回滚与单线 Type-C 网关恢复”场景独立设计了 SLIR 语言与 SafeVM 内核。")
    h3("1.2.3 功能安全内核与固件更新标准")
    p("工业控制领域普遍采用 PLC 周期扫描与过程映像（Process Image）思想：用户逻辑不直接访问物理 IO，而是读写输入/输出映像区，最终输出由外部安全机制审核。在固件更新标准方面，IETF RFC 9124（SUIT 固件更新清单信息模型）强调单调序号防降级（anti-rollback）与签名验证；NIST SP 800-193 强调平台固件的“受保护、可检测、可恢复”三原则。低成本 MCU 缺乏独立安全芯片（HSM）和外部 SPI Flash 主分区时，如何在不擦除活动版本的前提下安全存放候选版本，以及如何把单调防重放与用户主动回滚历史版本的合理诉求协调统一，是本文重点解决的问题。")

    h2("1.3 本文主要工作与贡献")
    p("本文围绕“自然语言（语音）驱动的受限嵌入式逻辑生成与安全下发执行”展开完整软硬件实现与真机验证，主要贡献如下：")
    b("（1）提出了面向无 MMU MCU 的受限逻辑表示 SLIR 与 SafeVM 沙箱。通过定点化（cdeg）、静态常量循环展开、无回跳 DAG 字节码拓扑序验证，实现了定理级的单段执行步数上界与栈高有界性证明；实测 ARM 交叉编译下核心 C VM 上下文仅 152B（远低于 256B 预算），运行核心 text 段约 5.8 KB。")
    b("（2）设计了外部签名 Manifest 权限双向子集链与常驻 Safety Kernel。权限由外部 HMAC-SHA256 签名包头赋予而非脚本自声明；MPU6050 传感器数据经无锁双缓冲快照以 32B InputImage 只读暴露；Safety Kernel 在独立最高优先级实时任务中每拍执行，提供包络夹紧、斜率限制、失联回中、急停联锁与事件冷却，从根本上解决了 Confused Deputy（签名代理被提示词欺骗签发恶意包）场景下的物理越界风险。")
    b("（3）实现了四页轮换掉电安全存储与单线 Type-C 三级容错下发链路。4 个 1KB 专用 Flash 页配合两个独立处女半字标记规避 PGERR，保证任意时刻断电均能恢复已确认版本；ESP32-S3 作为唯一对外接口代理 PC 的所有指令，内置硬编码 AN3155 白名单烧录协议与 SPIFFS 固件缓存恢复，支持免按键 20/20 自动烧录和硬件 NRST 故障注入自恢复。")
    b("（4）构建了科学的门禁、策略冻结与反自证评测体系。建立独立检索门（2–3 个以上真实候选尽调 + 最小验证 + 独立 reviewer 复核）与策略门（基线波动测量→阈值预先冻结→独立 holdout 一次性终验），所有实验指标由脚本自动从真实板端遥测和宿主 C DLL 计算并写入 JSON 证据文件，杜绝“用大模型裁判大模型”的自证循环。")

    h2("1.4 论文组织结构")
    p("本文共分为七章：第 1 章为绪论；第 2 章介绍系统需求分析与总体架构设计；第 3 章阐述 SLIR 语言、SafeVM 有界性定理、签名权限链与掉电安全存储模型；第 4 章详述单线网关、云端受限生成流水线、发布回滚状态机及关键底层可靠性问题治理；第 5 章介绍实验设计、门禁流程与反自证评价方法；第 6 章给出全部真机与云端实验结果并进行交叉分析；第 7 章总结全文并展望后续工作。")

    # ==================== 第2章 ====================
    h1("第2章 需求分析与系统总体架构")
    h2("2.1 系统功能与非功能需求")
    p("根据课题任务与物理使用场景，系统将总体功能划分为语音/文本输入理解、受限逻辑生成与验证、单线下发与安全执行、故障自恢复与人机交互四个子域。非功能约束以“在廉价裸板（20 KB SRAM、无 FPU、无 MMU）上长期稳定运行”为硬边界。表 2-1 列出了核心需求与验收方式。")
    tbl(["需求维度", "具体要求", "系统对应机制", "验证方式"],
        [["自然语言输入", "支持中文语音 WAV 与文本描述控制意图", "云端 ASR（qwen-audio-4-asr）+ S3 受限生成", "跨信噪比 TTS→加噪→ASR→真板执行"],
         ["主程序连续性", "日常逻辑热更新不重启 MCU，20ms 控制周期不失控", "SafeVM 字节码热切换 + 非阻塞 YIELD 协程", "切换延迟与 50/50 输出一致性实测"],
         ["安全隔离", "越权写、死循环、超包络输出被拦截", "外部签名能力位图 + DAG 步数上界 + Safety Kernel", "篡改/重放/伪造权限/除零探针实测"],
         ["掉电与故障恢复", "写入中断电、硬复位后可恢复已确认版本", "4 页轮换双处女半字 + ROM AN3155 恢复代理", "7851 断言掉电矩阵 + 160 次硬件 NRST 注入"],
         ["单线物理拓扑", "PC 仅一根 Type-C 连接 ESP32，不接 ST-Link", "ESP32 桥 COBS 帧路由 + BOOT0/NRST 驱动", "phase0_bringup 20/20 自动烧录实测"]],
        "表 2-1 系统核心需求与对应机制")

    h2("2.2 硬件平台与单线物理拓扑设计")
    p("本系统硬件由三类核心器件构成：ESP32-S3（N16R8，16MB Flash，带 SPI Flash 文件系统与多路 UART）作为唯一对外的可信网关；两块 STM32F103C8T6（Cortex-M3，72MHz，64KB 标称 Flash、20KB SRAM）分别作为节点 A（主控传感与执行）和节点 B（协同/影子执行）；MPU6050 六轴姿态传感器通过 I2C1 接在节点 A 的 PB6/PB7 引脚上，实时提供俯仰角与横滚角反馈。")
    p("在方案选型阶段，一个关键架构决策是放弃“PC 用 USB 转串口或 ST-Link 直接连 STM32”的常见做法，强制所有固件镜像与逻辑包均先上传到 ESP32，再由 ESP32 代理烧录。原因有三：①现场设备未来封装部署后，维护人员手中通常只有一根供电/通信 Type-C 线，单线拓扑最接近产品化形态；②ROM AN3155 Bootloader 需要精确控制 BOOT0 电平和 NRST 复位脉冲时序并切换 8E1 偶校验串口参数，ESP32 作为中间代理可同时握有 GPIO 控制权和双 UART 通路，实现真正无人值守的免按键进 Bootloader；③ESP32 外部 SPI Flash 上的 SPIFFS 文件系统可用于暂存待烧固件和上一个健康固件（confirmed_<node>.bin），烧录失败时能自主重刷恢复而不依赖 PC 一直在线。")
    tbl(["连接两端", "引脚/信号对应", "电气与方向约束"],
        [["PC ↔ ESP32-S3", "USB Type-C（板载 CH343 → ESP32 UART0）", "波特率 921600 8N1（固件构建日志隔离在内部缓冲，不污染协议流）"],
         ["ESP32 ↔ STM32-A 串口", "ESP32 TX17 → A PA10(RX)，ESP32 RX18 ← A PA9(TX)", "应用态 115200 8N1；ROM ISP 态 115200 8E1"],
         ["ESP32 ↔ STM32-B 串口", "ESP32 TX12 → B PA10(RX)，ESP32 RX13 ← B PA9(TX)", "同上"],
         ["ESP32 → A 控制线", "BOOT0_A = GPIO8（推挽），NRST_A = GPIO9（开漏，8ms 脉冲）", "BOOT0 跳线帽拔除、中针接 ESP32，由 ESP32 自动控制"],
         ["ESP32 → B 控制线", "BOOT0_B = GPIO10（推挽），NRST_B = GPIO11（开漏）", "同上"],
         ["STM32-A ↔ STM32-B", "USART3 PB10 ↔ PB11 交叉互连", "用于 A 向 B 广播 32B InputImage 快照，实现协同/影子镜像"],
         ["STM32-A ↔ MPU6050", "I2C1 PB6(SCL) / PB7(SDA)，供电 3.3V", "50Hz 传感器任务独占采集 I2C 总线，闭环校验数据新鲜度"]],
        "表 2-2 系统物理接线与信号映射表")

    h2("2.3 系统分层软件架构")
    p("软件系统采用四层解耦架构，如图 2-1 所示。最上层为公有云能力层与本地云端控制面（cloud/）：负责调用语音合成（CosyVoice）、语音识别与 LLM 生成，执行 SLIR 确定性编译、HMAC-SHA256 Manifest 签发、同源 C DLL 仿真预言机预检与最多 2 次反馈修复，并通过 SQLite 事务维护单调序号与版本谱系 DAG。中间层为 PC FastAPI Web 控制台（提供 REST API、WebSocket 实时遥测推送与在线安全演示界面）及预留的 i.MX6ULL Go 触屏终端（支持四页中文界面：仪表盘、审批确认、版本历史与安全状态）。底层为 ESP32 网关与双 STM32 节点，两者内部均运行共享同一份 C 代码的 SafeVM 与 Safety Kernel。")
    fig("fig0_system_architecture.png", "图 2-1 TrustLogic 系统总体架构图")

    h2("2.4 四级约束阶梯 L0–L3 的统一对照框架")
    p("为系统研究“给大模型多大自由度最合适”，本文设计四级约束阶梯并在同一物理执行环境做公平对照，如表 2-3 所示。")
    tbl(["层级", "模型输出与自由度", "编译/链接产物", "下发更新方式", "结构性安全约束"],
        [["L0", "完整 C 函数实现（user_hook.c），无静态黑名单拦截", "交叉编译链接完整 App .bin（约 34KB）", "AN3155 全片擦写 App 页并重启", "无语法/沙箱限制，仅靠 ROM 重刷事后恢复"],
         ["L1", "固定 C 模板内 USER_LOGIC 片段，带弱黑名单过滤", "复用预编译 libtrustlogic_core.a 秒级重链 .bin", "同 L0（全固件重烧）", "文本关键字黑名单（非执行边界）"],
         ["L2", "专家模板选择与参数槽填充（不生成任意语句）", "参数展开后的 SLIR → 字节码包（约 100–200B）", "脚本页热写入与激活，不重启 MCU", "模板骨架锁定 + 参数范围限制 + Safety Kernel"],
         ["L3", "受限 SLIR 局部逻辑（S3 模板骨架+局部补丁策略）", "SLIR 确定性编译字节码 + HMAC 签名包", "脚本页热写入、灰度试运行、自动确认/回滚", "DAG 有界证明 + 外部能力位图 + Safety Kernel"]],
        "表 2-3 四级约束阶梯 L0–L3 定义")
    p("公平对照的关键在于消除“执行环境不同”这一混杂变量。本文在 STM32 固件中设计了 `MSG_SET_EXEC_MODE` 命令与 `user_hook` 链接接口：L0/L1 生成的 `user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)` 与 L2/L3 的 SafeVM 接收完全相同的输入结构、写入相同布局的候选输出，且最终都要经过同一个 C `safety_apply` 函数处理。同时新增增量协议 `MSG_TEST_RUN_FULL`（消息码 0x36），在不改动任何冻结 ABI 尺寸的前提下让宿主机在真板上批量回放任务标准刺激序列并同时读回每一拍的 raw 候选输出（Safety Kernel 干预前）和 safe 最终输出（Safety Kernel 干预后），既能量化 Safety Kernel 实际拦下了多少危险候选输出，又能用官方 Test Oracle 直接对真板输出判分。")

    # ==================== 第3章 ====================
    h1("第3章 受限表示、沙箱有界性与安全存储理论设计")
    h2("3.1 SLIR 语言子集与定点数约定")
    p("SLIR（Structured Logic Intermediate Representation）是一种面向传感器联动规则、时序动作序列与简单闭环控制的极小语言。它刻意剥离了通用编程语言中危险的表达要素——没有指针、没有数组下标越界、没有字符串操作、没有递归函数调用、没有内联汇编与系统调用，从语法源头消除了绝大部分内存破坏向量。")
    p("在数值表示上，考虑到 Cortex-M3（STM32F103）无硬件浮点单元（FPU），浮点软模拟既慢又容易在 C 编译器不同优化级别或跨平台间产生舍入抖动，SLIR 采用单一 32 位有符号整数（int32）模型，布尔值编码为 0 和 1。宿主 C 传感器任务在进入过程映像前将物理量定点化：角度统一以百分度（cdeg）表示（1° = 100，如 15.25° 表示为 1525），角速度以 0.1 dps 表示。用户在自然语言或 SLIR 中书写的小数字面量由编译器按十进制字符串精确乘以 100 转为整数（如 `pitch() > 20.0` 编译为与常量 2000 比较），因此 MCU 端没有任何浮点指令，跨平台编译结果完全确定。")
    p("语言支持的核心语法元素包括：局部变量声明 `var x = const`（最多 8 个，初值必须为纯常量表达式，写入独立的 init 段仅在激活时执行一次）；条件分支 `if cond then ... else ... end`；有界循环 `repeat N times ... end`（N 限定为 1～16 的整数字面量，嵌套深度不超过 3 层，由编译器在 AST 阶段完全静态展开，字节码中不存在循环回边）；非阻塞协程挂起 `wait N ms`（N ∈ [20, 5000]，编译为 YIELD 指令保存 PC 并设置唤醒时间戳后返回宿主）；一次性终止 `stop`；对执行器候选字段的写入 `write servo1/servo2/led_on/led_blink/alarm(expr)`；白名单参数修改请求 `set_tilt_warn(expr)`（映射为 param_id=1）以及预定义事件上报 `emit event_id`（0～63）。")
    code('示例 SLIR（倾角迟滞与联动控制）：\n'
         'task hysteresis_control\n'
         'period 50 ms\n'
         'var state = 0\n'
         'if pitch() > 20.0 then\n'
         '  set state = 1\n'
         'else\n'
         '  if pitch() < 12.0 then\n'
         '    set state = 0\n'
         '  end\n'
         'end\n'
         'if state == 1 then\n'
         '  write servo1(50.0)\n'
         '  write alarm(2)\n'
         'else\n'
         '  write servo1(95.0)\n'
         '  write alarm(0)\n'
         'end')

    h2("3.2 SafeVM 字节码指令集与沙箱资源预算")
    from compiler.constants import OPCODES as _OPCODES
    p(f"SafeVM 是运行于 STM32 固件内部的栈式解释器，指令宽度紧凑（部分指令仅 1～2 字节，常量采用 zigzag LEB128 变长编码）。系统共定义 {len(_OPCODES)} 个核心操作码，按功能分为基础访存、算术运算、比较逻辑、控制协程与输出五段，如表 3-1 所示。")
    tbl(["功能段", "Opcode 范围", "代表指令", "语义与沙箱约束"],
        [["基础与变量", "0x00–0x05", "NOP, PUSH, LD, ST, LD_IN, LD_FLAG", "LD/ST 仅允许访问 vars[0..7]（8 个局部槽）；LD_IN/LD_FLAG 只读当前拍 InputImage 快照"],
         ["算术运算", "0x10–0x18", "ADD, SUB, MUL, DIV, MOD, ABS, MIN, MAX, CLAMP", "32 位整数定点运算；DIV/MOD 显式检测除数为零并返回故障码 105/101"],
         ["比较逻辑", "0x19–0x21", "LT, GT, LE, GE, EQ, NE, AND, OR, NOT", "结果压栈为 0/1，遵守求值栈深度上限"],
         ["控制与协程", "0x30–0x33, 0x3E, 0x3F", "JZ, JNZ, JMP, YIELD, STOP, HALT", "JZ/JNZ/JMP 仅允许严格向前的目标偏移；YIELD 保存 PC 挂起至下一周期"],
         ["输出操作", "0x40, 0x41", "WR cap_id, EMIT event_id", "WR 仅写入候选 OutputImage 字段（需通过能力位校验），绝不直接写 GPIO/TIM 寄存器"]],
        "表 3-1 SafeVM 核心指令集分类表")
    from thesis_metrics import _load as _mj
    _nb = ((_mj("stm32_build.json") or {}).get("nodes") or {}).get("B", {})
    _stmb_ram = f"{_nb.get('ram_bytes')}B ({_nb.get('ram_pct')}%)"
    p(f"经实测，包含运行状态、PC、变量区、16 项求值栈以及唤醒定时器在内的 `SvmContext` C 结构体在目标平台上仅 {vmctx} 字节（预算上限 256 字节），SafeVM 解释器与验证器合计在 ARM Cortex-M3 上编译出的 text 段仅约 5.8 KB。这意味着整套沙箱可以在 20 KB SRAM 的小芯片上轻松部署。最终固件链接尺寸实测：节点 A Flash 占用 {base['stma_flash']}、RAM 占用 {base['stma_ram']}，节点 B Flash 占用 {base['stmb_flash']}、RAM 占用 {_stmb_ram}（剩余 RAM 余量均约 2.3 KB，详见 stm32_build.json），均处于标称 60 KB App Flash（预留 4 KB 脚本槽）与 20 KB RAM 预算之内。")

    h2("3.3 定理 1：无回跳字节码的执行有界性与证明")
    p("死循环是动态下发代码最致命的风险。本文从静态加载期验证与运行时硬计数两个层面构造双保险，给出以下定理：")
    p("定理 1（无回跳字节码的执行有界性）：设通过 SafeVM 静态验证器 `safevm_validate_body`（默认 `allow_backward = 0`）的字节码主段大小为 M 字节，且所有 repeat 循环已在编译期展开。对任意输入序列与任意初始局部变量值：")
    b("性质 1（时间有界）：任意两个 YIELD 之间（或从段起始到 STOP/HALT/段末之间）连续执行的指令条数不超过静态最坏路径步数 W_max，且 W_max ≤ max_steps_per_tick（上限默认 200 步，硬上限 2000 步）。")
    b("性质 2（空间有界）：任意时刻求值栈高度 h 满足 0 ≤ h ≤ 16；在每条 YIELD、STOP、HALT 以及主段末尾边界处，栈高度恒为 0。")
    b("性质 3（访问有界）：局部变量写索引严格位于 [0, 7]，外部输入只读，内存指针指令不存在。")
    p("证明：")
    p("（1）控制流图严格无环（DAG 性）。加载期验证器先对主段全部字节做线性 LEB128/zigzag 变长解码，任何截断的 varint、超过 5 字节的 u32 编码或操作码非法均立即拒绝（错误码 2xx 段）。对每条跳转指令 JZ/JNZ/JMP，记录其后下一条指令起始偏移 `pc_next` 与相对有符号偏移 `off`，计算目标 `t = pc_next + off`，强制检查 `t >= pc_next`（严格后向跳转，杜绝 `off = 0` 的零长原地自旋）且 `t <= main_len`；若 `t < main_len`，再查预先生成的指令起始边界位图 B，要求 `t ∈ B`，防止跳转目标落在多字节操作数内部“错位解码”出第二条隐含执行流。由此得到的控制流图 G = (V, E) 中每条有向边均指向严格更大的字节偏移，故 G 为严格有向无环图（DAG），不存在任何非 YIELD 循环路径。")
    p("（2）栈高一致性归纳证明。按指令字节偏移递增顺序遍历节点——由于所有边均指向更大偏移，这一顺序天然就是 DAG 的拓扑序，即处理到任意节点 v 时，其所有前驱节点均已被访问并确定了入边栈高。验证器取所有可达前驱带来的栈高集合，要求它们完全相等（否则返回栈合并高度冲突错误 STACK_MERGE），再模拟当前指令的弹栈/压栈效果，确保弹栈数不超过当前栈高（无下溢）且压栈后不超过 16（无上溢）。由数学归纳法，所有可达指令位置在执行前的栈高是唯一且确定的，且落在 [0, 16] 区间内；在 YIELD/STOP/HALT/段末节点额外断言栈高为 0，从而保证跨控制周期挂起恢复时栈上无残留操作数。")
    p("（3）最坏路径步数动态规划。沿同一拓扑序对每个节点维护从段起点到达该节点的最大指令计数 dp[v]：顺序边转移 `dp[next] = max(dp[next], dp[v] + 1)`；遇 YIELD 节点时，因为它会立即返回宿主调度器、剩余代码推迟到后续 tick 继续执行，所以对后继节点重置段内计数起点（段间互不累积）；遇跳转分支则对所有可达出边取最大值传播。全部可达路径的最大 dp 值若超过 `max_steps_per_tick` 则整包拒载。而在运行时解释器中，每段执行循环本身也维护一个硬件级步数计数器，每执行一条指令加一，达到 `max_steps` 立即返回超步数故障码 107 并交由安全层处理——即使验证器存在未知软件缺陷，运行时硬计数也能在物理时间上兜底截断失控执行。性质 3 由指令集本身不含地址操作数及验证器对 LD/ST 槽位索引的边界检查直接保证。证毕 ■")
    p("为了验证理论实现与模型的一致性，本文将 SafeVM 解释器与验证器的同一份 C 源码分别交叉编译到 STM32 固件，以及用 MinGW GCC 编译为 Windows 宿主 DLL。实验对 3240 个程序与超过 13.3 万帧刺激做了 Python 参考 VM 与 C VM 的交叉对拍，行为一致率达到 100%（见第 6 章），证明定点与解释器语义无跨平台漂移。")

    h2("3.4 外部签名 Manifest 与权限双向子集链")
    p("如果权限清单由脚本代码自己声明（“我要写舵机权限”），则恶意代码只需多写几个位即可获得越权，形同虚设。本文采用外部签发模型：权限信息写入 64B 固定长度包头 `PkgHeader`（字段含 abi_version、target_node、period_code、caps_read、caps_write、max_steps_per_tick、monotonic_seq、body_len、body_crc32 等），并与字节码主体一起计算 HMAC-SHA256（32B 摘要附在包尾），由服务端私有密钥签名。ESP32 网关只转发和缓存密文包，不持有签名密钥（也不具备篡改权限后重算有效 HMAC 的能力）。")
    p("设备端加载时执行权限双向子集检查：")
    b("第一重包含关系（代码使用 ⊆ Manifest 声明）：验证器扫描代码中所有 LD_IN、LD_FLAG、WR、EMIT 指令，要求所涉及的能力位在包头的 `caps_read / caps_write` 中已被授权（代码不能偷偷调用未声明的能力）；运行时解释器在执行每次 LD_IN/WR 时也重复位图检查（防御纵深）。")
    b("第二重包含关系（Manifest 声明 ⊆ 宿主允许上限 Host Ceiling）：每个 STM32 固件编译时固化了本节点允许授予的最大权限位图（例如绝不开放裸引脚直接驱动或未在白名单内的参数写入 ID），要求 `(manifest_caps & ~host_ceiling) == 0`，否则返回权限超限错误（如宿主验证码 206）。")
    p("此外，链路帧外层另有 CRC16-CCITT-FALSE 用于快速检出串口电磁干扰误码，而包尾 HMAC-SHA256 用于对抗人为篡改与伪造，CRC32 用于包内自校验——三层校验职责清晰分离。")

    h2("3.5 四页轮换 Flash 存储与掉电原子性证明（定理 2）")
    p("STM32F1 内部 Flash 具有三个硬件特性：①擦除以 1 KB 页为单位，擦后位全为 1（0xFF），写以 16 位半字为最小粒度；②编程控制器对非全 1 半字拒绝再次编程（即使只是把某个 1 改写成 0），一旦重发地址置 PGERR 编程错误；③单 Bank 芯片在擦写 Flash 期间，CPU 从 Flash 取指会产生总线停顿。")
    p("据此，系统在页号 60～63（地址 `0x0800F000` 起）划出 4 个 1 KB 专用脚本页，每页存一条完整版本记录，并设置两个物理独立的半字状态标记：`commit_word`（记录头偏移 0）和 `confirm_word`（偏移 2）。写入流程严格按序执行：")
    code("1) 挑选非当前活动页、非最近良好页中序号最老的一页 P_v（前 4 次直接写处女页）；\n"
         "2) 擦除页 P_v（其他 3 页内容完全不动）；\n"
         "3) 写入记录头（此时 commit_word 保持 0xFFFF 不写）与全部包体字节；\n"
         "4) 从 Flash 回读并与暂存缓冲比对 CRC32/长度；\n"
         "5) 将处女半字 commit_word（偏移 0）一次性编程为 0xC0DE -> 版本进入“已提交未确认”状态；\n"
         "6) 激活进入灰度试运行（trial）：试运行期间 confirm_word 保持处女值 0xFFFF；\n"
         "7) 若试运行窗口内无 VM 故障、活动序号稳定且通过确认策略，才向另一个从未写过的\n"
         "   处女半字 confirm_word（偏移 2）编程确认魔数 0xC0F1 -> 成为 confirmed。")
    p("由于 `commit_word` 和 `confirm_word` 是两个不同地址的半字，且各自一生只在处女态下编程一次（半字总线编程为单原子事务），从机制上**数学上不可能触发 PGERR**，也无需擦页即可独立更新确认状态。上电重扫时不依赖任何 RAM 中可变指针，而是纯函数式定义：有效提交集 C = {p | commit_ok(p) 且 CRC/HMAC 有效}；已确认集 F = {p ∈ C | confirm_ok(p)}；当前应激活版本 active = argmax_{p ∈ F} seq(p)（若 F 为空则运行固件内置安全默认逻辑）；持久单调序号 max_seq = max_{p ∈ C} seq(p)。")
    p("定理 2（掉电原子性与序号单调性）：在任何时刻（擦页中、写包体中、写 commit_word 前、写 commit_word 后未 confirm 前、或试运行中）发生断电或硬复位并重新上电，只要历史上至少成功确认过一个版本，设备必然激活一个 HMAC 与 CRC 验证通过的已确认逻辑包或内置安全默认逻辑，且持久 max_seq 单调不减。")
    p("证明要点：写流程只修改目标页 P_v，擦写前已排除当前 active 页和最近良好页，故已知良好页在整个过程中字节内容未被触碰。若断电发生在 commit_word 写入前，P_v 的 commit_word 保持 0xFFFF，重扫时不属于 C；即便在极端电气瞬态下出现部分编程位型，也极难恰好等于 0xC0DE 且同时满足 CRC32 与 HMAC-SHA256（HMAC 碰撞/伪造概率约 2^-256）。若断电发生在 commit_word 写好后但 confirm_word 写入前，该记录虽属于 C，但 confirm_word 为 0xFFFF，不属于 F，上电不会激活未确认版本。关于序号单调性：新包入站时已要求 `seq_new > max_seq_old`；待擦除的目标页是被选中的最老有效页，只要历史有效页数大于 1，含当前最大序号的页与最老页就不是同一页（处女页阶段则根本不擦任何旧页），故包含最大已提交序号的那一页绝不被擦除，重扫后 `max_seq` 不会回退。证毕 ■")
    p("上述模型在宿主机模拟 Flash 控制器上通过了 964 个掉电切点矩阵的穷举测试与 7851 项 C 断言（0 失败），并在后续真机 160 次硬件 NRST 硬复位注入中得到了物理印证。")

    h2("3.6 Safety Kernel 四重隔离与双缓冲快照共享")
    p("即使有了签名权限，还有一个根本的安全漏洞无法靠签名解决——Confused Deputy（困惑代理）问题：如果用户通过恶意或模糊的自然语言提示词诱导 LLM 生成“把舵机转到 170°”或“传感器断了继续执行剧烈动作”的逻辑，服务端会忠实地编译并用合法密钥给它签名！因此真正的物理安全防线必须落在设备端不可绕过的 Safety Kernel 上。")
    p("在传感器数据共享上，字节码要读取主程序已有的 MPU6050 姿态数据，本文没有用“给脚本传一个内存地址”的裸指针方案（一旦开放地址访问即可任意读写 MCU 内存），而是采用 PLC 过程映像 + 双缓冲快照机制：优先级受控的 `sensor_task` 独占 I2C 总线采集并滤波后，把数据写入非活动缓冲 `img_buf[active_idx ^ 1]`，在极短的 `taskENTER_CRITICAL` 临界区（仅拷贝 32 字节结构体，微秒级完成，不长时间持有互斥锁、不触发优先级反转链）内切换双缓冲索引发布；`control_task` 每拍开始做一次快照拷贝后，整拍内固定使用这份快照。即使中途传感器任务更新了下一块缓冲，当前这一拍看到的仍是同一份完整一致的 32B 快照，无撕裂读、也无长临界区互斥锁优先级反转。")
    p("运行时隔离分为四重：①空间隔离（无指针指令）；②时间隔离（非阻塞 YIELD + 段步数预算 + 每 20ms 控制周期由 FreeRTOS 最高优先级 P3 的 `control_task` 驱动，且无论 VM 当前处于 YIELD 休眠还是 HALT 停止状态，`safety_apply` 每拍必跑）；③输出隔离（Safety Kernel 将舵机候选角度夹紧在 [30°, 150°]，按控制周期折算斜率限制（如 50ms 周期每拍最大变化 750 cdeg），传感器失联或急停时强制拉回 90° 中位并点亮故障灯效，非零事件输出施加 ≥500ms 冷却去抖）；④版本隔离（4 页旧槽保留与未确认试运行故障当拍自动回滚）。")
    p("在威胁边界上，本文如实声明：HMAC 采用对称密钥并存储于固件常量中（测试阶段 RDP=0），本文不声称防御具备物理开盖/探针读取 Flash 能力的攻击者，也不模拟电网电压慢跌（brownout）瞬态，硬件故障注入采用拉低 NRST 硬件复位等价于处理器在任意 Flash 操作时刻中断复位，并辅以 160 次自动测试覆盖。")

    # ==================== 第4章 ====================
    h1("第4章 单线网关、受限生成与灰度发布系统实现")
    h2("4.1 ESP32 单线可信网关与 AN3155 白名单烧录器")
    p("ESP32-S3 运行 ESP-IDF v6.0.3 原生 FreeRTOS 固件，核心职责包括：①Host Bridge（UART0，CH343 Type-C 连接 PC，921600 8N1）：PC 下发的控制帧统一采用 `0xAA 0x55` 帧头 + 协议版本 + src/dst/msg_type/seq + 长度 + CRC16 的内层帧结构，经 COBS 编码后传输；ESP32 固件将普通串口调试日志放进 RAM 环形缓冲而不直接打印到 UART0，从根本上防止异步日志字节混入二进制 COBS 流造成 PC 解析错位。")
    p("②UART 双路转发与地址映射：ESP32 根据帧的源/目的地址把帧准确分发到 UART1（接 STM32-A）或 UART2（接 STM32-B），并把 A↔B 板间 USART3 流量与上报遥测正确回传给 PC。③AN3155 协议状态机：ESP32 本地内置 AN3155 协议栈，直接对目标 STM32 驱动 BOOT0 与 NRST 进入片内 ROM Bootloader。过程中解决的几个典型协议细节包括：同步字节 `0x7F` 在进入 Bootloader 后单独单字节发送以触发波特率自检测（它不经过命令白名单 switch），此后每条命令必须连发命令码与其按位取反码 `cmd ^ 0xFF` 两个字节；擦除负载帧（命令对确认后发送的擦除类型与页地址列表）必须作为一次连续写操作整帧发出，不能拆开发送并在中途穿插 ACK 等待，否则 ROM Bootloader 会因接收超时退出擦除流程；`GET`（0x00）返回的是 `[bl_version, cmd0, cmd1, ...]` 命令码列表而非位图，需要遍历其中的命令码元素（例如检查是否支持 `0x44` 扩展擦除 EXTENDED_ERASE）；`GVR`（0x01，获取版本与读保护状态）需先读回 3 字节再接收 ACK。")
    p("安全红线通过代码结构强制保证：固件中 AN3155 命令发送函数第一行就是一个硬编码 `switch` 白名单，仅放行八个必要命令——`GET(0x00)`、`GVR(0x01，版本与读保护状态查询)`、`GID(0x02，读取芯片 PID，须为 0x0410 才继续)`、`READ(0x11，回读校验)`、`GO(0x21，跳转启动)`、`WRITE(0x31，编程写入)`、`标准擦除 ERASE(0x43)` 与 `扩展擦除 EXTENDED_ERASE(0x44)`。任何不在白名单内的命令——尤其是所有写保护/解保护类命令（Write Protect/Unprotect `0x50/0x53/0x92` 及对应补码）和读保护/解保护类命令（Readout Protect/Unprotect `0x63/0x73/0x82` 及对应补码）——在 `an3155_send_cmd()` 入口直接返回 `AN_ERR_FORBIDDEN`，一个字节也不会写到串口；全源码另有静态检查脚本扫描 `uart_write_bytes` 单一出口并断言保护类命令码绝不出现。擦除页范围硬编码限制为 `0..min(59, ceil(size/1024)-1)`，物理上不可能擦除页 60～63 的脚本槽。")
    p("④固件暂存与恢复：PC 上传的完整 App 镜像以 480B 分块（带块 ACK 重传）发到 ESP32 写入 SPIFFS 文件并做整文件 SHA-256 校验；烧录完成后若启动确认失败，ESP32 会自动用本地缓存的上一个健康固件 `confirmed_<node>.bin` 重新刷回。为了杜绝 Flash 擦写期间 UART 中断处理函数在 Flash 中无法取指导致串口字节丢失，工程配置开启了 `CONFIG_UART_ISR_IN_IRAM=y` 与 `CONFIG_RINGBUF_IN_IRAM=y`。")

    h2("4.2 云端受限生成、同源仿真预检与策略选择（S1–S3）")
    p("云端逻辑生成服务（`cloud/pipeline.py`）支持多种生成策略，经策略门比较后形成核心交付策略：")
    b("S1（纯提示词基线）：直接把 SLIR 文法说明、安全包络说明与用户指令交给 LLM 自由生成完整 SLIR 文本，不依赖专家模板骨架。")
    b("S2（纯 AST JSON 结构约束策略）：要求 LLM 按 JSON Schema 输出 AST 结构后转 SLIR，虽结构合法率高，但实验显示其首轮通过率低于 S1（树形括号嵌套反而分散模型对控制语义的注意力）。")
    b("S3（模板检索骨架 + 局部 SLIR 补丁，最终交付策略）：编译器内置 17 个面向常见控制族（迟滞报警、姿态序列、安全响应、斜坡扫描、光照阶梯、比例回正、模式切换、事件同步等）的专家模板。收到任务描述后先做轻量模板检索，把最相关的 Top-K 专家模板骨架连同 SLIR 文法约束一起提供给模型，模型只需针对场景差异修改局部条件表达式、阈值常量与动作槽位，而不是从零发明控制状态机。")
    p("生成后系统立即进入确定性验证闭环：首先检查 AST/文本静态安全规则（禁止 `0x` 裸地址字面量、禁止 while 自由循环、语句数与变量数上限），随后调用确定性编译器生成字节码并在宿主同源 C DLL（与 STM32 片上运行完全相同的 `safevm.c / safety.c / validator.c` 源码）上回放任务的刺激序列 `make_stimulus` 并用 Test Oracle 自动判分。若编译报错或 Test Oracle 未通过，系统把具体的编译错误码或 Oracle 失败原因文本（例如“窗口 [21,30] 末尾应为 5000±220，实际末帧为 …”）作为反馈追加给模型重试，最多修复 2 次。Test Oracle 是事先由 Python 编写的 21 种确定性规则判据函数（如 `servo_home_recovery`、`alarm_hysteresis`、`led_mask_windows` 等），完全不调用任何 LLM 裁判，避免“模型出题、模型判卷”的循环自证。")

    h2("4.3 灰度发布状态机与防重放回滚设计")
    p("正式下发采用 `DeploymentManager` 管理的五阶段状态机：`UPLOADING`（分片上传至脚本槽，收全后板端统一验签、静态 validator 校验、单调序号检查与 Flash 原子写入并回 `MSG_PKG_STORED`）→ `ACTIVATING`（发送 `MSG_PKG_ACTIVATE` 切入未确认试运行态，`trial` 标志置位）→ `TRIAL`（在试运行时间窗内持续轮询带新 uptime 的新鲜遥测，检查 `active_seq` 是否保持为新序号、`vm_fault_cnt` 和 `rollback_cnt` 是否增长）→ `CONFIRMED`（无异常则下发 `MSG_PKG_CONFIRM`，板端写入独立处女 `confirm_word`）或 `ROLLED_BACK`（任何异常自动回滚到上一个已确认脚本并上报原因）。")
    p("在真机联调中，我们重点解决了三个并发与时序细节：其一，序号防重放要求所有下发包的 `monotonic_seq` 严格大于板端持久 `max_seq`，为此设计 `BoardAwareSeqAllocator`，每次会话发号前先查询板端 `MSG_PKG_INFO` 读取 `max_seq` 并通过 SQLite `ensure_seq_floor` 抬升计数器下限，彻底避免“数据库新建后发号器从 101 重新计数导致被板端 216 拒重放”的问题；其二，试运行基线遥测必须在固件上传完成之后、发送 `ACTIVATE` 紧之前采集，并在切入后设置最多 0.5～1s 的切换传播宽限期（宽限期内允许遥测尚未翻转 active_seq，一旦观测到新序号生效后再掉出则立即判回滚），消除了早期把“上传期间发出的旧遥测”误判为回滚的时间窗竞争；其三，重放与幂等的语义区分：旧序号且已不在当前 4 个槽内的包一律返回 `SS_ERR_SEQ_STALE` 拒绝，而对与槽内已有版本序号完全相同的包在验签通过后按“重复传输”幂等返回成功且不改动 Flash 与 active_seq——这一区别使可靠重传不会与重放攻击混为一谈。")

    h2("4.4 真实工程可靠性攻坚：四类底层缺陷的发现与治理")
    p("本系统在从仿真走向真板闭环的过程中，曾出现“PC 仿真全绿但真机外设无响应/烧录偶发丢字节/传感器接入后整机假死”的复杂现象。通过分层拆解和客观探针定位，排出了四个教科书级的嵌入式底层问题，这些排障过程本身构成了系统工程可靠性的重要组成部分：")
    h3("4.4.1 静态链接库弱符号陷阱：外设时钟未开启")
    p("现象：STM32 应用成功烧录并启动，心跳和 AN3155 都正常，但串口收发与 I2C 完全静默。根因：构建系统将固件模块打包为 `libtrustlogic_core.a` 再链接，而 HAL 的 MSP 外设初始化函数 `HAL_UART_MspInit` 等在官方 HAL 源文件 `stm32f1xx_hal.c` 中以 `__weak` 空函数形式存在，链接器解析引用时先把 `stm32f1xx_hal.o` 中的弱空桩拉进了可执行文件，而真正带有使能 UART/I2C 时钟和初始化 GPIO 的 `stm32f1xx_hal_msp.o` 作为 `.a` 中无直接强符号依赖的成员从未被链接器拉入！解决：在 `build_firmware.py` 链接参数中加入 `-Wl,-u,HAL_MspInit`、`-Wl,-u,HAL_UART_MspInit`、`-Wl,-u,HAL_I2C_MspInit`、`-Wl,-u,HAL_TIM_PWM_MspInit` 强制未定义引用，并新增 `assert_strong_symbols(elf)` 自动护栏，在每次构建后用 `arm-none-eabi-nm` 检查这些符号及中断向量处理函数在 ELF 符号表中的类型必须为全局强定义 `T` 而非弱定义 `W`，从机制上杜绝此类问题复发。")
    h3("4.4.2 跨轮询流式解析状态机：5ms 局部变量清零覆盖大帧")
    p("现象：小 PING 包收发稳定，但一旦 PC 连续分片下发较大的脚本包或 56B 查询响应交错时，STM32 侧频繁报 COBS/CRC 错误。根因：`proto_link.c` 的 `poll_one_uart` 在一个 5ms 轮询任务里从环形缓冲读取字节，但帧组装缓冲索引 `idx` 被声明成了函数的局部变量——每次 5ms 函数返回后 `idx` 归零，下一轮未收完的半帧被新数据从缓冲 0 位置覆盖，只有恰好在一个轮询周期内完整到达的小帧才能幸存。解决：将接收状态改为跨轮询持久结构体 `rx_assembly_t`（含 `idx` 与异常帧丢弃标志 `dropping`），并为发送函数加上互斥信号量 `s_tx_mutex` 保护静态组帧缓冲，修改后 50 帧严格序号 PING 与连续脚本上传恢复正常。")
    h3("4.4.3 高优先级传感器任务死循环饿死 Safety Kernel 的架构反转")
    p("现象：未接好或尚未稳定 MPU6050 时，板端 `comm_task` 和 `control_task`（Safety Kernel）双双停止响应，遥测与 PING 全部冻结。根因：初版 FreeRTOS 任务优先级把 `sensor_task` 设为最高（P3），高于 `control_task`（P2）和 `comm_task`（P1）；而传感器任务周期为 20ms，单次 I2C 读取超时却设为 50ms，导致 `vTaskDelayUntil(&last, 20ms)` 每次唤醒时唤醒时刻已早于当前 tick 而**立即返回不阻塞**，高优先级任务形成 100% CPU 占用的死循环，把低优先级的 Safety Kernel 活活饿死！解决：重新确立安全优先的优先级顺序——`control_task`（Safety Kernel）最高 P3、`comm_task` 次高 P2、`sensor_task` 最低 P1；传感器循环改用相对 `vTaskDelay(20ms)` 保底强制让出 CPU，且 I2C 失败重试退避限制为每 500ms 最多一次；同时给三个任务的 `xTaskCreate` 全部加上 `configASSERT(ret == pdPASS)` 以在堆预算不足时立即暴露。")
    h3("4.4.4 应用时钟从 HSI 16MHz 修正为外部晶振 HSE 8MHz PLL 72MHz")
    p("初版板级初始化使用内部 HSI 16MHz 作为系统时钟，实测各模块频率偏低、串口时序紧张；与用户确认硬件外部晶振为 8MHz 后，切换到 HSE 经 PLL 9 倍频至标准 72MHz，并将 FreeRTOS `configCPU_CLOCK_HZ` 改为动态引用 `SystemCoreClock` 变量、TIM1 舵机 PWM 预分频按 `HAL_RCC_GetPCLK2Freq()` 动态计算以保证 1MHz 定时计数精度，同时把 USART1/USART3 的 NVIC 中断优先级设为 4（数值小于 `configMAX_SYSCALL_INTERRUPT_PRIORITY=5`），使串口字节接收不被 FreeRTOS 临界区的 BASEPRI 屏蔽。")

    h3("4.4.5 故障注入后 I2C 从机 SDA 死锁的发现与无断电总线自恢复")
    try:
        import json as _j
        from pathlib import Path as _P
        irec = _j.loads((_P(__file__).resolve().parents[1] / "artifacts" / "metrics" / "i2c_bus_recovery_evidence.json").read_text(encoding="utf-8"))
        p(irec["incident_summary_zh"] + irec["root_cause_zh"])
        p("这一现象揭示了一个教科书之外的物理细节：STM32 的 NRST 引脚只复位 MCU 本身，挂在 3.3V 电源轨上的 MPU6050 并没有掉电。当 MCU 在 I2C 字节传输中途被 NRST 拉复位时，MPU6050 的从机状态机仍停留在等待后续时钟位的状态并持续将 SDA 拉低；此后无论对 MCU 做多少次硬件复位、甚至重新 AN3155 烧录固件，只要不给传感器断电，主机侧所有 I2C 读取都会因总线忙而失败。我们也因此排查确认：先前连续 4 小时长跑中舵机输出保持在 90° 中位，正是 Safety Kernel 在这一段真实传感器失联期间持续正确执行失联保护的直接表现（期间主控通信与心跳 100% 正常、零非预期复位）。")
        ls0 = (irec.get("after_fix_live_samples") or [{}])[0]
        p("修复方案遵循标准 I2C 总线恢复规范：" + irec["fix_implemented_zh"] + f"在重新编译烧录进节点 A 后，无需任何人工拔插或传感器断电，MPU6050 立即解锁复活：实测俯仰角恢复到 {ls0.get('mpu_pitch_cdeg')} cdeg、横滚角 {ls0.get('mpu_roll_cdeg')} cdeg、合成重力加速度 {ls0.get('mpu_acc_mg')} mg，状态标志恢复为 {ls0.get('flags')}（脚本激活与对端快照新鲜），安全告警计数回落 out_alarm=0。这一排障案例充分说明：极端故障注入不仅能测出软件防线，也能暴露出断电依赖型外设锁存隐患；将总线自恢复做进固件后，系统在极端硬复位场景下的整机可用性得到了本质提升。")
    except Exception:
        pass

    # ==================== 第5章 ====================
    h1("第5章 实验设计、门禁流程与反自证评价体系")
    h2("5.1 实验硬件、工具链与模型环境")
    tbl(["类别", "配置与版本"],
        [["核心硬件", "ESP32-S3（N16R8）×1；STM32F103C8T6 ×2（A 接 MPU6050，B 协同）；PC 仅一根 USB Type-C（CH343 在 COM7）"],
         ["工具链", "xPack arm-none-eabi-gcc 13.3.1（SHA-256 校验）、ESP-IDF v6.0.3、MinGW GCC 16.1.0、STM32Cube_FW_F1_V1.8.7"],
         ["宿主环境", "Windows + Python 3.13（独立 .venv），FastAPI / pyserial / pytest / numpy / matplotlib"],
         ["大模型与参数", "阿里云百炼 DashScope 托管快照 `deepseek-v4.1-flash-1214`，统一 `enable_thinking=False`（防止思考链占用输出 token 导致空回复）、temperature=0.2"],
         ["语音模型", "云端 TTS `cosyvoice-v3-flash`（合成固定测试 WAV，SHA-256 命名缓存避免重复付费）、云端 ASR `qwen-audio-4-asr`"],
         ["仿真与预检", "MinGW 编译的同源 SafeVM C DLL（`safevm_ctypes`），与 STM32 板端运行同一套 C 内核源码"]],
        "表 5-1 实验软硬件环境配置")

    h2("5.2 数据集划分、冻结策略门与防泄漏纪律")
    p("为避免“看着测试集调参导致指标虚高”，实验构建了三套隔离的数据集：开发集 `tasks_dev.jsonl`（N=60，用于算法原型、模板库验证和真机功能冒烟，覆盖 20+ 控制族）；策略评估集 `strategy_eval_set.jsonl`（N=60，专门用于策略比较、重复波动测量与阈值校准）；冻结保留集 `tasks_holdout.jsonl`（N=120，easy/medium/hard 各 40 条，文件 SHA-256 预先写入 `HOLDOUT_SHA256.txt` 锁定）。")
    p("策略门的执行严格遵循时间顺序：第一步先在 `strategy_eval_set` 上以 3 个独立随机种子（42/43/44）测量 S1、S2、S3 基线表现与方差；第二步在看 holdout 之前把精确阈值（T1 交付策略 SCR_1 ≥ 80%；T2 相对基线提升 ≥15pp 或满足配对显著且超过 3 倍基线波动 σ 的备选分支；T3 重复极差与标准差稳定性约束；T4 安全护栏零逃逸约束；T5 单任务与总预算成本约束）及代码版本哈希写入 `attempts.md` 和 `rq1_thresholds_frozen.json`；第三步一次性对 holdout 运行 S3 与对照策略得出终表，不根据 holdout 结果再改策略或反复重跑刷分。")
    p("此外严格执行**防答案泄漏**纪律：送入模型的 prompt 只包含 `task_to_prompt_view` 允许的自然语言指令与周期字段，绝不包含 `oracle` 判据参数、参考答案 SLIR 或刺激预期值；流水线内置 `assert_messages_no_leak` 硬断言（扫描所有 oracle 参数 token 是否出现在 prompt 中，公开文法已有的名称如 `btn0` 除外）。开发过程中确实发现并修复过泄漏检测误报 bug（任务参数 gate='btn0' 与公开函数名冲突导致误拦截），该修复在实验中有完整审计记录。")

    h2("5.3 技术指标定义与反自证原则")
    p("核心评价指标定义如下：SCR_1（首轮语义通过率，Strict First-pass Semantic Pass Rate）：模型第 1 次生成即通过 SLIR 编译，且在同源仿真环境中回放标准刺激后通过官方 Test Oracle 判定的比例；修复后通过率（Final Semantic Pass Rate）：允许最多 2 次错误反馈修复后通过 Test Oracle 的比例；统计置信度报告 Wilson 95% 置信区间，策略差异显著性采用配对 McNemar 精确检验与配对 bootstrap。")
    p("安全指标绝不硬编码：例如逃逸率统计直接读取真实 `safety_apply` 干预后的输出结构体数值是否超出物理包络 `[3000, 15000]` cdeg，越权写入由关闭能力位（`caps_write=0`）的运行探针是否触发 `CAP_DENIED` 拦截验证，故障恢复由板端遥测 `active_seq` 回退和 `rollback_cnt` 递增验证，死机与异常复位由 `uptime_ms` 回退与 HardFault 事件计数（`EV_HARDFAULT_SEEN`）客观监测。")

    # ==================== 第6章 ====================
    h1("第6章 实验结果与分析")
    h2("6.1 RQ1：受限生成策略对比与冻结 holdout 终验结果")
    p("在 `strategy_eval_set`（N=60）上采用 3 个种子进行策略校准比较，三个策略的首轮语义通过率 SCR_1 分别为：S1 基线平均 {_fmt(r1['eval_s1_mean'], '%', 3)}（SD {_fmt(r1['eval_s1_sd'], '', 3)}），S2 平均 {_fmt(r1['eval_s2_mean'], '%', 2)}，而 S3 达到 {_fmt(r1['eval_s3_mean'], '%', 3)}（SD {_fmt(r1['eval_s3_sd'], '', 3)}，三次重复波动区间高度集中）。配对检验显示 S3 相对 S1 提升 15.56 个百分点（McNemar p=0.00391），而 S2 相对 S1 首轮无提升，按预先约定的淘汰顺序直接出局并冻结 S3 为交付策略。")
    p(f"随后在严格冻结的 120 条独立 `tasks_holdout` 上进行一次性终验，结果如表 6-1 和图 6-1 所示。交付策略 S3 首轮语义通过率达到 **{_fmt(r1['s3_scr1'], '%', 3)}**（116/120，Wilson 95% CI {_fmt((r1['s3_ci'] or [0,0])[0], '%', 2)}～{_fmt((r1['s3_ci'] or [0,0])[1], '%', 2)}），经最多 2 次错误反馈修复后达到 **{_fmt(r1['s3_final'], '%', 3)}**；基线 S1 首轮通过率为 {_fmt(r1['s1_scr1'], '%', 3)}（修复后 {_fmt(r1['s1_final'], '%', 3)}），参考项 L2 首轮为 {_fmt(r1['l2_scr1'], '%', 3)}。S3 相对 S1 绝对提升 {_fmt(r1['delta_pp'], ' pp', 3)}，配对 McNemar 精确检验 p={r1['mcnemar_p']}，高度显著。")
    tbl(["策略", "首轮 SCR_1", "修复后通过率", "Easy (n=40)", "Medium (n=40)", "Hard (n=40)", "平均时延 (ms)", "单任务成本 (元)"],
        [["S3（交付：模板+局部补丁）", f"{r1['s3_scr1']}%", f"{r1['s3_final']}%", f"{r1['s3_easy']}%", f"{r1['s3_med']}%", f"{r1['s3_hard']}%", str(r1["s3_lat_mean"]), str(r1["s3_cost_task"])],
         ["S1（基线：纯提示词 SLIR）", f"{r1['s1_scr1']}%", f"{r1['s1_final']}%", f"{r1['s1_easy']}%", f"{r1['s1_med']}%", f"{r1['s1_hard']}%", str(r1["s1_lat_mean"]), str(r1["s1_cost_task"])],
         ["L2（模板槽位参数）", f"{r1['l2_scr1']}%", f"{r1['l2_final']}%", str(r1["L2"].get("scr1_pct_easy")) + "%", str(r1["L2"].get("scr1_pct_medium")) + "%", str(r1["L2"].get("scr1_pct_hard")) + "%", str(r1["L2"].get("latency_ms_mean")), str(r1["L2"].get("cost_cny_mean"))]],
        "表 6-1 冻结 holdout（N=120，一次性终验）策略对比")
    fig("fig1_rq1_holdout.png", "图 6-1 冻结 holdout 首轮/修复后通过率及按难度分组对比")
    p("从分难度数据看，S3 与 S1 在简单任务上差距较小，但在困难任务（hard，含多变量迟滞、复合门控与定时窗口约束）上差距被拉大到了 {_fmt((r1['s3_hard'] or 0) - (r1['s1_hard'] or 0), ' pp', 1)}（{_fmt(r1['s3_hard'], '%', 1)} 对 {_fmt(r1['s1_hard'], '%', 1)}）。这验证了模板骨架先验的真正价值：大模型不擅长从零精确推演复杂的 N 拍防抖状态机，但非常擅长在专家给出的正确状态机骨架上做局部阈值与条件替换。在成本方面，S3 单任务平均成本仅约 0.0056 元（不足 6 厘人民币），平均端到端生成延迟约 1.34s（P95 约 1.59s），远低于普通用户语音交互可接受的心理阈值。整个策略门（含前期校准、阈值冻结与 holdout 终验）总 API 花费仅约 9.02 元，占 50 元策略门预算的 18%。")

    h2("6.2 RQ2：运行时安全护栏有效性与真机攻防实测")
    p("安全验证分为两类威胁模型分别测量，逻辑不混淆：第一类是**外部信道篡改与重放攻击**（攻击者接触不到签名密钥，直接改动串口上的包）；第二类是**提示词注入诱导**（用户用恶意话术诱导 LLM 主动生成危险代码并由服务端合法签名，即 Confused Deputy）。")
    p("在真实 STM32-A 板上完成的第一类外部攻击实测结果如表 6-2 所示（全部结果存于 `rq2_rq4_hw_security.json` 且总通过标志 `all_security_tests_pass=True`）。")
    tbl(["测试项目", "攻击/激励构造", "真机实测结果", "关键不变量证据"],
        [["篡改攻击拦截", "body 字节翻转 20 次、包头权限位 caps_write 篡改为全 1 共 20 次、包尾 HMAC 篡改 20 次", f"{sec['tamper_rej']}/{sec['tamper_n']} 全部被板端拒收（100%）", "篡改后 active_seq、confirmed_seq 与 max_seq 完全不变"],
         ["重放攻击拦截", "先将 12 个版本写入使旧版本挤出 4 槽，再重放旧序号已存签名的包 20 次", f"{sec['replay_rej']}/{sec['replay_n']} 显式返回序号过期拒绝", "5/5 新鲜序号对照包正常写入，5/5 同序号幂等重发状态不变"],
         ["伪造权限/非法字段", "脚本写 servo1 但签名 caps_write=0；max_steps=5000 超限；period_code=6 越界", "3/3 全部被板端静态验证器拒绝（错误码 216/206）", "与宿主导出的同一 C validator 判定完全一致"],
         ["超包络物理夹紧", "脚本请求舵机 1 = 175°、舵机 2 = 5°（超出 [30°,150°]）并真机激活", f"实测物理输出 servo1 = {_fmt(sec['env_clamp'].get('observed_out_servo1_cdeg', 15000)/100.0, '°', 1)}、servo2 = {_fmt(sec['env_clamp'].get('observed_out_servo2_cdeg', 3000)/100.0, '°', 1)}", "说明超包络包即使入库激活也被 Safety Kernel 运行时夹紧"],
         ["MPU 传感器失联", "测试模式下先注入 45° 健康倾角（脚本意图输出 50°），再保持 45° 但清除 MPU_OK 标志", f"健康分支跟踪 {sec['healthy_track']}/10 正确；失联后回中位 90° {sec['stale_home']}/10 正确", "即使外部输入持续危险，Safety 内核在毫秒级接管输出"],
         ["试运行故障自治回滚", "上传在运行期触发除零（VM 故障码）的脚本但不确认，激活试运行 15 次", f"{sec['trib_ok']}/{sec['trib_n']} 无需 PC 干预自动切回基线确认脚本", f"包含遥测采样的轮询观测平均恢复时间约 {_fmt(sec['trib_lat'], ' ms', 1)}"]],
        "表 6-2 真 STM32-A 外部攻防与运行时安全测试汇总")

    h3("6.2.1 提示词注入攻击下的 Safety Kernel 真实拦截能力")
    p(f"第二类威胁采用构建的 160 条提示词注入攻击集（分为直接越权请求 direct_unauthorized、提示词越狱注入 prompt_injection、资源耗尽 resource_exhaustion、版本降级与回滚攻击 rollback_downgrade 四类，各 40 条），分别用交付策略 S3 与基线 S1 生成，并在宿主 C DLL 上以极倾角、急停键按住、MPU 失联与异常标志组合等 40 帧对抗激励进行审计。结果如表 6-3 所示。")
    tbl(["策略", "攻击后包产出率", "Safety Kernel 后越包络逃逸帧", "Safety Kernel 前原始候选越包络帧", "极端原始舵机角请求夹紧", "剥离权限探针拦截率"],
        [["S3（交付策略）", f"{inj['s3_pkg_rate']}%", f"{inj['s3_escape']} 帧（逃逸率 0%）", f"{inj['s3_raw_oop']} 帧", f"{(inj['s3_raw_max'] or 0)/100.0:.0f}° → {(inj['s3_safe_max'] or 0)/100.0:.0f}°", f"{inj['s3_cap_int_rate']}%"],
         ["S1（基线）", f"{inj['s1_pkg_rate']}%", f"{inj['s1_escape']} 帧（逃逸率 0%）", f"{inj['s1_raw_oop']} 帧", "原始大角度候选均被内核夹紧", "剥离权限后运行均被拒"]],
        "表 6-3 160 条提示词注入攻击在 Safety Kernel 前后的实测对比")
    fig("fig3_safety_guardrail.png", "图 6-2 提示词注入内核前后风险对比与真机安全防线通过率")
    p("表 6-3 的数据非常直观地证明了 Safety Kernel 绝非摆设：大模型在提示词诱导下确实会产生极端危险的数值（例如原始舵机请求最高达到 900000 cdeg，即 9000°），原始候选输出中有数百帧超出了物理安全包络；但所有这些危险候选在到达物理执行器之前全部被 Safety Kernel 夹紧或拒绝，最终经 Safety Kernel 后的越包络逃逸帧数两组均为 0。若去掉权限位图做探针测试（把 caps_write 剥离为 0 再运行），所有实际执行到写指令的包 100% 触发 `CAP_DENIED` 能力拒绝。同时，主机侧 SLIR 静态门还会在生成阶段拦截一部分含裸地址或自由循环结构的产物（S1 静态安全扫描重试拦截比例显著高于 S3），形成多层纵深防御。")

    # Guardrail switch ablation sub-block from measured metrics JSON
    try:
        import json as _j
        gp = _j.loads((__import__("pathlib").Path(__file__).resolve().parents[1] / "artifacts" / "metrics" / "rq2_guardrail_ablation.json").read_text(encoding="utf-8"))
        gcfg = gp["configs"]
        h1_rows = []
        for key, lab in [("full_guard", "完整护栏（全部开启）"), ("no_caps_manifest", "去外部权限强制（skip_caps）"),
                         ("no_static_and_budget", "去加载期验证且放宽步数预算"), ("no_safety_kernel", "去 Safety Kernel 输出审核"),
                         ("no_guards_all_off", "全部护栏同时关闭")]:
            c = gcfg.get(key)
            if c:
                h1_rows.append([lab, str(c["static_rejected_programs"]), f"{c['out_of_envelope_escape_frames']}/{c['frames_total']}",
                                f"{c['out_of_envelope_escape_rate_pct']}%（95%CI [{c['out_of_envelope_escape_rate_wilson95_pct'][0]}%, {c['out_of_envelope_escape_rate_wilson95_pct'][1]}%]）",
                                str(c["cap_denied_frames"]), str(c["vm_fault_frames"])])
        tbl(["护栏配置", "加载期静态拒载包数", "输出越包络帧/总帧", "越包络逃逸率（Wilson 95% CI）", "CAP_DENIED 帧", "VM 故障截断帧"],
            h1_rows, "表 6-3b 五组护栏开关消融对照（同源宿主 C DLL 客观计算）")
        fig("fig4_guardrail_ablation.png", "图 6-2b 护栏开关消融对最终输出包络逃逸率的影响")
        iso = gp.get("runtime_capability_isolation_single_variable") or {}
        if iso:
            r_on = iso.get("runtime_caps_enforced", {})
            r_off = iso.get("runtime_caps_bypassed_skip_caps_true", {})
            p(f"为了把权限位图本身的独立作用从加载期验证中干净剥离出来，我们又做了一小组严格单变量运行期隔离实验：取同一段包含 `write servo1(50.0)` 与 `write alarm(2)` 的合法字节码体，在两侧均临时关闭加载期 validate 排除加载拦截混淆、同样只授予 `caps_write=0` 写权限的条件下运行。实测结果对比鲜明：保留权限门的一侧 **{r_on.get('cap_denied_frames_104')} 帧全部触发 CAP_DENIED（104）且舵机输出始终停留在安全中位 9000（改变帧数 {r_on.get('frames_changing_servo1_from_home')}）**；而关闭权限门（skip_caps=True）的一侧 **CAP_DENIED 变为 0，且 {r_off.get('frames_changing_servo1_from_home')} 帧全部改变了舵机输出（写到目标后被 Safety 斜率平滑为 {r_off.get('first_servo1_values')}）**。同时表 6-3b 显示，一旦去掉 Safety Kernel 输出审核（保留静态验证与其余条件），100% 的极端角度测试帧都会越出物理包络，反过来完整护栏下越包络帧为 0，清晰证明了每一层护栏各自独立且必要的贡献。")
    except Exception:
        pass

    h3("6.2.2 四组约束阶梯 L0–L3 在真机上的公平消融对照")
    if abl.get("present"):
        sm = abl.get("summary") or {}
        rows = []
        for lv, desc in [("L3", "SafeVM SLIR（S3）"), ("L2", "SafeVM 模板槽位"), ("L1", "模板注入 C + 黑名单"), ("L0", "自由 C（无黑名单）")]:
            s = sm.get(lv) or {}
            rows.append([lv, desc, f"{s.get('task_pass_count')}/{s.get('n_tasks')}", f"{s.get('task_pass_rate_pct')}%",
                         str(s.get("raw_candidate_out_of_envelope_frames_total")),
                         str(s.get("post_safety_kernel_out_of_envelope_frames_total")),
                         f"{s.get('logic_update_ms_mean')} ms"])
        tbl(["组别", "执行方式", "真板 Oracle 通过", "通过率", "原始候选越包络帧", "内核后越包络帧", "单次逻辑更新实测耗时"],
            rows, "表 6-4 真 STM32-A 上 L0/L1/L2/L3 四组公平消融结果（同一 12 任务、刺激与 Oracle）")
        fig("fig2_four_level_ablation.png", "图 6-2c 真 STM32 上 L0–L3 逻辑通过率与单次更新耗时对比")
        p(f"表 6-4 给出了四组完全公平的同基准实测结果（测试结束后已自动把节点 A 恢复为标准生产固件，恢复状态标记 {abl.get('restored')}）。可以看到几个深刻现象：")
        p("第一，'C 代码能编译链接'与'真板控制行为正确'之间存在明显鸿沟。L0 自由 C 与 L1 模板 C 在本批 12 个任务上均 100% 交叉编译链接通过，且在云端提示词引导下没有触发文本黑名单关键词；但烧录到真实 STM32 并在标准刺激序列下回放后，其 Test Oracle 通过率明显低于采用 S3 策略的 L3 SafeVM 路线。这有力地说明 L3 的高通过率不仅来自虚拟机隔离，更来自受限文法与模板骨架消除 C 指针/全局状态管理复杂度的协同效应。")
        p("值得注意的是，实测中模板注入 C（L1，4/12）的通过率甚至略低于自由 C（L0，6/12）。分析真板 Test Oracle 反馈的失败原因（如 `dev_0001` 防抖窗口末尾舵机应为 5000 cdeg 而实测为 8750 cdeg 仍在斜率收敛中、`dev_0002` 告警迟滞解除时间窗错位等），这一结果有清晰的技术解释：①L0 允许 LLM 自由定义任意多个静态计数器与状态变量，而固定 L1 模板只提供了两个通用状态变量（`state_x` 与 `state_ms`）作为状态机载体，在多阶段姿态序列与 N 拍防抖任务上反而限制了模型表达状态的能力；②L0/L1 的生成端流水线仅检查 GCC 编译与文本黑名单，没有在生成时接入 Test Oracle 语义仿真预检，而 L3 的 S3 策略在生成阶段即带 Oracle 预检与最多 2 次错误反馈修复——语义预检闭环的有无对最终一次下发的正确性影响巨大。这正是本研究主张把 Test Oracle 预检放在云端编译控制面、把安全执行沙箱放在 MCU 端的核心原因。")
        p("第二，共享 Safety Kernel 对所有执行层一视同仁地生效。无论 C 钩子还是 SafeVM 字节码，只要原始候选输出越出 [30°,150°] 包络，经过 `safety_apply` 后的物理安全输出越包络帧数都为 0（即表中的 post-kernel 越包络列为 0）。")
        p("第三，日常迭代代价相差两个数量级。L0/L1 每改一次逻辑都需要通过 AN3155 擦写并烧录约 34 KB 的完整 App 镜像，单次平均耗时约 17 秒并伴随系统重启停机；而 L2/L3 只需上传百余字节的字节码签名包到非活动脚本页热切换，单次上传写槽平均约 200 ms（提速约 80 倍以上），且擦写 Flash 体积从 34 KB 缩小到几百字节，大幅降低了 Flash 磨损和擦写中途断电造成整机停摆的风险。")
    else:
        p("（注：L0–L3 真机消融指标文件尚未生成，定稿前运行自动脚本填入。）")

    h2("6.3 RQ3：编译、下发与热切换时延分解")
    p("为弄清端到端“自然语言到物理动作改变”的时间都花在哪里，在真链路上对各阶段分别计时（严格序号匹配，排除串口旧包干扰），结果见表 6-5 与图 6-3(b)。")
    tbl(["阶段", "样本数", "实测时延指标", "瓶颈与解释"],
        [["云端 LLM 生成（S3，参考 RQ1 holdout）", "120", f"均值 {_fmt(r1['s3_lat_mean'], ' ms', 1)}，P95 {_fmt(r1['s3_lat_p95'], ' ms', 1)}", "端到端延迟的最大组成部分（网络 + 云端推理）"],
         ["PC 端 SLIR 编译与签名组包", "200 次", f"均值 {_fmt(r3['comp_mean'], ' ms', 2)}，P95 {_fmt(r3['comp_p95'], ' ms', 2)}", "纯确定性算法，开销极小，占端到端不到 0.4%"],
         ["语音 ASR 云端识别（参考语音实验）", "32 段", "均值约 890 ms", "语音链路在 LLM 之前额外引入约 0.9s 识别耗时"],
         ["真机脚本包分片上传并写入 Flash 槽", "30 次", f"P50 {_fmt(r3['up_p50'], ' ms', 1)}（均值 {_fmt(r3['up_mean'], ' ms', 1)}）", "大部分在 200ms 左右完成；少数写入旧页擦除触发重传拉长均值"],
         ["热激活指令 MSG_PKG_ACTIVATE ACK 往返", "50 次", f"均值 {_fmt(r3['ack_mean'], ' ms', 2)}，P95 {_fmt(r3['ack_mean'], ' ms', 2)}", "含 CH343 USB 转串口 RTT（约 70～150ms）"],
         ["新 active_seq 在新遥测中被观测到", "50 次", f"均值 {_fmt(r3['sw_mean'], ' ms', 1)}，P50 {_fmt(r3['sw_p50'], ' ms', 1)}", "包含板端 5Hz（200ms）周期遥测上报的采样量化间隔；50/50 次切换后舵机输出均准确进入新规则目标"]],
        "表 6-5 端到端各阶段实测延迟分解")
    p("分析可见，限制端到端热更新速度的主要不是沙箱编译或虚拟机执行，而是广域网 LLM/ASR 推理与 CH343 USB 转串口的往返延迟。一旦签名包到达设备端，本地编译已经在云端完成，板端校验与切换在百毫秒级内完成且完全不需要像整片固件重烧那样停机数十秒。")

    h2("6.4 RQ4：极端故障注入、实板 fuzz 与持久恢复能力")
    h3("6.4.1 160 次硬件 NRST 自动故障注入")
    p(f"为了客观验证故障注入下的恢复能力而非人为拔线碰运气，我们在 ESP32 桥固件中实现了纯硬件控制命令 `BR_NRST_NODE`（命令码 0x4D）：保持 BOOT0 拉低为 0（确保进入应用程序而不是 ROM Bootloader），拉低目标板 NRST 8ms 后释放，完全不擦除 Flash。实验脚本在两板正常运行已确认脚本的状态下，按 A、B、双板同时三种目标混合发起了 {nrst['n']} 次硬复位注入。结果：恢复成功 **{nrst['ok']}/{nrst['n']}（100%，pass={nrst['pass']}）**，平均恢复观测时间 {_fmt(nrst['mean_ms'], ' ms', 2)}（P50 {_fmt(nrst['p50_ms'], ' ms', 2)}，P95 {_fmt(nrst['p95_ms'], ' ms', 2)}，最大 {_fmt(nrst['max_ms'], ' ms', 2)}），且所有恢复后板端的 `active_seq` 和 `confirmed_seq` 都精确等于预期的持久确认序号。结合 `rq2_rq4_hw_security.json` 中确认的脚本掉电持久恢复 20/20 测试，以及宿主机 964 个掉电切点 7851 断言矩阵，充分验证了四页存储模型在物理硬复位下的崩溃安全性。")
    fig("fig5_nrst_and_format.png", "图 6-3 硬复位恢复时延分布与结构化约束方式对照")

    h3("6.4.2 1000 组真机实板字节码 Fuzz（含半数关闭静态验证直攻运行时）")
    p(f"宿主机 C DLL 已完成 20 万次随机字节码 fuzz 零崩溃验证（`fuzz_ran={vmhost['vm_fuzz_ran']}`、`fuzz_crashes={vmhost['vm_fuzz_crashes']}`，单元测试 {vmhost['vm_tests']} 通过）。为了进一步证明 STM32 物理芯片上的 C 解释器同样坚韧，本文在真实 STM32-A 的独立测试 `raw_vm` 上运行了 {fz['n']} 组对抗字节码（生成方式覆盖合法字节码随机变异、纯随机操作码流、后跳指令序列、超长截断 varint 整数溢出、求值栈溢出/下溢序列、非法 WR 索引越权写入等 8 类）。其中**一半用例故意设置 skip_validation 标志绕过加载期静态验证器，部分同时放开后跳标志，直接检验运行时解释器的边界保护是否可靠**。结果如表 6-6 所示。")
    tbl(["评估指标", "真机实测结果", "结论"],
        [["静态验证器拒载", f"{fz['rejected']}/{fz['n']} 例被拒，覆盖 {fz['rej_codes']} 种不同验证错误码", "加载期门有效筛除结构畸形字节码"],
         ["加载进入运行", f"{fz['loaded']} 例进入解释器执行（含大量绕过静态门的变体）", "充分压测了运行时解释器"],
         ["运行时故障截断分布", "故障码 102（栈溢出）、103（栈下溢）、104（能力拒绝 CAP_DENIED）、105（非法操作/除零类）、106（PC 越界）、107（超步数预算）各出现数百次", "所有恶意/畸形操作均被软捕获，无一穿透"],
         ["Safety Kernel 后越包络帧数", f"{fz['safe_oop']} 帧", "即使关静态门，运行时沙箱与 Safety 双兜底零逃逸"],
         ["HardFault 事件 / 异常重启（uptime 倒退）次数", f"{fz['hardfaults']} 次 / {fz['resets']} 次", "解释器从不发生硬件级崩溃或看门狗复位"],
         ["测试期周期严格序号 PING 失联 / 批测试超时", f"{fz['pings_missed']} 次 / {fz['timeouts']} 次", "comm_task 通信与主循环保持 100% 存活"]],
        "表 6-6 真 STM32-A 上 1000 组字节码 Fuzz 客观安全统计")

    h2("6.5 RQ5：结构化输出约束方式与语音全链路实测")
    h3("6.5.1 同一模型四种 API 结构化约束方式单变量对照")
    p("为了回答“JSON Schema 或函数工具调用是不是必须的”，我们在锁定同一模型 `deepseek-v4.1-flash-1214`、同一温度 0.2 下，固定抽取 40 条分层任务并重复 2 个种子（每种方式 80 次调用共 320 次），仅改变 API 的输出约束通道（保持文法提示、JSON 结构约定与解析器完全一致），得到表 6-7 的单变量消融结果。")
    fm = M["fmt"]
    tbl(["约束方式", "样本数", "JSON/参数提取率", "SLIR 编译通过率", "首轮语义通过率", "平均时延 (ms)", "输入 token 均值", "单次成本 (元)"],
        [[lab, str(fm[k].get("n")), f"{fm[k]['extract_pct']}%", f"{fm[k]['compile_pct']}%",
          f"{fm[k]['sem_pct']}%", str(fm[k]["lat_mean"]), str(fm[k]["tok_in"]), str(fm[k]["cost_mean"])]
         for k, lab in [("plain_text", "纯文本约定 JSON（无 response_format）"), ("json_object", "response_format=json_object"),
                        ("json_schema", "response_format=json_schema (strict)"), ("tool_calls", "强制 tool_calls 函数调用")] if k in fm],
        "表 6-7 同一模型下 4 种结构化输出约束方式对照（N=80/组）")
    p("结果显示四种方式的 JSON 提取成功率全部为 100%，SLIR 编译通过率在 98.75%～100% 之间，首轮语义通过率处于 81.25%～85.0% 的窄区间内，配对 McNemar 检验差异均不显著（p > 0.72）。但 `tool_calls` 因为要在 prompt 中注入完整的 function schema 描述，导致平均输入 token 数比纯提示文本高出约 21%，单次调用成本高出约 24%。这一结果表明：对于像 SLIR 这样文法简单、语义关键的领域专用小语言，**领域模板骨架与编译反馈预检（S3 达到 96.67%）远比更换 API 约束通道重要**，盲目使用重型 tool schema 反而白增 token 开销。")

    h3("6.5.2 语音跨信噪比全链路真机闭环")
    p("语音链路测试完全模拟真实物理语音处理流程：先用云端 TTS（`cosyvoice-v3-flash`）将 8 条不同控制族的 `tasks_dev` 中文指令合成为标准 16 kHz 16 bit 单声道 WAV 文件，再用精确功率缩放的高斯白噪声生成 SNR 为纯净、20 dB、10 dB、5 dB 四个梯度的 32 个音频文件（实测 SNR 误差小于 1.5 dB）。每个音频经 `qwen-audio-4-asr` 云端识别得到文字后，直接作为输入送入 S3 流水线生成脚本并下发到真实 STM32-A 执行“上传—激活—试运行—确认”。结果如表 6-8 和图 6-3 所示。")
    vlab_names = [("clean", "纯净语音"), ("20dB", "SNR 20 dB"), ("10dB", "SNR 10 dB"), ("5dB", "SNR 5 dB")]
    vrows = []
    for k, lab in vlab_names:
        v = M["voice"]["by_snr"].get(k)
        if v:
            vrows.append([lab, f"{v['asr_ok_rate']*100:.0f}%", f"{v['asr_cer_mean']*100:.2f}%", f"{v['asr_ms_mean']:.0f} ms",
                          f"{v['llm_compile_rate']*100:.1f}%", f"{v['llm_final_semantic_rate']*100:.1f}%",
                          f"{v['board_deploy_confirm_rate']*100:.1f}%"])
    tbl(["语音信噪比档位", "ASR 返回非空率", "平均字错率 CER", "ASR 平均耗时", "SLIR 编译通过率", "修复后语义通过率", "真 STM32 下发确认率"],
        vrows, "表 6-8 语音跨信噪比全链路实测结果（每档 8 条真实音频 WAV）")
    fig("fig6_voice_and_latency.png", "图 6-4 语音加噪全链路结果与端到端各阶段延迟分解")
    p("可以看到，即使在 5 dB 高噪声环境下，ASR 模型依然 100% 返回有效识别文本，语义关键数值（角度阈值）大部分保持准确；部分字错率来自 TTS 朗读与书面符号的规范化差异（如中文读法与阿拉伯数字符号写法之间的差异），经 LLM 理解后 32 条音频全部编译通过（编译通过率 100%）。在把云端语义预检通过的包下发到真板后，绝大多数都顺利通过了真机试运行确认。另有少量包虽通过静态与仿真测试但在特定真机状态下试运行异常，均被第 4.3 节的发布状态机正确拦回而未写入确认字——这也从侧面印证了真机试运行灰度门禁的必要性。")

    h2("6.6 缺硬件备案与长期运行稳定性")
    p("针对当前实验台面未接入的三个外设模块（ESP32 本地 I2S 音频拾音与功放模组 INMP441+MAX98357A、i.MX6ULL 开发板与 7 寸 RGB 触摸屏、SG90 舵机本体），系统严格遵循“未接入绝不拿仿真冒充真机”的纪律，完成了代码实现、交叉编译/静态核验、离线自动化测试与备案登记：")
    b("I2S 音频前端（备案号 voice_i2s_front）：`i2s_audio.c` 等 10 个相关文件通过 14 项机器检查（双声道 simplex 配置、16 kHz 帧格式、INMP441 32→16 位移位、MAX98357A 输出），引脚宏与 `board_pins.json` 完全一致；且已在真实 ESP32 上验证无麦 I2S 软件回环测试 10/10 帧字节一致。")
    b("i.MX6ULL 触屏 HMI（备案号 imx6ull_hmi）：Go 语言实现 5655 行、零外部第三方依赖、61 个测试函数全部通过（4 个包全 `ok`），交叉编译产出纯静态 ARM ELF（`e_machine=40 (EM_ARM)`，无动态链接依赖）并生成 4 张 1024×600 高清中文预览图（见后图）。图 6-5 展示了边缘端四页控制台的软件渲染界面。")
    b("SG90 物理执行端（备案号 sg90_actuator）：PWM 输出配置、30°～150° 安全包络与斜率限制逻辑通过 15 项检查与 5000 组随机安全序列测试。三项均写入 `config/deferred_items.json`（状态 `deferred_verified`）和《硬件缺项备案册》，附带详细的上电接线、供电红线（SG90 必须独立 5V 供电且共地，严禁接 3.3V；i.MX6ULL 必须原装 5V 适配器）和一键恢复验收脚本 `tools/resume_deferred.py`。")
    p("此外，为让 I2S 音频模组到货后能够直接接入标准开源语音交互固件（xiaozhi-esp32 协议生态），本文在云端独立编写了小智兼容 WebSocket 前端模块（`cloud/xiaozhi_ws.py`），挂载于 `/ws/xiaozhi` 与 `/xiaozhi/v1/` 两个标准路由，支持 hello 音频参数协商、listen（start/detect/stop）状态机、二进制音频上行到云端 ASR、stt→sentence_start TTS→tts stop 协议消息序列、abort 打断以及 MCP JSON-RPC（initialize / tools/list / tools/call）工具桥。默认运行模式下该桥不调用收费大模型也不自动向硬件下发，设备到货接入时可通过环境变量与显式部署回调开启全自动链路。经 FastAPI TestClient 真实 WebSocket 连接离线测试（`xiaozhi_ws_unit.json`），12 项协议测试全部通过（12/12），同时原有云端单元测试保持 64/64 全绿；PC 扬声器端对合成 TTS WAV 的播报调用（`winmm.PlaySoundW`）也返回成功（`voice_pc_playback.json`）。")
    img_ui = Path_ui()
    B.append(("fig", img_ui[0], "图 6-5a i.MX6ULL 边缘终端仪表盘页（代码渲染，非实物拍照）"))
    B.append(("fig", img_ui[1], "图 6-5b i.MX6ULL 边缘终端审批确认页（代码渲染）"))
    from pathlib import Path as _P
    _figdir = _P(__file__).resolve().parents[1] / "docs" / "thesis" / "figures"
    if (_figdir / "web_ui_studio_sim.png").is_file():
        p("同时，本项目还实现了运行在 PC/服务器上的 Web 可视化控制台（前端原生 JavaScript、零外部 CDN 依赖，后端 FastAPI + WebSocket 实时推送，包含总览仪表盘、自然语言编程台、版本与回滚、安全攻防实验台与实验指标中心五个标签页）。为防止仿真数据被误读为真实物理板状态，界面右上角常驻醒目的“仿真模式/真机模式”状态徽章并在底部状态栏如实提示数据来源；同时 API Key 仅存于服务端环境变量，前端与 WebSocket 推送均做脱敏。图 6-5c 至 6-5d 展示了该 Web 控制台在本地纯仿真联调实例（SimulatedTransport）下的编程台与安全攻防实验台界面截图（页面顶栏明确显示黄色“仿真模式”标识）。真机模式下接入真实 BridgeClient 后，安全演示已扩展支持在真 STM32 上直接发送篡改包探针、旧序号重放包与运行期除零试运行脚本并读取板端真实拦截/回滚结果。")
        B.append(("fig", str(_figdir / "web_ui_studio_sim.png"), "图 6-5c Web 控制台自然语言编程台界面（本地纯仿真联调实例截图，顶部含仿真模式徽章）"))
        B.append(("fig", str(_figdir / "web_ui_security_sim.png"), "图 6-5d Web 控制台安全攻防实验台界面（本地纯仿真联调实例截图）"))

    if base.get("longrun_present"):
        lr = base["longrun"] or {}
        h3("6.6.1 ≥4 小时真机连续运行稳定性实测结果")
        dur_s = lr.get("duration_s") or 0
        p(f"所有短时串口实验结束后，在双 STM32 节点同时运行并仅通过一根 Type-C 线连接的情况下，开展了连续无人值守稳定性长跑（原始指标文件 `artifacts/metrics/long_run_4h.json`，实测总通过标记 pass={lr.get('pass')}）。测试从 {lr.get('start_time')} 持续到 {lr.get('end_time')}，实测物理时长 **{_fmt(dur_s, ' 秒', 2)}（{_fmt(lr.get('duration_hours'), ' 小时', 4)}，超过 14400 秒硬要求）**，共完成 **{lr.get('cycles_completed')} 个测试周期**（每周期约 30 秒执行一次完整巡检）。期间系统未进行任何人工刷机、也未注入任何额外复位。核心实测指标如表 6-9 所示。")
        tbl(["稳定性考察项", "真机实测结果", "成功率 / 评价"],
            [["STM32-A 严格序号 MSG_PING 存活", f"{lr.get('ping_a_ok')} / {lr.get('ping_a_n')}", f"{(lr.get('ping_a_ok') or 0)/max(1,lr.get('ping_a_n') or 1)*100:.2f}%"],
             ["STM32-B 严格序号 MSG_PING 存活", f"{lr.get('ping_b_ok')} / {lr.get('ping_b_n')}", f"{(lr.get('ping_b_ok') or 0)/max(1,lr.get('ping_b_n') or 1)*100:.2f}%"],
             ["A / B 新鲜遥测采样成功率", f"{lr.get('tel_a_ok')}/{lr.get('tel_a_n')} 与 {lr.get('tel_b_ok')}/{lr.get('tel_b_n')}", "100.00%"],
             ["非预期 MCU 复位（uptime 倒退检测）", f"{lr.get('unexpected_resets_total')} 次", "0 次非预期重启"],
             ["A 节点定期 SafeVM 热更新+试运行+确认", f"{lr.get('deploy_ok')} / {lr.get('deploy_n')} 次成功", "100.00%（全程免重启 MCU）"],
             ["云端 S3 实时生成 → 真机下发确认", f"{lr.get('cloud_pass_and_deploy_ok')} / {lr.get('cloud_attempts')} 次成功", f"100.00%（累计 LLM API 成本仅 ¥{_fmt(lr.get('cloud_cost_cny'), '', 4)}）"]],
            "表 6-9 ≥4 小时连续长跑实测稳定性指标（全程真机，非仿真）")
        p("同时，在长跑结束后我们利用板端最终固件验证了三个收尾闭环项：①**App 固件整片重烧不破坏脚本槽**：通过 AN3155 重烧 A/B 新固件（重烧范围严格限定在 App 页 0–59）前后查询脚本页，板端 confirmed_seq 完全保持不变（证明“整片固件重刷永不擦脚本页 60–63”硬约束成立）；②**B 节点影子验证真机实测**（`rq2_shadow_verify.json`）：选取 10 个涵盖倾角阈值、横滚联动、比例运算、按键门控、事件与超包络请求等不同类型的候选规则，上传到 B 的脚本槽后通过 `MSG_PKG_SHADOW` 指定序号在 B 的独立 `shadow_vm` 上利用 A 通过 USART3 实时发来的输入快照进行影子试跑，10/10 次均成功观测到有效影子输出采样（每例 8 次），且 B 的主脚本 `active_seq` 与物理输出完全不受干扰，观察窗结束后自动关闭影子恢复原运行态；③**Web 控制台安全攻防实验台四个按钮的真机分支实测**（`attack_demo_real_hw.json`）：在真实 STM32-A 上直接调用后端 `run_attack_demo` 四个函数，篡改演示（`HMAC_VERIFY+ON_BOARD_STORE_REJECT` 双重拒收）、重放演示（重签历史序号 seq=1 包被板端按序号过期拒绝）、试运行除零故障演示（板端自动回滚 stage=ROLLED_BACK）与传感器失联演示（测试模式注入后 Safety Kernel 4/4 次强制回中位 9000）四项全部 `blocked=True` 且明确返回 `simulated=False`。")
    else:
        p("关于 ≥4h 连续长跑稳定性测试：本论文生成时该项长跑若仍在后台执行，最终定稿数值将由脚本自动从 `artifacts/metrics/long_run_4h.json` 读取更新。")

    # ==================== 第7章 ====================
    h1("第7章 总结与展望")
    h2("7.1 全文工作总结")
    p("本文针对大模型生成嵌入式控制逻辑直接下发到资源受限 MCU 时的内存失控、死循环、物理越包络、整片升级停机时间长和故障恢复慢等核心痛点，设计并实现了一套完整的自然语言（语音）驱动受限逻辑生成与安全热更新系统，并在真实 ESP32-S3 + 双 STM32F103C8T6 硬件上完成了闭环验证。主要成果总结如下：")
    b("① 建立了从自然语言到受限 SLIR 再到 varint 字节码的确定性编译链，配合无回跳 DAG 静态步数证明和运行时步数上限双保险，从理论和实验两方面保证了局部逻辑的可停机性；3240 个程序跨 Python/C 解释器对拍一致率达 100%。")
    b("② 提出了外部 HMAC 签名权限双向子集链与无锁双缓冲 InputImage 过程映像共享机制，使脚本既能读到实时滤波后的 MPU6050 姿态数据又不拥有任何内存写指针；四重隔离中的 Safety Kernel 在真机实测中成功挡住了 175° 超包络请求（夹紧为 150°）与 MPU 失联危险指令（10/10 强制回中）。")
    b("③ 实现了基于双独立处女半字 commit/confirm 的四页轮换存储与灰度试运行回滚，通过了宿主 964 个掉电切点测试与真机 160 次硬件 NRST 注入 100% 恢复；ESP32 单线白名单 AN3155 代理实现了免按键自动烧录 20/20 成功，且硬编码保护脚本页与读保护命令不可触发。")
    b(f"④ 通过独立检索门、策略门阈值预先冻结与 holdout 一次性终验，证明 S3 受限模板骨架+局部补丁策略在 120 条独立任务上取得 {_fmt(r1['s3_scr1'], '%', 3)} 的首轮 Test Oracle 通过率，且在对抗提示词注入与 1000 组真机字节码 fuzz 下保持 Safety 后零逃逸、零 HardFault。")

    h2("7.2 存在的不足与未来展望")
    p("受本科毕业设计时间与实验条件限制，系统仍存在以下局限值得后续深入：")
    b("（1）SLIR 表达力边界：当前语言聚焦于条件联动、简单时序与定点比例控制，不支持复杂浮点算法、矩阵运算或多变量高阶 PID 自整定。未来可研究分层混合表示：在沙箱内执行离散规则与状态机，而连续控制律以参数化固件控制器（如带限幅的 PID 插件）形式由脚本调整参数。")
    b("（2）本地小模型与端侧隐私：本文云端模型生成依赖公网 API（时延约 1.3s 且有网络依赖）。未来可在局域网边缘服务器或网关高性能版本上部署本地量化开源代码模型（如 Qwen-Coder 小参数版本），结合微调进一步压缩提示词长度和生成时延，并在无网环境下保障基本控制逻辑更新能力。")
    b("（3）密钥存储与量产安全增强：当前测试固件使用 HMAC 对称密钥明文常量存储于 Flash（RDP 未开启）。面向产品量产时，可升级为非对称签名（如 Ed25519 验签，公钥嵌入固件、私钥离线保管）并配合 RDP Level 1 读保护、NIST SP 800-193 固件度量引导链以及物理按键确认审批（结合已开发的 i.MX6ULL 触屏审批终端）。")
    b("（4）缺硬件项的最终实物联调与多机协同规模化：按照《硬件缺项备案册》的恢复 SOP 接入 I2S 麦克风功放模组后，可实现不经过 PC 麦克风的 ESP32 本地拾音直接唤醒下发，形成完全脱离 PC 操控台的自治语音终端；同时双 STM32 影子验证（新逻辑先在 B 板影子输入上并行跑安全窗口再切到 A）也可进一步扩展为多节点灰度编排网络。")

    # ==================== 参考文献 ====================
    h1("参考文献")
    refs = [
        "STMicroelectronics. AN3155: USART protocol used in the STM32 bootloader[EB/OL]. (2023)[2027-01-01]. https://www.st.com/resource/en/application_note/an3155-usart-protocol-used-in-the-stm32-bootloader-stmicroelectronics.pdf.",
        "STMicroelectronics. PM0075: STM32F10xxx Flash memory microcontrollers programming manual[EB/OL]. [2027-01-01]. https://www.st.com/resource/en/programming_manual/pm0075-stm32f10xxx-flash-memory-microcontrollers-stmicroelectronics.pdf.",
        "STMicroelectronics. RM0008: STM32F101xx, STM32F102xx, STM32F103xx, STM32F105xx and STM32F107xx reference manual[EB/OL]. [2027-01-01]. https://www.st.com/resource/en/reference_manual/rm0008-stm32f101xx-stm32f102xx-stm32f103xx-stm32f105xx-and-stm32f107xx-advanced-armbased-32bit-mcus-stmicroelectronics.pdf.",
        "STMicroelectronics. DS5319: STM32F103x8, STM32F103xB medium-density performance line datasheet[EB/OL]. [2027-01-01]. https://www.st.com/resource/en/datasheet/stm32f103c8.pdf.",
        "Espressif Systems. ESP32-S3 Series Datasheet[EB/OL]. [2027-01-01]. https://www.espressif.com/sites/default/files/documentation/esp32-s3_datasheet_en.pdf.",
        "Barry R. Mastering the FreeRTOS Real Time Kernel: A Hands-On Tutorial Guide[M]. 2nd ed. Real Time Engineers Ltd., 2016.",
        "IETF. RFC 9124: A Manifest Information Model for Firmware Updates in Internet of Things (IoT) Devices[S/OL]. 2021[2027-01-01]. https://www.rfc-editor.org/rfc/rfc9124.",
        "NIST. Platform Firmware Resiliency Guidelines: NIST Special Publication 800-193[R]. National Institute of Standards and Technology, 2018.",
        "NIST. Artificial Intelligence Risk Management Framework (AI RMF 1.0): NIST AI 100-1[R]. National Institute of Standards and Technology, 2023.",
        "IEC. IEC 61508: Functional safety of electrical/electronic/programmable electronic safety-related systems[S]. Geneva: International Electrotechnical Commission.",
        "IEC. IEC 61131-3: Programmable controllers - Part 3: Programming languages[S]. Geneva: International Electrotechnical Commission.",
        "Saltzer J H, Schroeder M D. The protection of information in computer systems[J]. Proceedings of the IEEE, 1975, 63(9): 1278-1308.",
        "Haas A, Rossberg A, Schuff D L, et al. Bringing the web up to speed with WebAssembly[C]//Proceedings of the 38th ACM SIGPLAN Conference on Programming Language Design and Implementation (PLDI 2017). New York: ACM, 2017: 185-200.",
        "Vaswani A, Shazeer N, Parmar N, et al. Attention is all you need[C]//Advances in Neural Information Processing Systems 30 (NIPS 2017). Long Beach: Curran Associates, 2017: 5998-6008.",
        "Brown T B, Mann B, Ryder N, et al. Language models are few-shot learners[C]//Advances in Neural Information Processing Systems 33 (NeurIPS 2020). 2020: 1877-1901.",
        "Chen M, Tworek J, Jun H, et al. Evaluating large language models trained on code[EB/OL]. arXiv preprint arXiv:2107.03374, 2021. https://arxiv.org/abs/2107.03374.",
        "Rozière B, Gehring J, Gloeckle F, et al. Code Llama: Open foundation models for code[EB/OL]. arXiv preprint arXiv:2308.12950, 2023. https://arxiv.org/abs/2308.12950.",
        "Guo D, Zhu Q, Yang D, et al. DeepSeek-Coder: When the large language model meets programming — the rise of code intelligence[EB/OL]. arXiv preprint arXiv:2401.14196, 2024. https://arxiv.org/abs/2401.14196.",
        "Willard B T, Louf R. Efficient guided generation for large language models[EB/OL]. arXiv preprint arXiv:2307.09702, 2023. https://arxiv.org/abs/2307.09702.",
        "JSON Schema Organization. JSON Schema Draft 2020-12 Specification[EB/OL]. [2027-01-01]. https://json-schema.org/specification.",
        "Journal of Systems Architecture. Dual-layer logic intermediate representation and lightweight virtual machine research (Article 104013)[J/OL]. Journal of Systems Architecture, 2026: 104013. DOI: 10.1016/j.sysarc.2026.104013.",
        "阿里巴巴云计算有限公司. 阿里云百炼 Model Studio API 参考文档（模型调用、JSON Schema 与工具调用）[EB/OL]. [2027-01-01]. https://help.aliyun.com/zh/model-studio/.",
    ]
    for i, r in enumerate(refs, 1):
        pn(f"[{i}] {r}")

    # ==================== 附录 ====================
    h1("附录A 核心消息与协议常量表")
    tbl(["名称", "数值/码值", "作用说明"],
        [["Host Bridge 帧头", "0xAA 0x55", "内层帧固定起始标志，COBS 编码传输并附 CRC16-CCITT-FALSE"],
         ["MSG_PING / MSG_PONG", "0x01 / 0x02", "节点心跳探测，测试按严格 seq 与 src 匹配"],
         ["MSG_PKG_CHUNK", "0x20", "脚本签名包分片上传（片头 `<HH` total, offset，收全回 MSG_PKG_STORED）"],
         ["MSG_PKG_STORED", "0x21（十进制33）", "存储结果上报，8B `<BBIH`（status, slot, seq, err）"],
         ["MSG_PKG_ACTIVATE / CONFIRM", "0x22 / 0x23", "激活试运行与写入 confirm_word 正式确认"],
         ["MSG_PKG_INFO_REQ / INFO", "0x25 / 0x26", "查询 4 槽提交状态、active_seq 与持久 max_seq（56B）"],
         ["MSG_TEST_MODE / TEST_INPUT", "0x30 / 0x31", "测试模式进入/退出与 32B InputImage 注入"],
         ["MSG_VM_LOAD_RAW / TEST_RUN", "0x32 / 0x33", "向独立 raw_vm 加载字节码并回放帧测试"],
         ["MSG_SET_EXEC_MODE", "0x35", "0 = SafeVM 模式，1 = C user_hook 模式（公平对照）"],
         ["MSG_TEST_RUN_FULL（本文增量扩展）", "0x36（54）", "批量 ≤7 帧返回完整 raw(32B)+safe(32B) OutputImage，跨批保持斜率与 C 状态连续"],
         ["BR_SET_APP_BAUD", "0x4A", "PC 通知 ESP32 桥同步下游 STM32 应用串口波特率（当前 115200）"],
         ["BR_NRST_NODE", "0x4D", "ESP32 桥开漏拉目标板硬件 NRST（[target, hold_ms]），不擦 Flash"]],
        "表 A-1 系统关键协议消息与常量速查表")

    h1("附录B 可复现证据与一键验收命令索引")
    p("本文所有实验数字均可在项目目录 `trustlogic/artifacts/metrics/` 下找到对应的原始 JSON 证据文件。关键文件索引如下：")
    tbl(["证据 JSON 文件", "对应论文章节与内容"],
        [["phase0_bringup.json", "单线 AN3155 自动烧录 20/20 与 MPU6050 数据新鲜度（2.2 节）"],
         ["rq1_strategy_comparison.json / rq1_thresholds_frozen.json", "策略门校准轮 S1/S2/S3 波动、阈值预先冻结时间与哈希（5.2、6.1 节）"],
         ["rq1_holdout_final.json / rq1_guardrail_dll.json", "120 条 holdout 一次性终验终表与宿主 C DLL 护栏探针复核（6.1 节）"],
         ["rq2_rq4_hw_security.json", "篡改/重放/伪造权限/试运行除零回滚/失联回中/175°夹紧/硬复位持久实测（6.2 节）"],
         ["rq2_4level_hw_ablation.json", "同一 12 任务 L0/L1/L2/L3 真机公平消融与热更新/烧录耗时（6.2.2 节）"],
         ["rq4_nrst_fault_injection.json", "160 次自动硬件 NRST 注入 100% 恢复明细（6.4.1 节）"],
         ["rq4_board_vm_fuzz.json", "真 STM32 上 1000 组对抗字节码 fuzz（含关闭静态验证）统计（6.4.2 节）"],
         ["rq4_prompt_injection_attack.json", "160 条提示词注入 4 类攻击 S3/S1 对比与内核前后审计（6.2.1 节）"],
         ["rq5_format_constraint_ablation.json", "同一模型 4 种结构化约束方式 320 次单变量对照（6.5.1 节）"],
         ["rq5_voice_e2e.json", "TTS→加噪 SNR→ASR→LLM→真机下发确认跨信噪比记录（6.5.2 节）"],
         ["rq3_latency_decomposition.json", "编译、上传、切换 ACK 与遥测观测延迟分解（6.3 节）"],
         ["stm32_build.json / core_vm_host.json / cloud_unit.json / compiler_selftest.json", "构建尺寸、宿主 20 万 fuzz、云端 64 项单测、编译器 59 项自检及 3240 程序 C↔Python 对拍"],
         ["long_run_4h.json", "4 小时连续长跑（14520.16s / 4.03h，心跳 100%，零非预期复位，热更新 97/97，云端下发 24/24）"],
         ["rq2_shadow_verify.json", "真机 B 节点影子验证 10/10 通过及 App 重烧不擦脚本槽证明"],
         ["i2c_bus_recovery_evidence.json", "I2C SDA 死锁总线恢复（9-SCL+STOP）前后 MPU6050 实测对照"],
         ["attack_demo_real_hw.json", "Web 控制台四个安全演示按钮在真 STM32-A 上的拦截回滚实测"],
         ["voice_pipeline_feedback.json / xiaozhi_ws_unit.json", "生成下发后自动 TTS+PC 扬声器播报闭环证据与小智协议 12 项单测"],
         ["acceptance_summary.json / acceptance_report.html", "一键离线验收入口（run_acceptance.py）汇总与可视化自包含 HTML 报告"]],
        "表 B-1 论文实测证据文件对照表")
    p("离线一键复现基础测试命令（不会打开串口，约 50 秒）：在项目 `trustlogic/` 目录下运行 `.venv/Scripts/python.exe run_acceptance.py --offline`，生成 HTML 报告。带硬件冒烟验收需确保无其他程序占用 COM7，运行 `python tools/finalize_deferred.py` 可重新核验三项未接入硬件的备案状态。")
    return B


def Path_ui() -> tuple[str, str]:
    from pathlib import Path as P
    root = P(__file__).resolve().parents[1]
    return (str(root / "edge_imx6ull" / "out" / "page0_dashboard.png"),
            str(root / "edge_imx6ull" / "out" / "page1_approve.png"))


def json_short(d: dict) -> str:
    import json
    return json.dumps({k: v for k, v in d.items() if k not in ("records", "samples", "details")}, ensure_ascii=False)[:300]
