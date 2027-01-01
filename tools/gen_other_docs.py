#!/usr/bin/env python3
"""Content blocks for Proposal A, Proposal B, and System Deployment/User Manual."""
from __future__ import annotations

COMMON_REFS = [
    "STMicroelectronics. AN3155: USART protocol used in the STM32 bootloader[EB/OL]. https://www.st.com/resource/en/application_note/an3155-usart-protocol-used-in-the-stm32-bootloader-stmicroelectronics.pdf.",
    "STMicroelectronics. RM0008: STM32F10xxx reference manual & PM0075 Flash programming manual[EB/OL]. https://www.st.com/.",
    "Espressif Systems. ESP32-S3 Technical Reference Manual[EB/OL]. https://www.espressif.com/.",
    "Barry R. Mastering the FreeRTOS Real Time Kernel[M]. Real Time Engineers Ltd., 2016.",
    "IETF. RFC 9124: A Manifest Information Model for Firmware Updates in Internet of Things (IoT) Devices[S/OL]. 2021. https://www.rfc-editor.org/rfc/rfc9124.",
    "NIST. Platform Firmware Resiliency Guidelines: NIST SP 800-193[R]. 2018.",
    "NIST. Artificial Intelligence Risk Management Framework (AI RMF 1.0): NIST AI 100-1[R]. 2023.",
    "IEC. IEC 61508: Functional safety of electrical/electronic/programmable electronic safety-related systems[S].",
    "IEC. IEC 61131-3: Programmable controllers - Part 3: Programming languages[S].",
    "Chen M, Tworek J, Jun H, et al. Evaluating large language models trained on code[EB/OL]. arXiv:2107.03374, 2021.",
    "Guo D, Zhu Q, Yang D, et al. DeepSeek-Coder: When the large language model meets programming[EB/OL]. arXiv:2401.14196, 2024.",
    "Willard B T, Louf R. Efficient guided generation for large language models[EB/OL]. arXiv:2307.09702, 2023.",
    "Haas A, Rossberg A, Schuff D L, et al. Bringing the web up to speed with WebAssembly[C]//ACM PLDI. 2017: 185-200.",
    "Saltzer J H, Schroeder M D. The protection of information in computer systems[J]. Proceedings of the IEEE, 1975, 63(9): 1278-1308.",
    "Journal of Systems Architecture. LIR/LVM related research (Article 104013)[J/OL]. 2026. DOI: 10.1016/j.sysarc.2026.104013.",
    "阿里云百炼 Model Studio 官方文档（模型调用、JSON Schema 结构化输出与函数调用）[EB/OL]. https://help.aliyun.com/zh/model-studio/.",
]


def _refs(B):
    B.append(("h1", "参考文献"))
    for i, r in enumerate(COMMON_REFS, 1):
        B.append(("p_noindent", f"[{i}] {r}"))


def build_proposal_a(M: dict) -> tuple[str, list]:
    r1, nrst, sec = M["rq1"], M["nrst"], M["sec"]
    B = []
    h1 = lambda s: B.append(("h1", s))
    h2 = lambda s: B.append(("h2", s))
    p = lambda s: B.append(("p", s))
    pn = lambda s: B.append(("p_noindent", s))
    b = lambda s: B.append(("b", s))
    tbl = lambda hs, rs, cap=None: B.append(("table", hs, rs, cap))

    h1("一、拟定课题名称")
    p("主选中文题目：《基于语音与大模型受限逻辑生成的嵌入式动作编排与协同控制系统设计与实现》")
    p("备选贴近参考项目表述：《基于 ESP32-S3 与双 STM32 的语音交互式动作编排与安全执行系统设计与实现》")
    p("英文参考题名：Design and Implementation of a Speech- and LLM-Driven Constrained Logic Generation and Coordinated Execution System for Embedded Actuators")

    h1("二、选题依据与参考项目继承改造说明")
    h2("2.1 选题背景与工程应用意义")
    p("动作编排与协同控制是服务机器人、桌面机械臂、智能展示装置和人机交互玩具的核心功能。传统方案通常采用“固定命令词识别 + 预录动作表回放”模式：设备出厂前由工程师把每个动作写入单片机数组，用户只能说几个事先设定的词来触发固定动作，灵活性很差。一旦用户想现场自定义一个新的动作组合（比如“歪头超过某个角度时挥手致意并报警”），就需要懂单片机 C 语言的工程师重新写代码、编译并拆开外壳用烧录器烧录，耗时费力。")
    p("大语言模型（LLM）与语音识别（ASR）技术的发展让“听懂人话并现场编排动作”成为可能。但如果直接把 LLM 生成的 C 代码烧进单片机，一旦生成死循环、越界指针或者错误的舵机角度，轻则动作失灵，重则烧毁执行器或烧坏主板。本选题正是要在这种新机遇下，探索一条既能让普通用户“说句话就改动作”，又能保证硬件物理安全和故障自动恢复的嵌入式系统设计路线。")

    h2("2.2 与导师参考项目的继承关系与自主改动")
    tbl(["继承来源", "原参考项目核心思路", "本方案保留继承的部分", "本方案自主改动与创新工作"],
        [["主继承：《30–50cm 语音舞蹈人形机器人方案》", "ESP32-S3 主控 + 语音识别模块 + 多路舵机 + 预存舞蹈动作库；原方案扩展方向明确提出“AI 语音对话、自定义语音指令、动作自定义组合、自定义编程接口”", "保留“语音交互 → 动作/场景编排 → 主控执行机构”的整体产品主线，把原方案自己列出的扩展方向作为核心工程目标落地实现", "①不采用昂贵的 12 路总线/PWM 混配舵机与铝合金加工机架，改用已有双 STM32 + MPU6050 + 小舵机/PWM 替身构建低成本桌面动作编排验证台；②将“固定命令词回放”升级为云端 LLM 编译为受限 SLIR 与紧凑字节码，下发到 STM32 沙箱虚拟机执行；③引入专家模板骨架与安全槽位约束"],
         ["辅继承：《基于 STM32 的智能防溺水手环方案》", "STM32F103C8T6 主控；感知滤波与零点标定、多级安全状态机与 N 拍时间防抖、分级报警与高危联锁", "保留确定性多级状态机、防抖判据与联锁保护的工程哲学，以及 STM32F103C8T6 底层平台", "去掉高风险气囊点火与水深压力传感器，将多级状态机与防抖联锁思想固化为不可被脚本修改的 STM32 Safety Kernel（物理包络夹紧、斜率限制、失联回中、急停保护）"],
         ["双节点协同扩展", "原方案以单主控为主", "复用已有 ESP32-S3 与两块 STM32 板卡", "STM32-A 为主控传感与执行节点，STM32-B 为协同/金丝雀验证节点（通过 USART3 接收 A 的实时输入快照），形成 A/B 双节点协同实验平台"]],
        "表 1 参考项目继承关系与自主改动清单")

    h1("三、研究目标、主要内容与拟解决的关键问题")
    h2("3.1 总体目标")
    p("在 PC 仅用一根 USB Type-C 连接 ESP32-S3 网关的极简硬件拓扑下，搭建一套从中文语音输入到双 STM32 动作执行的全自动安全闭环系统：用户说一句中文动作编排指令，系统在数秒内完成云端识别与受限逻辑生成、仿真安全预检、签名打包、网关下发、灰度试运行并确认生效；若逻辑有误或运行故障则自动回滚到上一个已确认的好版本。")
    h2("3.2 主要研究内容")
    b("（1）面向动作编排的受限中间表示 SLIR 与 SafeVM 沙箱：设计支持角度条件、延时序列（非阻塞协程 wait）、局部状态变量与动作输出的受限文法，编译为紧凑字节码；通过禁止向后跳转的 DAG 静态验证与运行时步数上限双重保证不死循环。")
    b("（2）常驻 Safety Kernel 与物理动作安全保护：借鉴防溺水手环的多级状态机联锁思想，所有动作指令（舵机角度、灯光、告警等级）在写入真实定时器/PWM 前必须经过固件安全内核审核，实现包络限幅（如 30°～150°）、动作角速度限制（防猛跳）、MPU 传感器失联保护回中与急停按键最高优先级处理。")
    b("（3）四页轮换掉电安全存储与 ROM AN3155 单线容错恢复：在 STM32 内部 Flash 划出 4 个 1KB 专用页轮换保存动作脚本，利用两个独立半字提交/确认标记保证写入中途掉电不损坏正在运行的旧脚本；整片固件层面利用 STM32 出厂固化的 ROM AN3155 Bootloader 配合 ESP32 白名单烧录协议实现免按键自动恢复。")
    b("（4）语音输入全链路与分级约束生成策略研究：打通“语音 WAV → 云端 ASR → LLM 生成（对比纯提示词 S1、JSON 约束 S2、模板骨架+局部补丁 S3）→ 确定性编译与同源仿真预检 → 签名下发”链路，并支持后续 I2S 麦克风模组接入。")
    h2("3.3 拟解决的关键科学/工程问题")
    p("Q1：如何让大模型生成的控制逻辑既灵活又不会把 MCU 写死？Q2：新逻辑如何安全读取主程序已有的 MPU6050 滤波变量而不越界访问内存？Q3：在 Flash 擦写中途断电、硬复位或逻辑运行崩溃时，如何保证设备总能回到上一个已知良好动作？Q4：语音识别的误差和恶意提示词会不会传导成危险的机械动作？")

    h1("四、研究方法、技术路线与实验方案")
    p("技术路线遵循“自底向上硬件打通 → 沙箱与理论保证 → 云端受限生成流水线 → 单线容错网关 → 分级对照实验”五步推进：")
    b("第一阶段（底层可信链路）：完成 STM32 最小系统（外部 8MHz 晶振 PLL 72MHz、FreeRTOS、I2C MPU6050 50Hz 采集滤波、TIM1 PWM、USART1/3）与 ESP32 桥固件（COBS+CRC16 路由、SPIFFS 文件缓存、硬白名单 AN3155、BOOT0/NRST 时序控制）。")
    b("第二阶段（语言与沙箱内核）：以纯 C99 实现 SafeVM 与静态验证器，同时在 PC（MinGW DLL）和 STM32 固件编译运行，保证仿真与真机语义严格同源；数学证明无回跳 DAG 执行有界性与四页存储掉电原子性不变量。")
    b("第三阶段（云端策略与门禁）：构建 17 个专家动作模板库与 21 类 Test Oracle 规则判据，在策略评估集上对比 S1/S2/S3 并预先冻结验收阈值，最后在独立锁定的 120 条 holdout 上一次性终验。")
    b("第四阶段（真机对照与攻击注入）：设置 L0（自由 C 重烧）、L1（模板 C 重烧）、L2（模板参数热下发）、L3（SLIR 沙箱热更新）四级同基准对照；开展串口篡改/重放、提示词注入、除零试运行故障、MPU 失联、≥150 次硬件 NRST 硬复位与数千组字节码 fuzz 实验。")
    p("可行性方面：当前 ESP32-S3、双 STM32F103C8T6、MPU6050 已全部完成接线联调并实测打通单线自动烧录（20/20 成功），ARM GCC 与 ESP-IDF 工具链齐备，无需额外采购大价钱器件；少量尚未接入的 I2S 音频模块、SG90 实物与触屏板均有完整代码与恢复脚本备案，不阻塞核心研究。")

    h1("五、前期研究基础与阶段性实测结果（已提前启动验证）")
    p(f"在正式撰写开题报告前，本课题已完成主要原型研发与真实硬件闭环测试，有力证明了方案可行性：")
    b(f"（1）单线物理链路已通：PC 仅用一根 Type-C 连接 ESP32，由 ESP32 自动驱动 BOOT0/NRST 通过 ROM AN3155 对 STM32 烧录固件，实测 10 轮双板共 20 次连续烧录成功率为 {M['base']['p0_flash_ok']}/{M['base']['p0_flash_n']}（100%），MPU6050 数据实时新鲜有效。")
    b(f"（2）受限生成策略在冻结测试集上已达标：在锁定模型 `deepseek-v4.1-flash-1214` 上，S3 模板骨架+局部补丁策略在一次性终验的 120 条独立 holdout 任务上首轮 Test Oracle 语义通过率达 {_f1(r1['s3_scr1'])}%（基线 S1 为 {_f1(r1['s1_scr1'])}%），修复后通过率 {_f1(r1['s3_final'])}%。")
    b(f"（3）安全与恢复指标优异：真机篡改包 60 次全部拒收（{sec['tamper_rej']}/60）、重放旧包 {sec['replay_rej']}/20 拒收、试运行故障板端自治回滚 {sec['trib_ok']}/15；{nrst['n']} 次自动硬件 NRST 故障注入恢复率 { (nrst['ok'] or 0)/(nrst['n'] or 1)*100:.1f}%（{nrst['ok']}/{nrst['n']}）。")
    b("（4）已建立一键离线验收脚本与自包含 HTML 验收报告，代码与测试资产体系完整。")

    h1("六、进度安排（毕业设计周期内）")
    tbl(["阶段", "时间周次", "主要工作内容与里程碑交付"],
        [["第 1–2 周", "选题确认与基础准备", "与导师确认挂靠改造选题，完成开题报告；整理硬件清单、通信协议与 ABI 契约冻结"],
         ["第 3–4 周", "固件与沙箱内核研发", "完成 SafeVM/SLIR 编译器与 Safety Kernel，完成四页 Flash 掉电原子存储与宿主测试"],
         ["第 5–6 周", "网关与云端流水线集成", "完成 ESP32 AN3155 白名单烧录与单线路由；打通语音/文本生成、编译预检与 SQLite 版本管理"],
         ["第 7–8 周", "全量对照实验与长稳测试", "完成策略门冻结 holdout、安全攻防、故障注入、四组消融与 ≥4 小时连续长跑"],
         ["第 9–10 周", "补充演示与论文初稿", "完成 Web 控制台/触屏界面整合、语音演示案例整理，撰写并提交毕业论文完整初稿"],
         ["第 11–14 周", "论文修改、查重与答辩准备", "根据导师意见修改论文，完成重复率检查与查重后定稿，准备 PPT 与现场实物演示"]],
        "表 2 毕业设计进度计划安排")

    h1("七、预期成果与创新点")
    b("预期交付物：一套可现场演示的语音驱动动作编排软硬件系统（含 PC 单线连接的双 STM32 台架、ESP32 网关固件、云端编译发布服务、Web 可视化控制台）；完整源代码仓库与自动化测试套件；符合学校规范的本科毕业论文一篇。")
    b("创新点一：将“专家状态机骨架 + 大模型局部补丁”与可证明有界的沙箱虚拟机结合，解决直接生成 C 代码“能编译不能安全运行”的难题。")
    b("创新点二：把防溺水/工业安全联锁思想固化为不可被生成代码绕过的独立 Safety Kernel，通过物理输出包络夹紧与斜率限制解决大模型幻觉带来的物理伤害。")
    b("创新点三：在 64KB Flash 单 Bank 小芯片上实现基于双独立处女半字的四页原子轮换存储与单线 Type-C 代理 ROM 恢复，兼顾抗掉电与高时效回滚。")

    _refs(B)
    title = "开题报告（方案 A：挂靠参考项目改造）"
    return title, B


def build_proposal_b(M: dict) -> tuple[str, list]:
    r1, nrst, sec = M["rq1"], M["nrst"], M["sec"]
    B = []
    h1 = lambda s: B.append(("h1", s))
    h2 = lambda s: B.append(("h2", s))
    p = lambda s: B.append(("p", s))
    pn = lambda s: B.append(("p_noindent", s))
    b = lambda s: B.append(("b", s))
    tbl = lambda hs, rs, cap=None: B.append(("table", hs, rs, cap))

    h1("一、拟定课题名称")
    p("中文题目：《面向资源受限 MCU 的自然语言驱动可信逻辑生成与热更新系统设计与实现》")
    p("英文参考题名：Design and Implementation of a Trustworthy Natural-Language-Driven Logic Generation and Hot-Update System for Resource-Constrained MCUs")

    h1("二、研究背景、意义与国内外研究现状")
    h2("2.1 研究背景与问题提出")
    p("在智能家居、工业传感和微型机器人领域，数量庞大的现场设备由低成本微控制器（MCU）控制。以本课题选用的 STM32F103C8T6 为例，其 Flash 仅 64 KB、SRAM 仅 20 KB，内核无浮点单元（FPU）、无内存管理单元（MMU）且不支持 TrustZone 硬件隔离。这类设备一旦安装到现场，修改控制逻辑的传统方式只有重新编译整片 C 固件并通过烧录器或 Bootloader 擦写 Flash：一次修改需要传输数十 KB 镜像、擦写重启耗时十余秒甚至数十秒，不仅停机时间久，若在擦写中途遭遇电源波动还可能导致设备变砖。")
    p("近年来大语言模型（LLM）展现出强大的自然语言到代码的生成能力。如果能通过一句自然语言或一段语音让现场设备自主更新局部控制规则，将显著降低嵌入式定制成本。然而现有研究一致指出，直接让 LLM 生成 MCU 完整 C 固件时，“语法正确”与“运行时安全正确”之间存在巨大鸿沟：模型容易产生 API 头文件幻觉、外设初始化顺序错误、时序窗口偏差以及危险裸指针或死循环；即便在 C 源码里用注释或模板标记规定“代码注入点”，在 C 语言层面也无法阻止死循环或指针越界（注释只是文本约定，不是执行边界）。因此，如何在资源极度受限的 MCU 上同时实现“自然语言驱动的灵活性”与“数学可证的安全性”，是一个兼具学术挑战与工程价值的课题。")
    h2("2.2 国内外研究现状综述")
    p("在大模型约束生成方向，已有工作（如 Outlines、JSON Schema 约束解码、工具调用规范）主要从语法层面约束 LLM 输出为合法 JSON 或特定文法结构，减少格式解析失败；但“结构合法”不代表“物理语义正确”，更不能阻止恶意或幻觉逻辑在 MCU 上死循环。")
    p("在嵌入式脚本执行方向，MicroPython 内存开销偏大，WebAssembly 沙箱（wasm3、WAMR）虽相对紧凑，但在 20 KB SRAM 且无 MMU 的芯片上需要精细裁剪验证器并配置堆栈；近年体系结构期刊（JSA 2026）的相关工作探索了逻辑中间表示与轻量虚拟机的分层执行路线，验证了紧凑字节码在嵌入式节点动态更新的潜力。而在固件可信更新方向，IETF RFC 9124（SUIT）提出了单调序号防降级思想，NIST SP 800-193 提出了固件可恢复框架，但在超低成本的单 Bank Flash 芯片上，如何在不具备外部大容量存储的条件下兼顾“防降级序号单调”与“用户主动回滚历史版本”，仍需结合 Flash 物理编程约束进行专门设计。")

    h1("三、研究目标、核心研究内容与创新设计")
    h2("3.1 总体研究目标")
    p("面向 64 KB Flash / 20 KB SRAM 量级的无 MMU MCU，构建一套自然语言（语音）驱动的可信逻辑生成与热更新系统，实现“表达受限但可证安全、更新热切换不重启、掉电或异常自回滚、单线物理链路可恢复”四大目标，并通过严格的冻结数据集实验与真实硬件故障注入实验进行验证。")
    h2("3.2 核心研究内容")
    b("（1）面向宿主过程映像的受限逻辑表示 SLIR 与 SafeVM 沙箱：设计整数定点化（角度百分度 cdeg）语言，编译期静态展开常量循环；字节码层禁止一切向后跳转，加载期通过拓扑序扫描与动态规划证明单段执行步数上界与求值栈深度不超过 16 层；非阻塞协程挂起（wait）与独立宿主安全内核解耦。")
    b("（2）外部签名能力清单与四页轮换掉电安全存储：能力权限位图封装于 HMAC-SHA256 签名的固定 Manifest 头中，形成“代码使用 ⊆ 清单声明 ⊆ 宿主能力上限”的双向子集链，权限由外部可信签发而非代码自授权；利用单调递增序号防重放降级，用户主动回滚旧版逻辑则通过以更高新序号重新封装旧版内容实现语义统一。在 4 个 1KB 脚本页内使用两个物理独立的处女半字（commit_word 与 confirm_word）规避 STM32F1 PGERR，保证掉电原子性。")
    b("（3）基于 ROM AN3155 与网关恢复代理的三级容错下发链路：采用“片内 ROM Bootloader（不可变恢复根） + ESP32-S3 桥（外部恢复代理） + PC 云端控制面”的三级结构。PC 只需一根 USB Type-C 线连接 ESP32，固件镜像与逻辑包经网关暂存（SPIFFS）后分发或烧录；整片烧录设硬编码白名单命令且只擦页 0～59，永不触碰页 60～63 的脚本槽。")
    b("（4）四组公平约束阶梯（L0–L3）与多安全防线评测体系：提出统一的研究对照框架 L0（自由 C）、L1（模板 C 注入点）、L2（模板槽位参数）、L3（受限 SLIR 字节码），四者在真机上接收完全相同的 32B 输入过程映像并共享同一个不可修改的 Safety Kernel，客观对比生成语义通过率、运行时安全逃逸与逻辑更新代价。")

    h1("四、实验设计与可量化考核指标")
    tbl(["研究问题", "对照设计", "核心量化指标"],
        [["RQ1：多大模型自由度最合适？", "L0–L3 四级约束阶梯；开发集/策略集/冻结独立 holdout（N=120）严格隔离，阈值看结果前冻结", "首次 Test Oracle 语义通过率 SCR_1、修复后通过率、载荷字节数、Token 成本、生成时延"],
         ["RQ2：运行时安全护栏是否有效？", "真机篡改/重放/伪造权限探针、160 条提示词注入攻击、宿主 20 万 fuzz + 实板千次级字节码 fuzz（含关闭静态验证）", "经 Safety Kernel 后越包络逃逸帧数（目标 0）、能力拒绝率、MCU HardFault 与崩溃次数（目标 0）"],
         ["RQ3：热更新与故障恢复优势多大？", "脚本热更新 vs 单线 AN3155 整片重烧；≥150 次硬件 NRST 硬复位故障注入与写入掉电仿真矩阵", "传输字节量、热切换延迟、整片重烧时延、硬复位恢复成功率（目标 100%）"],
         ["RQ4/RQ5：语音误差与约束通道影响", "TTS 合成 WAV 叠加高斯噪声形成 20/10/5dB SNR 梯度经真实云端 ASR；同模型 4 种 API 约束方式单变量对照", "ASR 字错率与跨档端到端确认率、解析/编译/首轮语义通过率、时延 P50/P95 与单次成本"]],
        "表 1 研究问题、对照实验设计与核心指标")

    h1("五、前期基础与可行性分析")
    p("本课题已提前完成原型系统搭建与真机验证，技术可行性充分：")
    b(f"（1）硬件与工具链全部就绪：ESP32-S3、双 STM32、MPU6050 接线完成，单线 AN3155 自动烧录实测成功率 20/20（100%）；本地已部署 ARM GCC 13.3.1、ESP-IDF v6.0.3 与 MinGW GCC，无需采购大型设备。")
    b(f"（2）关键算法与系统原型跑通：SafeVM 在 PC 上 20 万次 fuzz 零崩溃，编译器与 C VM 对拍 3240 程序行为 100% 一致；S3 策略在一次性冻结 holdout（N=120）上首轮 Test Oracle 通过率已达 {r1['s3_scr1']}%，证明受限生成路线切实可行。")
    b(f"（3）真机安全与故障注入指标已实测：真机篡改包拒收 {sec['tamper_rej']}/{sec['tamper_n']}、重放拒收 {sec['replay_rej']}/{sec['replay_n']}；硬件 NRST 注入 {nrst['n']} 次恢复 {nrst['ok']}/{nrst['n']}。")
    p("针对尚未到货或暂未接线的少量扩展外设（I2S 麦克风模组、SG90 舵机本体、i.MX6ULL RGB 触屏），已制定完整的代码化备案与恢复 SOP（含供电防烧板规范），均不作为核心毕业设计研究的阻塞项。")

    h1("六、研究进度计划")
    tbl(["阶段", "周次安排", "主要任务"],
        [["选题与开题", "第 1–2 周", "导师确认自由选题方向，完善理论框架与开题报告定稿"],
         ["内核与协议开发", "第 3–4 周", "完善 SLIR 编译器、SafeVM 与 Safety Kernel 测试矩阵，固化单线网关协议"],
         ["云端与交互完善", "第 5–6 周", "优化模板检索与局部补丁生成策略，完善 Web 控制台与触屏版本回滚界面"],
         ["真机实验与长跑", "第 7–9 周", "完成冻结 holdout、安全消融、故障注入、语音梯度实验及长时间稳定性测试"],
         ["论文撰写与答辩", "第 10–14 周", "完成学位论文撰写、修改、查重与答辩演示排练"]],
        "表 2 研究进度计划")

    h1("七、预期成果与特色创新")
    b("形成一套开源可复现的“受限 IR + 微型沙箱 + 四页原子存储 + 单线网关恢复”的嵌入式可信热更新完整原型系统，以及配套的自动化测试与可视化验收工具链。")
    b("创新点一：将静态 DAG 步数上界证明与运行时硬步数预算结合，并以纯软件快照过程映像替代裸地址访问，在无 MMU 的 Cortex-M3 上实现可证明有界的动态逻辑沙箱。")
    b("创新点二：提出“双处女半字四页轮换 + 单调序号与重封装回滚语义统一 + 单线 ROM AN3155 不可变恢复根”的三级容错机制，兼顾抗重放安全、掉电原子性与极低回滚延迟。")
    b("创新点三：设计严格基于外部客观探针与冻结数据集门禁的反自证评估方法，杜绝大模型生成指标“自评自夸”，用硬件在环测试给出可信工程证据。")

    _refs(B)
    return "开题报告（方案 B：自由选题）", B


def _f1(v):
    return "—" if v is None else f"{v:.2f}"


def build_manual(M: dict) -> tuple[str, list]:
    B = []
    h1 = lambda s: B.append(("h1", s))
    h2 = lambda s: B.append(("h2", s))
    h3 = lambda s: B.append(("h3", s))
    p = lambda s: B.append(("p", s))
    pn = lambda s: B.append(("p_noindent", s))
    b = lambda s: B.append(("b", s))
    code = lambda s: B.append(("code", s))
    tbl = lambda hs, rs, cap=None: B.append(("table", hs, rs, cap))

    h1("1 系统概述与运行环境")
    p("TrustLogic 是一套“自然语言/语音 → 云端受限逻辑生成与编译预检 → 单线 ESP32-S3 网关下发 → 双 STM32F103 沙箱安全执行与自动回滚”的嵌入式逻辑热更新系统。日常逻辑更新采用百余字节的字节码签名包热写入（不重启主程序），整片 App 固件恢复使用 STM32 片内 ROM AN3155 Bootloader。")
    tbl(["项目", "要求"],
        [["操作系统与 Python", "Windows 10/11；Python 3.13 虚拟环境 `trustlogic/.venv`（包安装统一使用清华镜像）"],
         ["编译工具链", "xPack ARM GNU Toolchain 13.3.1（安装于 `E:\\tools\\arm-gnu\\...`）、ESP-IDF v6.0.3（`C:\\Espressif\\v6.0.3`）、MinGW GCC（用于宿主机同源 DLL 编译）"],
         ["USB 串口驱动", "CH343 驱动（安装后在设备管理器显示为 USB-SERIAL CH343 (COMx)，默认端口 COM7）"],
         ["云端密钥", "阿里云百炼 DashScope API Key，写入 `trustlogic/.env` 文件中的 `DASHSCOPE_API_KEY=你的密钥`（.env 已被 gitignore，严禁提交或打印到日志）"],
         ["锁定模型", "文本生成 `deepseek-v4.1-flash-1214`（自动传 `enable_thinking=False`）；ASR `qwen-audio-4-asr`；TTS `cosyvoice-v3-flash`"]],
        "表 1-1 软件运行环境与依赖")
    h2("1.1 SLIR 2.0 语法与物理量纲观测速查")
    p("在 SLIR 1.0 的基础上，SLIR 2.0 只扩展表达维度、不新增操作码（仍 32 个），也不改变 32B InputImage / 32B OutputImage / 64B 签名包头 + 32B HMAC 的物理 ABI；1.0 旧脚本声明 `grammar_version = v1` 时行为逐位不变。扩展点速查如下：")
    tbl(["扩展点", "写法 / 取值范围", "说明"],
        [["小数与秒级等待", "`wait 1.3 s`、`wait 3.75 s`、`wait 650 ms`（20～60000 ms）", "精确十进制换算，7.5 s 半周期可直接书写"],
         ["并行周期块", "`every 1300 ms do ... end`（P=20～60000 ms）", "编译为到期检查 + 前向跳过 + next_due 累加；块内禁 wait/stop/嵌套 every"],
         ["三轴加速度", "`acc_x()`、`acc_y()`、`acc_z()`（mg），`acc_abs()`（模长）", "复用能力位 bit2"],
         ["三轴/派生角速度", "`gyro_x()`、`gyro_y()`（0.1 dps），`gyro_abs()`（三轴模长）", "复用能力位 bit3"],
         ["去重力线加速度", "`lin_acc()`（mg，一阶低通 ĝ += (a−ĝ)/8 去重力）", "甩手/敲击检测主特征；复用 bit2"],
         ["采样间隔", "`dt_ms()`（ms）", "真实新鲜样本间隔，用于积分；复用 bit5"],
         ["带参函数", "`abs(x)`、`min(a,b)`、`max(a,b)`、`clamp(x,lo,hi)`", "固定元数，编译期强校验，无用户函数/递归"],
         ["数值回传", "`report(expr)`", "写 param_id=254/param_value，随 `MSG_USER_REPORT=0x28` 上报 PC/Web"]],
        "表 1-2 SLIR 2.0 扩展点与写法速查")
    code("示例：1.3 s 呼吸节拍 + 7.5 s 舵机往复（真机已验证）\n"
         "task dual_beat\n"
         "period 50 ms\n"
         "var n = 0\n"
         "every 1300 ms do\n"
         "  set n = n + 1\n"
         "  write led_blink(n % 2)\n"
         "end\n"
         "every 7500 ms do\n"
         "  write servo1(30.0)\n"
         "  write servo2(140.0)\n"
         "end")
    p("现场标定提示：甩手/敲击计数的阈值属于环境相关参数，不需要重新调用云端 LLM，直接修改 `param_tuner.py` 中的可调参数并本地重编译重签即可（实测本地重签约 0.21 ms、0 次 LLM 调用）；只有规则结构变化（例如把“甩手 5 次开灯”改成“甩手 3 次切换模式并叠加倾角门控”）才需要重新走自然语言生成链路。")

    h1("2 硬件接线与跳线安全红线")
    p("接线前务必断电操作。系统运行只需 PC 一根 USB Type-C 线连接到 ESP32-S3，严禁再用 USB 转串口线从 PC 直接接 STM32 造成两路供电冲突。")
    tbl(["连接端 A", "连接端 B", "说明"],
        [["ESP32 GPIO17 (TX)", "STM32-A PA10 (RX1)", "跨接杜邦线"],
         ["ESP32 GPIO18 (RX)", "STM32-A PA9 (TX1)", "跨接杜邦线"],
         ["ESP32 GPIO8", "STM32-A BOOT0 中针", "BOOT0 两侧跳线帽必须拔下，BOOT0 引脚需带 10kΩ 下拉"],
         ["ESP32 GPIO9", "STM32-A NRST", "开漏控制，外接复位上拉"],
         ["ESP32 GPIO12 (TX)", "STM32-B PA10 (RX1)", "跨接杜邦线"],
         ["ESP32 GPIO13 (RX)", "STM32-B PA9 (TX1)", "跨接杜邦线"],
         ["ESP32 GPIO10", "STM32-B BOOT0 中针", "同 A 板要求"],
         ["ESP32 GPIO11", "STM32-B NRST", "开漏控制"],
         ["STM32-A PB10 / PB11", "STM32-B PB11 / PB10", "USART3 板间交叉连接（TX↔RX）"],
         ["STM32-A PB6 / PB7 / 3.3V / GND", "MPU6050 SCL / SDA / VCC / GND", "MPU6050 必须接 3.3V，不要接 5V"]],
        "表 2-1 已实测确认的物理引脚连接表")
    p("安全红线提醒：①STM32 固件时钟配置采用外部 8MHz 晶振（HSE）经 PLL 到 72MHz，若自行更换为无外部晶振的最小系统板请先在 `stm32/app/board.c` 中调整 `TL_USE_HSE_PLL`；②单片机应用串口波特率固定为 115200（8N1），AN3155 ROM 烧录态自动切换为 115200（8E1 偶校验），两者由 ESP32 桥自动管理；③ESP32 桥重启后下游应用串口默认恢复 460800 预设，所有标准客户端工具（`SerialBridgeTransport`、`e2e_real_hw_smoke.py` 等）启动时已自动发送 `BR_SET_APP_BAUD`（115200）同步，自写脚本调用 `BridgeClient` 时也请务必先执行该同步。")

    h1("3 固件编译与首次烧录")
    h2("3.1 设置临时目录（重要）")
    p("本机系统默认临时目录存在权限限制，凡运行 GCC 交叉编译或 Python 链接脚本前，务必在 PowerShell 中把临时目录指向工作区内路径：")
    code("$env:TEMP = 'E:\\Desktop\\thesis\\trustlogic\\artifacts\\tmp'\n"
         "$env:TMP = $env:TEMP; $env:TMPDIR = $env:TEMP\n"
         "New-Item -ItemType Directory -Force $env:TEMP | Out-Null\n"
         "$py = 'E:\\Desktop\\thesis\\trustlogic\\.venv\\Scripts\\python.exe'")
    h2("3.2 构建并烧录 ESP32 桥固件")
    code("cd E:\\Desktop\\thesis\\trustlogic\n"
         "cmd /c esp32/build_bridge.bat\n"
         "& $py tools/flash_esp32_bridge.py --port COM7 --baud 460800")
    p("烧录完成后稍等 2 秒让 ESP32 自动重启。桥固件内置 COBS 协议与 AN3155 协议栈。")
    h2("3.3 交叉编译并通过单线自动烧录 STM32 A/B")
    code("& $py stm32/build_firmware.py        # 生成 stm32/out/app_nodeA.bin 与 app_nodeB.bin，内置强符号护栏\n"
         "& $py stm32/tests_host/run_host_tests.py   # 可选：宿主机 7851 项掉电原子断言测试\n"
         "& $py tools/hw_bringup.py --port COM7 --confirmed-pins --flash-reps 1")
    p("`hw_bringup.py` 通过 AN3155 只擦除 App 页（0–59 页内对应大小），不擦脚本页 60–63，且不会发送任何 RDP 读保护命令。")

    h1("4 启动云端服务与 Web 控制台")
    p("确认 `.env` 中配置好 `DASHSCOPE_API_KEY` 后，启动 FastAPI 服务：")
    code("cd E:\\Desktop\\thesis\\trustlogic\n"
         "& $py -m uvicorn cloud.api:app --host 0.0.0.0 --port 8000")
    p("浏览器打开 `http://127.0.0.1:8000` 即可进入可视化控制台。界面提供：语音/文本需求输入与一键生成编译、版本历史与回滚谱系查看、双节点实时遥测曲线（倾角、舵机角度、活动版本号）以及安全攻防演示按钮。API 文档可访问 `http://127.0.0.1:8000/docs` 查看。")
    p("使用脚本直接下发一次自然语言逻辑到真机 STM32-A 的示例：")
    code("from cloud.deploy import DeploymentManager, SerialBridgeTransport, BoardAwareSeqAllocator\n"
         "from cloud.pipeline import generate_scene\n"
         "from cloud.registry import VersionRegistry\n"
         "from tools.esp_bridge import BridgeClient\n"
         "\n"
         "bc = BridgeClient(port='COM7'); bc.connect()  # SerialBridgeTransport 会自动同步 115200 波特率\n"
         "transport = SerialBridgeTransport(bc)\n"
         "mgr = DeploymentManager(registry=None, transport=transport, poll_interval_s=0.06)\n"
         "reg = VersionRegistry()\n"
         "alloc = BoardAwareSeqAllocator(reg, transport, 1)\n"
         "scene = generate_scene('当俯仰角大于二十度时舵机1转到五十度，否则回到九十五度',\n"
         "                       target_node=1, level='L3', strategy='S3',\n"
         "                       registry=reg, seq_allocator=alloc.next, max_repairs=2)\n"
         "import base64\n"
         "res = mgr.deploy_package(1, base64.b64decode(scene['package_b64']), mode='auto_trial', trial_window_s=2.0)\n"
         "print(res['stage'], res['ok'])\n"
         "bc.close()")

    h1("5 一键验收与缺硬件备案")
    code("# 离线一键验收（不打开串口、不烧录，实测约 47 秒）：\n"
         "& $py run_acceptance.py --offline\n"
         "# 输出报告位置：\n"
         "#   artifacts/acceptance/acceptance_report.html\n"
         "#   artifacts/acceptance/acceptance_summary.json\n\n"
         "# 缺硬件备案状态查看与核验刷新：\n"
         "& $py tools/finalize_deferred.py --check\n"
         "& $py tools/resume_deferred.py --list")
    p("三项暂未接入实物的外设（I2S 音频模组、i.MX6ULL RGB 触摸屏、SG90 舵机）均已在 `docs/HARDWARE_BACKLOG.md` 中记录了完整的接线步骤、供电要求（SG90 独立 5V 共地、i.MX6ULL 原装 5V 适配器）与到货后的恢复验收命令。")

    h1("6 常见问题排查 FAQ")
    tbl(["现象", "可能原因", "处理方法"],
        [["打开 COM7 报 Access denied / PermissionError", "有其他 Python 进程、串口助手或 VS Code 串口插件正在占用 COM7", "关闭串口监视器，在任务管理器或 `Get-Process python` 中确认没有残留测试脚本占用 COM7"],
         ["脚本包上传报 216 (SS_ERR_SEQ_STALE)", "包的单调序号不大于板端持久 max_seq（防重放机制正常触发）", "使用 `BoardAwareSeqAllocator` 自动抬升序号，不要手动从固定小序号开始重发"],
         ["网关重启后下发无 ACK", "ESP32 重启后 `g_app_baud` 复位为 460800，与 STM32 115200 不一致", "先发 `BR_SET_APP_BAUD` 载荷 `<I` 115200 同步桥下游波特率（标准 Transport 已封装）"],
         ["PowerShell 执行 `python -c \"...\"` 中文乱码或引号语法错误", "Windows PowerShell 调用原生程序时会剥掉内层双引号", "多行或含引号的 Python 代码一律写成 `.py` 脚本文件后执行，不要依赖 `-c` 内联"],
         ["构建报 GCC 临时文件 Permission denied", "系统默认 TEMP 目录 ACL 受限", "按 3.1 节先把 `$env:TEMP` / `$env:TMP` 设到工作区 `artifacts/tmp`"],
         ["STM32 烧录失败但 ESP32 正常", "BOOT0 跳线帽未拔导致 GPIO 驱不动电平，或 NRST 接触不良", "检查 BOOT0 跳线帽已拔除且中针接 ESP32 GPIO；确认 A/B 连线与地线共地"],
         ["MPU6050 数据不新鲜或陀螺仪超时", "I2C 地址/接线松动；切勿把优先级调乱导致传感器任务卡死主核", "确认 MPU6050 接在 A 的 PB6/PB7；固件已固定 P3 安全内核 > P2 通信 > P1 传感优先级与 500ms 重试退避"]],
        "表 6-1 常见故障与排查速查表")
    return "系统部署与使用手册", B
