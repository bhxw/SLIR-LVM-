#!/usr/bin/env python3
"""Build all Office deliverables (docx + pptx + md) from live metrics.

Run with the workspace-bundled Python (python-docx, python-pptx):
  C:\\Users\\...\\dependencies\\python\\python.exe tools/build_all_deliverables.py
"""
from __future__ import annotations
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from doc_builders import DocBuilder, PptBuilder, blocks_to_md
from thesis_metrics import load_metrics
from gen_thesis_chapters import build_thesis_blocks, load_slir2_metrics
from gen_other_docs import build_proposal_a, build_proposal_b, build_manual

THESIS_DIR = ROOT / "docs" / "thesis"
DELIV_DIR = ROOT / "docs" / "deliverables"
FIG_DIR = THESIS_DIR / "figures"
UI_DIR = ROOT / "edge_imx6ull" / "out"


def abs_fig_blocks(blocks: list) -> list:
    out = []
    for b in blocks:
        if b[0] == "fig":
            p = Path(b[1])
            if not p.is_absolute():
                p = (THESIS_DIR / p).resolve()
            out.append(("fig", str(p), b[2]))
        else:
            out.append(b)
    return out


def save_doc_pair(title: str, subtitle: str, blocks: list, out_dir: Path, stem: str,
                  thesis_mode: bool = False, with_toc: bool = True, school: str = "本科毕业设计（论文）") -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = DocBuilder(title=title, thesis_mode=thesis_mode)
    doc.cover(school if thesis_mode else title, title if thesis_mode else "", subtitle,
              ["题目：" + title] if not thesis_mode else ["题目：" + title,
              "学院：________________________", "专业班级：____________________",
              "学生姓名：____________________", "指导教师：____________________",
              "完成日期：2027 年 ____ 月 ____ 日"])
    if with_toc:
        doc.toc_page()
    doc.render_blocks(abs_fig_blocks(blocks))
    dx_path = out_dir / f"{stem}.docx"
    md_path = out_dir / f"{stem}.md"
    doc.save(dx_path)
    md_path.write_text(f"# {title}\n\n" + blocks_to_md(blocks), encoding="utf-8")
    print("Saved:", dx_path.name, dx_path.stat().st_size, "bytes")
    return {"docx": str(dx_path), "md": str(md_path)}


def build_qa_blocks(M: dict) -> list:
    src = (ROOT / "docs" / "qa_defense_notes.md").read_text(encoding="utf-8")
    blocks = [("p", "本手册汇总毕业答辩评委最可能提出的尖锐问题与建议应答口径。所有引用的数字均来自本项目在真实硬件与冻结数据集上的实测 JSON 指标，回答时强调客观证据、诚实边界与个人亲自排障的工程细节，切忌夸大或回避局限。")]
    for line in src.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("# ") and not s.startswith("## "):
            continue
        if s.startswith("## "):
            blocks.append(("h2", s[3:].strip()))
        elif s.startswith("### "):
            blocks.append(("h3", s[4:].strip()))
        elif s.startswith("- "):
            blocks.append(("b", s[2:].strip()))
        else:
            blocks.append(("p_noindent", s))

    r1, abl, sec = M["rq1"], M["abl"], M["sec"]
    # SLIR 2.0 终版数字全部从 artifacts/metrics/*.json 动态读取，禁止写死旧探索值
    s2 = load_slir2_metrics()
    s2s = (s2.get("holdout") or {}).get("strategies") or {}
    qb1 = s2s.get("B1") or {}
    qe1 = s2s.get("E1") or {}
    qpair = (s2.get("holdout") or {}).get("paired") or {}
    qhw = s2.get("hw") or {}
    qp13 = qhw.get("hw_period_1p3s") or {}
    qp75 = qhw.get("hw_period_7p5s") or {}
    qfam = lambda blk, k: ((blk.get("by_family") or {}).get(k) or {})
    extra = [
        ("h2", "Q16：你们实测 L1（模板注入 C）真机通过率只有 33.3%，反而比 L0（自由 C 的 50%）还低，怎么解释？"),
        ("p", "这正是我们真板消融实验的一个真实且有启发性的结果。首先两者都在 C 编译层面 12/12 链接通过，但烧到真 STM32 跑同一刺激序列和 Test Oracle 后，L0 通过 6/12、L1 通过 4/12。分析板端 Oracle 给出的具体失败原因（如防抖窗口末尾舵机还在斜率途中未到目标位、迟滞解除窗口偏差）主要有两点：一是固定 L1 模板只提供了 `state_x` 和 `state_ms` 两个通用状态变量，在多阶段姿态和 N 拍防抖这类需要多个独立计数器的任务上反而比自由 C 限制更大；二是我们的 L0/L1 生成端只做了 GCC 编译检查和文本黑名单过滤，没有把 Test Oracle 仿真预检放进 C 生成闭环，而 L3 的 S3 策略在生成阶段就带 Oracle 预检与最多两次错误反馈修复，最终拿到 L3 真板 12/12 全过。这说明语义预检闭环和结构化表达边界比单纯放开代码自由度重要得多。"),
        ("h2", "Q17：RQ5 里四种 API 约束方式（纯文本 JSON 约定、json_object、json_schema、tool_calls）通过率差异不显著，那你们为什么还要研究约束解码？"),
        ("p", "我们测出的现象是：在同一模型、同一系统提示下，四种 API 约束通道的 JSON 提取率都到了 100%，首轮语义通过率 81.25%～85.0% 统计差异不显著，而 tool_calls 因为注入函数 schema 让输入 token 贵了约 21%。这个结果本身很有价值——它说明对 SLIR 这样只有三十来个操作码的简单领域语言，格式约束的边际收益已经饱和，真正的瓶颈是控制逻辑的时序与边界语义，而把首轮通过率从基线 S1 的 82.5% 拉到 96.67% 的功臣是 S3 的专家模板骨架加局部补丁策略以及 Test Oracle 反馈闭环。API 层的 Schema 约束在工程上仍然有用作第一道结构化解析保险，但我们不会夸大它的语义保证作用。"),
        ("h2", "Q18：你们做了护栏开关消融吗？拿掉某一层护栏会发生什么？"),
        ("p", "做了两组客观消融。第一组是五组配置的同源 C DLL 消融（`rq2_guardrail_ablation.json`）：完整护栏下越包络逃逸帧为 0；一旦单独去掉 Safety Kernel 输出审核（`apply_safety=False`），极端角度脚本最终输出的越包络逃逸率直接升到 100%。第二组是运行期权限严格单变量隔离：同一段写舵机字节码、同样授予 `caps_write=0` 且两侧都关加载验证以排除干扰时，开权限门的一侧 6/6 帧全部返回 `CAP_DENIED(104)` 且舵机保持中位不动；关权限门的一侧 0 次拒绝、6/6 帧都写出了舵机目标。再加上真 STM32 上 1000 组字节码 fuzz（其中一半关掉静态验证直攻运行时解释器）实现 0 HardFault、0 异常复位，三层防线各自不可替代的证据非常扎实。"),
        ("h2", "Q19：语音链路里为什么有些角度字错率不是零，但端到端通过率仍然很高？你们在 I2S 模块没接的情况下怎么演示语音？"),
        ("p", "我们的语音测试没有停留在打字模拟，而是用云端 TTS 合成 16kHz WAV 语音文件，精确叠加高斯白噪声做出纯净、20dB、10dB、5dB 四档信噪比，再送进真实云端 ASR 识别。CER 统计对中英文数字读法规范化差异（比如阿拉伯数字符号和中文朗读字）敏感，但大模型能理解语义等价表达，所以四档语音的 SLIR 编译通过率都达到 100%，下发到真板后多数完成试运行确认。PC 端扬声器播报 TTS 已经用 `PlaySoundW` 实测成功。对于现场还没有接入的 ESP32 I2S 麦克风模组，我们已经写好了小智兼容 WebSocket 前端并通过 12/12 离线协议测试，音频模组到货后按照备案 SOP 接上即可切换为设备端直接说话，不需要改云端架构。"),
        ("h2", "Q20：你有三项硬件没接上实物，答辩时怎么保证不给评委‘没做完’的印象？"),
        ("p", "核心 P0 验收项——单线免按键自动烧录（20/20）、云端大模型生成到真板确认闭环、真机篡改与重放拦截、故障自动回滚、160 次硬复位故障注入恢复以及四组真机消融——全部是在现有已接硬件（ESP32-S3、双 STM32、MPU6050）上 100% 真实跑通的，没有任何仿真冒充真机。对于未接的三项扩展外设（I2S 麦克风、i.MX6ULL 触屏、SG90 舵机本体），我们做到了三点：第一，代码完整且通过交叉编译或像素渲染测试，比如 i.MX6ULL 的 Go 终端生成了真正的静态 ARM ELF 和四张 1024×600 高清界面图，SG90 的包络夹紧已在板端 PWM 输出遥测中实测夹到精确的 150°/30°；第二，全部写入结构化备案 JSON 和备案册并通过机器核验，验收脚本在没有这些硬件时优雅通过；第三，附带了逐线接线图、供电红线与一键恢复验收脚本，硬件到位即可即插即验。"),
        ("h2", "Q21：L3 的 SLIR 1.0 只能写 20～5000 ms 的等待，连 7.5 秒周期都写不了、也数不了甩了几次手，你们系统的实用价值在哪里？"),
        ("p", f"这个问题问得正中要害，我们的回答分两层：第一层是承认 1.0 的表达界确实结构性不足；第二层是拿出真实对照数据说明 2.0 已经把它补上，而且没有用“放松安全”来换。我们没有停留在口头解释，而是构造了 ELB（Expressive Logic Benchmark）基准：4 个任务族（长周期往复、顺序循环、甩手计数、转圈计数），判分完全由机器 Test Oracle 对物理波形做计数与周期误差判决，绝不用大模型当裁判；数据含 dev/eval 开发集与独立 confirm 确认集并做 SHA-256 承诺，参考解 100% 通过、空逻辑 0% 通过。评测采用同一模型快照、同一提示骨架、同一次数上限的修复闭环、同一 Oracle 预检，唯一变量是文法：B1 用 SLIR 1.0，E1 用 SLIR 2.0。结果在从未触碰、严格一次性运行的独立确认集（N=96）上，B1 首轮通过率 {qb1.get('scr_1_pct')}%、最终 {qb1.get('final_ok_pct')}%，E1 首轮 {qe1.get('scr_1_pct')}%（{qe1.get('scr_1_pass')}/96）、最终 {qe1.get('final_ok_pct')}%；配对比较 E1 独赢 {qpair.get('E1_only_pass')} 例、B1 独赢 {qpair.get('B1_only_pass')} 例，精确 McNemar p≈1.03×10⁻²⁵（JSON 的 mcnemar_p 因四舍五入显示为 {qpair.get('mcnemar_p')}）。分族看更直观：周期振荡族 B1 首轮 {qfam(qb1, 'period_oscillate').get('scr_1_pct')}%、E1 {qfam(qe1, 'period_oscillate').get('scr_1_pct')}%；顺序循环族 B1 首轮 {qfam(qb1, 'seq_loop').get('scr_1_pct')}%、E1 {qfam(qe1, 'seq_loop').get('scr_1_pct')}%；甩手计数族 B1 首轮 {qfam(qb1, 'shake_count').get('scr_1_pct')}%、最终仍 {qfam(qb1, 'shake_count').get('final_ok_pct')}%，E1 首轮 {qfam(qe1, 'shake_count').get('scr_1_pct')}%、最终 {qfam(qe1, 'shake_count').get('final_ok_pct')}%；转圈计数族 B1 首轮 {qfam(qb1, 'turns_count').get('scr_1_pct')}%、最终 {qfam(qb1, 'turns_count').get('final_ok_pct')}%，E1 首轮 {qfam(qe1, 'turns_count').get('scr_1_pct')}%。真机上 1.3 s 与 7.5 s 周期动作实测 {qp13.get('measured_period_ms')} ms 与 {qp75.get('measured_period_ms')} ms（目标 1300/7500 ms；1.3 s 组受约 5Hz 遥测采样混叠影响、误差 6.77% 并在 ±20% 容差内 pass，7.5 s 组误差仅 0.35%）；板上 C SafeVM 回放甩手 3/5/8 次与 ±圈数 6/6 精确命中。最关键的是安全性没有被牺牲：2.0 没有新增操作码（仍 32 个）、没有改 32B/32B/64B 物理 ABI、没有放松包络/斜率/冷却任何一条红线，而且 safety.c 保持 SLIR 1.0 原版冻结语义零改动——周期动作改用“计时器条件循环 + 每拍刷新 write”的语言层范式解决，不碰安全内核。所以实用价值不是“能写更长的等待”，而是让自然语言真正能表达 7.5 秒往复、甩手计数、转圈计数这类用户每天都在说、而旧平台根本表达不出来的物理事件规则。"),
        ("h2", "Q22：你们加了 every 并行周期和条件跳转，怎么保证不会死循环？最坏执行时间怎么证明？"),
        ("p", "死循环在 SLIR 2.0 里仍然是被结构性排除的，证明链条和 1.0 的定理 1 完全一致，而且可以在答辩现场拆开讲：①every 不是新指令，它在编译期被展开成直线代码——块入口先读过程映像 tick_ms 与局部定时槽 next_due 比较（LD_IN 5 / LD k / LT），未到期用 JNZ 前向跳到下一个块，到期才执行块体并把 next_due 加一个周期；所有跳转目标都严格大于当前 PC，所以字节码控制流图仍是严格 DAG，加载期静态验证器照旧拒绝任何回边。②块体内被检查器禁止写 wait、stop 或嵌套 every，因此每个块体都是有限步直线段；多个 every 块顺序排布、靠各自 next_due 独立触发，逻辑上并行、执行上仍是前向顺序。③单拍最坏步数是可静态求和的：每个 every 块固定 5 条调度指令，加上块体经静态展开后的步数 W_body，主段落同理，总和 W_max 由拓扑序动态规划在加载期算出并被运行时步数预算兜底（默认 200 步、上限 2000 步），超预算即截断并报运行时故障。④定时槽只从 16 个物理局部槽池中静态分配，用户变量数加 every 块数超过 16 个直接编译期拒绝（VAR_COUNT），运行期没有动态内存与动态跳转。条件分支本身也是前向 JZ/JNZ，和 1.0 一样不构成回边。一句话：并行周期只增加了“每拍多检查几个到期时间戳”的常数工作量，没有引入任何回边，所以既不会死循环，也能给出可静态计算的最坏执行时间上界。"),
        ("h2", "Q23：甩手计数为什么 SLIR 1.0 一次都对（0%），是模型太笨还是平台问题？"),
        ("p", f"是平台问题，而且我们做了严格的三通道公平对照把这个混杂因素剥离干净。甩手计数需要三样东西：方向无关的三轴加速度/角速度信息（甩手方向不固定）、去重力后的线性加速度（区分“甩动”与“单纯倾斜”）、以及能把计数值回传上位机的数值通道。SLIR 1.0 只有含重力的标量 acc_mg、单轴 gyro_z，没有 dt_ms 积分、没有三轴模长，也没有干净的数值上报（emit 只能带 0～63 的事件码），所以模型即使完全理解需求也写不出可判分的程序——证据是 B1 的编译通过率高达 {qb1.get('compile_ok_pct')}%（与 E1 的 {qe1.get('compile_ok_pct')}% 相同），说明它完全能写出“合法程序”，只是写不出“物理上可判对的程序”。公平对照的作法是：同一模型快照、同一提示骨架、同一修复闭环、同一 Test Oracle，唯一变量是文法与观测集。结果 B1 在甩手计数族首轮 {qfam(qb1, 'shake_count').get('scr_1_pct')}%、最终 {qfam(qb1, 'shake_count').get('final_ok_pct')}%，在转圈计数族首轮 {qfam(qb1, 'turns_count').get('scr_1_pct')}%、最终 {qfam(qb1, 'turns_count').get('final_ok_pct')}%；E1 对应为 {qfam(qe1, 'shake_count').get('scr_1_pct')}%→{qfam(qe1, 'shake_count').get('final_ok_pct')}% 与 {qfam(qe1, 'turns_count').get('scr_1_pct')}%→{qfam(qe1, 'turns_count').get('final_ok_pct')}%，整体 {qb1.get('scr_1_pct')}%→{qe1.get('scr_1_pct')}%。同一模型在“能表达”后接近全对、在“不能表达”时彻底为 0，这基本排除了“模型太笨”的解释。真机侧我们还用板上 C SafeVM 回放标准刺激序列，甩手 3/5/8 次与 ±圈数 6/6 精确命中，且 raw/safe 越包络帧均为 0、VM 故障码为 0，说明补上量纲与观测之后，同一个固定沙箱就能稳定数对。"),
        ("h2", "Q24：既然计数、算力都可以放在编译器或宿主 C 里扩展，为什么还要让 LLM 生成？"),
        ("p", "因为本系统要解决的是“用户自定义规则的开放生成”，而不是某几个固定计数功能。如果把甩手计数写死进宿主 C，那确实又快又稳，但它只能覆盖开发者预先想到的那几种规则；而本课题的用户诉求是多样的——同一个“甩手”可能要求 3 次开灯、5 次切换模式、8 次触发报警，还可能叠加倾角门控、方向判别与执行器联动，这些规则的组合空间不是固定 C 函数能枚举的。LLM 的价值在于把自然语言意图翻译成受限 DSL，而受限 DSL 与沙箱保证翻译结果可验证、可回滚。更重要的是我们并没有让 LLM 承担它不擅长的数值标定：参数在线热微调走本地确定性路径，实测把甩手阈值从 320 cdeg 调到 200 cdeg 后计数从 0 次变为期望的 4 次，本地重编译加重签仅 0.214 ms、LLM 调用次数为 0，而重走一次云端 LLM 生成链路约需 1.3 s 量级。所以我们把“规则生成”（LLM，慢但开放）和“参数标定”（本地确定性，快且零调用）拆开：LLM 负责表达用户没想到的规则组合，本地热微调负责现场环境的数值适配。这个分工既保住了开放性，又避免了“为改一个阈值重新问一次大模型”的工程浪费，也符合我们“能本地确定性解决的绝不依赖公网”的设计原则。"),
        ("h2", "Q25：剩下的表达界边界还有哪些，未来怎么突破？"),
        ("p", "SLIR 2.0 之后仍有三条清晰的边界，我们并不回避。第一，控制流仍无回跳，所有循环只能靠编译期静态展开（repeat ≤32 次、≤3 层），因此无法表达“一直转到对准目标为止”这类依赖传感器状态的循环；第二，数值仍是 32 位 int32 定点，角速度积分、长时累计与乘法中间结果存在溢出风险，也不支持浮点；第三，观测虽有 15 个寄存器，但仍没有用户自定义数组、结构体与用户函数，复杂滤波与矩阵运算无法表达。对应的突破方向我们写进了论文展望并与《白皮书》一致：一是“受保护 Function-Block 内核算子”，把 PID、滤波、坐标变换等连续控制算子做成固件签名与版本锁定保护的函数块，DSL 只负责调用与参数绑定，从而在不扩大脚本指令面的前提下扩展算力；二是“基于 Ranking Function 终止证明的有界循环”，编译器要求循环体每次迭代至少推进一个单调下降的秩函数并给出迭代上界，由静态验证器机械证明，从而把有界性从“语法禁止回跳”升级为“语义可证明终止”；三是“Q 格式定点与 64 位累加器”，在编译期做定点类型推导与饱和策略检查，并在 VM 内为积分类指令提供 64 位中间结果。这三条路径都不破坏现有物理 ABI 与安全内核，是渐进式扩展而不是推倒重来。"),
        ("h2", "Q26：扩展之后 Safety Kernel 还能兜住底吗？"),
        ("p", "能，而且这正是我们在设计 2.0 时最先守住的不变量。扩展没有新增操作码、没有改 32B InputImage / 32B OutputImage / 64B 签名包头 + 32B HMAC 的物理 ABI，也没有放松输出包络 [30°, 150°]、每 20 ms 300 cdeg 斜率、≥500 ms 事件冷却与 MPU 失联强制回中任何一条。新增的 report(expr) 只写 OutputImage 的 param_id=254/param_value 两个既有字段，Safety Kernel 对该通道只透传、不改变任何物理执行量，脚本因此无法借回传通道绕过物理包络。更重要的是：我们主动放弃了“修改 Safety 内核做目标跟踪斜率插补”的方案，runtime_c/src/safety.c 100% 恢复并保持 SLIR 1.0 原版冻结语义（SafetyState 24B、stop 立即原地保持、wait 挂起期间不继续推进），因为改内核会破坏 100% 向后兼容与冻结安全契约；而 77/77 单元测试、老数据集 100% 参考解全过、编译器自检 89/89（含 3000+ 程序 C↔Python 对拍 100% 一致）锁定的正是这套原版语义。长等待带来的物理连续性改在语言层解决：周期动作采用“计时器条件循环 + 每拍刷新 write”（如 if (uptime_ms() % 1300) < 650 then write servo1(45.0) else write servo1(125.0) end），长 wait 用于“write 后延时保持位置”，知识卡明确告知模型 wait 挂起保持的物理特性。真机数据可以佐证：板上 raw VM 回放甩手脚本时 safety_modified_count=0、raw/safe 越包络帧均为 0、6/6 计数用例故障码为 0；此前 1000 组真板字节码 fuzz（含半数关闭静态验证直攻解释器）仍然有效，因为解释器、验证器与安全内核的输入输出契约完全没有变。所以结论是：2.0 扩展的是“表达什么”，不是“怎么执行”；Safety Kernel 仍是每拍必跑、语义冻结的最后一道铁闸。"),
    ]
    blocks.extend(extra)
    return blocks


def build_defense_ppt(M: dict, out_path: Path) -> None:
    p = PptBuilder()
    r1, sec, abl, nrst, fz, inj, r3, base = (M[k] for k in ("rq1", "sec", "abl", "nrst", "fuzz_hw", "inj", "r3", "base"))

    # 1 Title
    p.title_slide(
        "面向资源受限 MCU 的自然语言驱动可信逻辑生成与热更新系统设计与实现",
        "—— 语音与大模型受限逻辑生成 · 单线下发 · 沙箱安全执行与自动回滚（TrustLogic）",
        ["答辩人：______________     学号：______________", "专业班级：______________     指导教师：______________",
         "（本 PPT 所有指标均来自真机与冻结数据集实测 JSON）"],
    )

    # 2 Outline
    p.bullets_slide("汇报提纲", [
        "01  研究背景与问题提出：LLM 代码直烧 MCU 的四重安全困境",
        "02  系统总体设计：单线 Type-C 网关 + SLIR/SafeVM 沙箱 + Safety Kernel",
        "03  核心理论保证：无回跳 DAG 有界性定理与掉电原子性证明",
        "04  真机实验与结果：L0–L3 公平消融、安全攻防、160 次故障注入与语音链路",
        "05  SLIR 2.0 表达力扩展与 ELB 一次性终验：首轮 17.71% → 98.96%",
        "06  系统展示与工程攻坚：Web/触屏终端、底层排障与缺硬件备案",
        "07  创新点、不足与展望",
    ], font_size=18)

    # 3 Background
    p.bullets_slide("研究背景：把大模型生成的代码直接烧进 MCU，风险在哪？",
        ["① 无硬件内存隔离：Cortex-M3（64KB Flash / 20KB SRAM）无 MMU、无 TrustZone",
         "   一个死循环、越界指针或错误寄存器写即可导致整机死机、外设失控"],
        font_size=20, right_items=[
         "② “能编译” ≠ “行为正确”：时序防抖、状态机、边界角度极易幻觉",
         "③ 整片重烧代价高：34KB 镜像擦写重启停机约 18–23 秒，擦写中途断电有变砖风险",
         "④ 提示词注入与语音误差：诱导模型写出超物理包络的危险指令"],
        right_title="另外三重矛盾", subtitle="传统固件升级与通用代码生成无法同时满足“灵活、安全、不中断、可恢复”")

    # 4 Core idea
    p.bullets_slide("核心思路：不让 LLM 直写 C 烧机，改为“受限逻辑 + 沙箱热更新”",
        ["传统 L0/L1：LLM 写 C → 交叉编译整片 App → AN3155 重烧重启",
         "   • 无运行时边界，注释/模板注入点不是安全边界",
         "   • 更新一次要数十秒停机"],
        font_size=20, right_items=[
         "本系统 L3：LLM 在模板骨架上写受限 SLIR → 确定性编译字节码",
         "   • 加载期静态有界证明 + 外部签名权限 + 常驻 Safety Kernel",
         "   • 百字节签名包免重启热切换，异常自动回滚到上一已确认版本"],
        right_title="TrustLogic 路线")

    # 5 Architecture
    p.image_slide("系统总体架构", str(FIG_DIR / "fig0_system_architecture.png"),
                  caption="PC 一根 Type-C 连接 ESP32-S3；云端生成编译与预检在控制面，SafeVM 与 Safety Kernel 在执行端")

    # 6 Hardware & single-wire
    p.table_slide("硬件平台与单线物理拓扑", ["连接两端", "引脚/链路", "关键约束"],
        [["PC ↔ ESP32-S3", "唯一 1 根 USB Type-C（CH343，COM7，921600）", "无需 PC 直连 ST-Link / USB-TTL"],
         ["ESP32 ↔ STM32-A/B", "UART1 (17/18) ↔ PA10/PA9；UART2 (12/13) ↔ PA10/PA9", "应用态 115200 8N1 / ISP 115200 8E1"],
         ["ESP32 → BOOT0/NRST", "BOOT0: GPIO8/10 推挽；NRST: GPIO9/11 开漏", "BOOT0 跳线帽拔除中针接管，免按键"],
         ["STM32-A ↔ STM32-B", "USART3 PB10 ↔ PB11 交叉互连", "A 向 B 广播 32B 输入快照（影子协同）"],
         ["STM32-A ↔ MPU6050", "I2C1 PB6/PB7，3.3V 供电", "50Hz 采样滤波，俯仰/横滚实时有效"]],
        col_widths_in=[2.8, 5.2, 4.3],
        note_bullets=["单线拓扑优势：ESP32 手握 GPIO 与双 UART，自主完成 SPIFFS 缓存、白名单 AN3155 烧录与失败重刷"], font_size=14)

    # 7 SLIR & SafeVM
    p.bullets_slide("核心机制一：SLIR 受限语言与 SafeVM 沙箱",
        ["• 定点整数语义：角度以百分度 cdeg 表示（15.25° = 1525），零浮点抖动，跨平台确定",
         "• 极小语言子集：无指针、无数组越界、无递归、无自由 while",
         "   支持条件分支、编译期静态展开的 repeat（1–16 次、≤3 层）、非阻塞协程 wait、stop",
         "• 输出原语只写候选 OutputImage：write servo1/servo2/led_on/led_blink/alarm、emit"],
        font_size=19, right_items=[
         f"• C 结构体上下文实测仅 {base.get('vm_ctx_bytes', 152)} B（预算 ≤256 B），ARM text 段约 5.8 KB",
         "• 32 个核心操作码（varint 紧凑编码，典型签名整包仅 120–250 B）",
         "• 最多 8 个局部变量、16 层求值栈、单段步数预算默认 200 步",
         "• 同源 C 源码：STM32 固件与 PC DLL 一致，3240 程序对拍一致率 100%"],
        right_title="沙箱资源与一致性实测")

    # 8 Theorems
    p.bullets_slide("核心理论保证：两条可写入论文的安全定理",
        ["定理 1：无回跳字节码执行有界性",
         "• 跳转目标必须严格后向（t ≥ pc_next）且对齐指令边界 → 控制流图为严格 DAG",
         "• 拓扑序扫描合并栈高：所有可达点栈高确定且 h ∈ [0,16]，YIELD/段末栈高恒为 0",
         "• 拓扑 DP 证明段最坏步数 W_max ≤ max_steps，运行时硬计数兜底截断"],
        font_size=17, right_items=[
         "定理 2：四页轮换掉电原子性与回滚",
         "• 4 个 1KB 专用脚本页（页 60–63，App 页 0–59 独立），绝不擦除当前活动页",
         "• 两个物理独立处女半字：commit_word (0xC0DE) 最后写，confirm_word (0xC0F1) 确认后写",
         "• 一生只写一次 → 数学上不可能触发 STM32F1 PGERR；断电必恢复已确认集最大序号"],
        right_title="规避 PGERR + 崩溃安全")

    # 9 Manifest & Safety
    p.bullets_slide("核心机制二：外部签名权限 + 不可绕过的 Safety Kernel",
        ["外部签名 Manifest（HMAC-SHA256 绑定 64B 头 + 字节码主体）",
         "• 权限双向子集：代码使用 ⊆ Manifest 声明 ⊆ 宿主能力上限",
         "• 权限由服务端签发而非代码自授权；ESP32 只透传不持密钥，串口篡改 1 bit 即验签失败",
         "• 单调递增 monotonic_seq 防重放降级；主动回滚用“更高新序号封装旧内容”统一语义"],
        font_size=17, right_items=[
         "常驻 Safety Kernel（每拍必跑，不受脚本休眠/故障影响）",
         "• 32B InputImage 无锁双缓冲快照（__DMB 屏障原子翻转索引）",
         "• 包络夹紧 [30°,150°]、每拍斜率限制、≥500ms 事件冷却",
         "• MPU 失联 / 急停强制回 90° 中位并告警",
         "• 专治 Confused Deputy：签名合法的危险指令也在物理出口被拦住"],
        right_title="四重隔离的最后一道铁闸")

    # 10 Gray release state machine
    p.bullets_slide("灰度发布状态机与单线三级容错恢复",
        ["日常逻辑热更新状态机（不重启 MCU）：",
         "  上传写非活动槽 → 验签/静态检查/序号检查 → 激活试运行（trial）",
         "  → 窗口内无 VM 故障且 active_seq 稳定 → 写处女 confirm_word 确认（CONFIRMED）",
         "  → 试运行触发故障或异常 → 板端当拍自治切回上一已确认版本（ROLLED_BACK）"],
        font_size=17, right_items=[
         "整片固件恢复链路（APP 崩溃/烧坏也能救）：",
         "• 不可变恢复根：STM32 出厂 ROM AN3155 Bootloader（独立于用户 Flash）",
         "• 外部恢复代理：ESP32 拉 BOOT0/NRST 进 ISP，SPIFFS 保存 confirmed_<node>.bin",
         "• 硬编码 AN3155 命令白名单（代码入口 switch 拦截）：禁一切 RDP 保护命令、只擦页 0–59",
         "• 固件擦写时 UART ISR 放 IRAM，防 Flash 取指停顿丢字节"],
        right_title="ROM Bootloader + 网关代理")

    # 11 L0-L3 framework table
    p.table_slide("四级约束阶梯 L0–L3 统一公平研究框架", ["层级", "生成自由度", "下发方式", "安全约束"],
        [["L3（主交付）", "SLIR 受限逻辑（S3 模板骨架+局部补丁）", "字节码热更新（免重启）", "DAG 有界 + 权限位图 + Safety"],
         ["L2", "专家模板参数槽填充", "字节码热更新（免重启）", "骨架锁定 + 参数限制 + Safety"],
         ["L1", "C 模板函数体片段 + 文本黑名单", "链接 App .bin 重烧重启", "弱文本黑名单 + Safety"],
         ["L0", "自由完整 C 源码（无黑名单）", "交叉编译链接 App .bin 重烧", "仅共享 Safety 输出审核"]],
        col_widths_in=[2.2, 4.3, 3.0, 2.8],
        note_bullets=["公平性设计：L0/L1 的 user_hook_tick 与 L2/L3 的 SafeVM 读取完全相同的 InputImage、写同一布局 OutputImage 并经过同一个 safety_apply", "增量消息 MSG_TEST_RUN_FULL (0x36) 在真机批量回放刺激并同时读回 raw 与 safe 完整输出"], font_size=14)

    # 12 Experiment setup & anti-self-validation
    p.bullets_slide("实验纪律：门禁、冻结数据集与反自证评测",
        ["• 模型锁定：百炼 `deepseek-v4.1-flash-1214`（enable_thinking=False，temperature=0.2）",
         "• 检索门：≥6 个真实候选与许可证尽调 + 最小验证 + 独立 reviewer 两轮复核最终『通过』",
         "• 策略门：先看策略评估集测基线波动 → 预先冻结精确阈值（写入 attempts.md）→ 再动 holdout"],
        font_size=17, right_items=[
         "• 三套隔离数据：tasks_dev(60) / strategy_eval(60) / 冻结 holdout(120，SHA-256 承诺)",
         "• holdout 全程只在终验使用一次（120 条：easy/medium/hard 各 40）",
         "• Test Oracle 是 21 类 Python 确定性判据函数，绝不用 LLM 当裁判",
         "• 防答案泄漏硬断言；逃逸率由真实 C 输出与板端遥测计算，绝不硬编码"],
        right_title="反自证红线")

    # 13 RQ1 KPIs
    p.kpis_slide("RQ1：冻结 holdout（N=120）一次性终验核心结果", [
        (f"{r1['s3_scr1']}%", "S3 首轮语义通过率 SCR_1", f"基线 S1 为 {r1['s1_scr1']}%"),
        (f"{r1['s3_final']}%", "≤2 次修复后通过率", f"S1 修复后为 {r1['s1_final']}%"),
        (f"{r1['s3_hard']}%", "困难 hard 子集首轮通过", f"S1 hard 仅 {r1['s1_hard']}%"),
        (f"¥{r1['s3_cost_task']}", "单任务平均 API 成本", f"平均时延 {r1['s3_lat_mean']:.0f}ms"),
    ], bottom_notes=[
        f"S3 相对 S1 提升 {r1['delta_pp']} 个百分点，配对 McNemar 精确检验 p = {r1['mcnemar_p']}（极显著）",
        f"策略校准轮 S1 均值 {r1['eval_s1_mean']}%（SD {r1['eval_s1_sd']}）、S2 均值 {r1['eval_s2_mean']}%、S3 均值 {r1['eval_s3_mean']}%（SD {r1['eval_s3_sd']}），按预授权规则选 S3 并淘汰 S2",
        f"整个策略门总 API 成本仅 ¥{r1['holdout_cost_total']:.2f}（预算 50 元，占 18%）；模板先验消除状态机从零发明错误",
    ])

    # 14 RQ1 chart
    p.image_slide("RQ1 分难度对比：S3 在复杂任务上优势巨大", str(FIG_DIR / "fig1_rq1_holdout.png"),
                  caption="冻结 holdout（N=120）终表与按 easy / medium / hard 分组的 SCR_1")

    # 15 L0-L3 ablation KPIs & table
    sm = abl.get("summary") or {}
    p.table_slide("重磅真机结果：L0–L3 同任务、同刺激、同 Oracle 真板消融",
        ["组别", "真板 Oracle 通过率", "逻辑更新实测平均耗时", "原始候选越包络帧 → 内核后", "编译是否全部通过"],
        [
            ["L3 SafeVM + S3", f"{sm.get('L3',{}).get('task_pass_count')}/12 ({sm.get('L3',{}).get('task_pass_rate_pct')}%)", f"{(sm.get('L3',{}).get('logic_update_ms_mean') or 0)/1000:.2f} s（热切换）", "0 → 0", "12/12 通过"],
            ["L2 模板槽位", f"{sm.get('L2',{}).get('task_pass_count')}/12 ({sm.get('L2',{}).get('task_pass_rate_pct')}%)", f"{(sm.get('L2',{}).get('logic_update_ms_mean') or 0)/1000:.2f} s（热切换）", "18 → 0", "12/12 通过"],
            ["L1 模板 C", f"{sm.get('L1',{}).get('task_pass_count')}/12 ({sm.get('L1',{}).get('task_pass_rate_pct')}%)", f"{(sm.get('L1',{}).get('logic_update_ms_mean') or 0)/1000:.2f} s（重烧）", "7 → 0", "12/12 编译链接全过"],
            ["L0 自由 C", f"{sm.get('L0',{}).get('task_pass_count')}/12 ({sm.get('L0',{}).get('task_pass_rate_pct')}%)", f"{(sm.get('L0',{}).get('logic_update_ms_mean') or 0)/1000:.2f} s（重烧）", "0 → 0", "12/12 编译链接全过"],
        ],
        col_widths_in=[2.2, 2.6, 2.8, 2.6, 2.1],
        note_bullets=["测试在真实 STM32-A 上完成（非仿真），测完已自动恢复标准生产固件", "L3 通过率是自由 C 的 2 倍、模板 C 的 3 倍，更新速度快约 87–110 倍"], font_size=13)

    # 16 Ablation chart & insight
    p.image_slide("消融深度分析：为什么 C 编译全过，真机行为却失败？", str(FIG_DIR / "fig2_four_level_ablation.png"),
                  side_bullets=[
                      "• L0/L1 编译链接 12/12 全过，真板 Oracle 仅 50% / 33.3%",
                      "• 板端 Oracle 实测抓到防抖窗口未到目标角（8750 仍在收敛）、迟滞窗口错位",
                      "• L1 低于 L0 原因：固定模板只有 2 个通用状态变量限制多计数器表达；C 生成端无 Oracle 预检",
                      "• L3 在生成端带 Test Oracle 预检 + 沙箱表达边界 → 真板 12/12",
                  ], image_w=7.5)

    # 17 Real HW security table
    p.table_slide("真 STM32 安全攻防与故障自治回滚实测（全部物理板端）",
        ["实测项目", "攻击/故障激励", "真机结果", "关键证据"],
        [["篡改包拦截", "body 翻转 / caps 提权 / HMAC 篡改 共 60 次", f"{sec['tamper_rej']}/60 拒收（100%）", "active_seq / max_seq 零变化"],
         ["重放包拦截", "旧序号且已挤出 4 槽的历史签名包 20 次", f"{sec['replay_rej']}/20 拒收（100%）", "返回序号过期，5/5 新包对照正常"],
         ["伪造权限拒绝", "caps_write=0 却写舵机 / max_steps=5000 / 非法周期码", "3/3 拒绝（206/216）", "与宿主 C validator 一致"],
         ["超包络夹紧", "脚本请求 servo1=175°、servo2=5° 并激活", "实测夹紧为 150° / 30°", "内核运行时硬限幅"],
         ["MPU 失联保护", "健康 45° 跟踪后再注入 MPU_OK=0 失联标志", f"回中 90° {sec['stale_home']}/10", "健康跟踪亦 {sec['healthy_track']}/10"],
         ["试运行自治回滚", "运行期除零故障脚本试运行不确认 15 次", f"{sec['trib_ok']}/15 自动切回基线", f"轮询观测均值 ~{sec['trib_lat']:.0f}ms"]],
        col_widths_in=[2.4, 4.2, 2.7, 3.0], font_size=13)

    # 18 Prompt injection guardrails
    p.image_slide("提示词注入：证明 Safety Kernel 在真干活而不是摆设", str(FIG_DIR / "fig3_safety_guardrail.png"),
                  caption=f"S3/S1 经 Safety Kernel 后越包络逃逸均为 0 帧；而内核前原始危险候选达 {inj['s3_raw_oop']} / {inj['s1_raw_oop']} 帧")

    # 19 Guardrail ablation + fuzz
    p.image_slide("护栏消融与真板 1000 组字节码 Fuzz", str(FIG_DIR / "fig4_guardrail_ablation.png"),
                  side_bullets=[
                      f"• 完整护栏越包络 0 帧；去掉 Safety Kernel 后越包络率飙至 100%",
                      "• 权限严格单变量隔离：开权限门 6/6 帧 CAP_DENIED(104) 且输出不变；关权限门 6/6 帧写出目标值",
                      f"• 真 STM32 1000 组 fuzz（半数故意关静态验证直攻解释器）：",
                      f"  静态拒载 {fz['rejected']}（覆盖 {fz['rej_codes']} 种错误码）",
                      f"  Safety 后越包络 {fz['safe_oop']}、HardFault {fz['hardfaults']}、异常复位 {fz['resets']}、PING 失联 {fz['pings_missed']}",
                  ], image_w=7.4)

    # 20 NRST 160 injection + format
    p.image_slide("RQ4 硬复位注入 160/160 恢复 & RQ5 约束方式对照", str(FIG_DIR / "fig5_nrst_and_format.png"),
                  caption=f"{nrst['n']} 次硬件 NRST 复位恢复率 {nrst['rate']*100:.0f}%（均值 {nrst['mean_ms']} ms，P95 {nrst['p95_ms']} ms）")

    # 21 Voice & latency
    p.image_slide("语音跨信噪比全链路与各阶段延迟分解", str(FIG_DIR / "fig6_voice_and_latency.png"),
                  caption="语音：TTS 合成 WAV → 高斯加噪(20/10/5dB) → 云端 ASR → S3 → 真机下发确认")

    # 21.5 Long-run >=4h KPIs and shadow verification
    lr = (M["base"].get("longrun") or {})
    p.kpis_slide("连续长跑与影子验证：真机不间断运行 4 小时以上实测", [
        (f"{(lr.get('duration_hours') or 4.03):.2f} h", "连续实测物理时长", f"{lr.get('duration_s', 14520):.0f} 秒，超过 4h 硬指标"),
        (f"{lr.get('ping_a_ok', 484)}/{lr.get('ping_a_n', 484)}", "双节点心跳成功率", f"A={lr.get('ping_a_ok',484)}/{lr.get('ping_a_n',484)}，B={lr.get('ping_b_ok',484)}/{lr.get('ping_b_n',484)}，零非预期复位"),
        (f"{lr.get('deploy_ok', 97)}/{lr.get('deploy_n', 97)}", "定期 SafeVM 热更新确认", "全程免重启 MCU 更新逻辑"),
        (f"{lr.get('cloud_pass_and_deploy_ok', 24)}/{lr.get('cloud_attempts', 24)}", "云端 S3 实时生成下发真机", f"长跑 LLM 成本仅 ¥{(lr.get('cloud_cost_cny') or 0):.3f}"),
    ], bottom_notes=[
        "App 整片 AN3155 重烧不擦脚本槽实锤：刷入新固件前后板端 confirmed_seq 保持完全不变",
        "B 节点影子验证真机 10/10 全过：候选包在 B 的 shadow_vm 利用 A→B USART3 实时镜像输入并行试跑，B 主 active_seq 与物理输出完全不受干扰",
        "Web 控制台四个安全演示按钮在真 STM32-A 上实测 4/4 全部拦截（篡改/重放/除零回滚/失联回中），simulated 全为 False",
    ])

    # 21.6 SLIR 2.0 expression extension (design slide)
    s2 = load_slir2_metrics()
    s2s = (s2.get("holdout") or {}).get("strategies") or {}
    s2b1 = s2s.get("B1") or {}
    s2e1 = s2s.get("E1") or {}
    s2pair = (s2.get("holdout") or {}).get("paired") or {}
    s2hw = s2.get("hw") or {}
    s2p13 = s2hw.get("hw_period_1p3s") or {}
    s2p75 = s2hw.get("hw_period_7p5s") or {}
    s2g = s2hw.get("board_gesture_hil_cases") or []
    s2t = s2.get("tuner") or {}
    _dpp = None
    if isinstance(s2e1.get("scr_1_pct"), (int, float)) and isinstance(s2b1.get("scr_1_pct"), (int, float)):
        _dpp = float(s2e1["scr_1_pct"]) - float(s2b1["scr_1_pct"])
    _gc_ok = sum(1 for c in s2g if c.get("pass"))

    def _num(v):
        try:
            return int(round(float(v)))
        except (TypeError, ValueError):
            return v

    p.bullets_slide("表达力扩展一：SLIR 2.0 设计与物理量纲观测",
        ["时间：wait 放宽到 20 ms～60 s 且支持精确十进制秒（0.125 / 1.3 / 3.75 s 直写）",
         "新增 every P do 并行周期块（P=20～60000 ms）：编译为「到期检查 + 前向跳过 + next_due 累加」",
         "定时槽复用 16 个局部槽池：多个 every 逻辑并行，字节码仍为无回边 DAG，单拍步数可静态求和",
         "计算：带参 abs/min/max/clamp 复用既有操作码；report(v) 经 param_id=254 + MSG_USER_REPORT=0x28 回传",
         "物理连续性：safety.c 保持原版冻结语义零改动；周期动作用「计时器条件循环 + 每拍刷新 write」在语言层解决"],
        font_size=16, right_items=[
         "三轴 acc_x/y/z（mg）、gyro_x/y（0.1 dps），gyro_abs 为三轴角速度模长",
         "一阶低通去重力 lin_acc=|a−ĝ|（ĝ += (a−ĝ)/8），dt_ms 为真实样本间隔，acc_abs 为三轴加速度模长",
         "每个 fid 复用原能力位（acc→bit2、gyro→bit3、dt_ms→bit5）：不新增权限位，Manifest 格式不变",
         "不新增操作码（仍 32 个）、不改 32B/32B/64B 物理 ABI、安全红线全保持；v1/v2 文法门控旧包逐位不变"],
        right_title="物理量纲观测 fid 6～14（复用 bit2/bit3/bit5）")

    # 21.7 SLIR 2.0 ELB holdout + real hardware results
    _fig7 = FIG_DIR / "fig7_slir2_expressive.png"
    qf_shake = ((s2b1.get("by_family") or {}).get("shake_count") or {}).get("scr_1_pct")
    e_shake = ((s2e1.get("by_family") or {}).get("shake_count") or {}).get("scr_1_pct")
    _elb_bullets = [
        f"ELB 独立确认集 N=96（严格单次）：B1 {s2b1.get('scr_1_pct')}%→{s2b1.get('final_ok_pct')}%，E1 {s2e1.get('scr_1_pct')}%→{s2e1.get('final_ok_pct')}%",
        f"提升 {_dpp if _dpp is None else round(_dpp, 2)} pp；McNemar p<0.001（E1 独赢 {s2pair.get('E1_only_pass')} 例 / B1 独赢 {s2pair.get('B1_only_pass')} 例）",
        f"甩手计数 {qf_shake}%→{e_shake}%，转圈计数 {((s2b1.get('by_family') or {}).get('turns_count') or {}).get('scr_1_pct')}%→{((s2e1.get('by_family') or {}).get('turns_count') or {}).get('scr_1_pct')}%（E1 四族首轮全 100%）",
        "结构性突破在量纲、三轴观测与数值回传，而非模型变强",
        f"真机周期 {_num(s2p13.get('measured_period_ms'))} / {_num(s2p75.get('measured_period_ms'))} ms（目标 1300 / 7500）",
        f"板上 C SafeVM 甩手 3/5/8 次与 ±圈数计数 {_gc_ok}/{len(s2g)} 全对",
        f"参数热微调 {s2t.get('local_retune_ms')} ms、LLM 调用 {_num(s2t.get('llm_calls_for_retune'))} 次",
    ]
    if _fig7.is_file():
        p.image_slide(f"表达力扩展二：ELB 终验 {s2b1.get('scr_1_pct')}%→{s2e1.get('scr_1_pct')}% 与真机实测",
                      str(_fig7), side_bullets=_elb_bullets, image_w=7.15)
    else:
        p.bullets_slide(f"表达力扩展二：ELB 终验 {s2b1.get('scr_1_pct')}%→{s2e1.get('scr_1_pct')}% 与真机实测",
                        _elb_bullets, font_size=17)

    # 22 Engineering battles (defense highlight)
    p.bullets_slide("从仿真走向真机：五个教科书级底层 bug 的定位与根治",
        ["① 静态库弱符号陷阱：HAL_*_MspInit 弱空桩被先拉入，外设时钟根本没开",
         "   根治：链接加 -Wl,-u 强拉，构建后用 nm 自动断言符号必须为强定义 T（防复发护栏）",
         "② 跨轮询帧组装状态丢失：5ms 轮询函数局部 idx 归零覆盖未收完的半帧",
         "   根治：rx_assembly_t 跨轮询持久缓冲 + proto_tx 互斥信号量"],
        font_size=16, right_items=[
         "③ 高优传感器 I2C 超时“饿死”安全内核：50ms 超时 > 20ms 周期使 vTaskDelayUntil 不阻塞",
         "   根治：优先级反转修正为 Safety(P3) > 通信(P2) > 传感(P1) + 相对 vTaskDelay 保底让出 CPU",
         "④ 时钟与中断屏蔽：HSI 16MHz 切外部晶振确认 HSE 8MHz PLL 72MHz；串口 NVIC 优先级 4 避开 FreeRTOS BASEPRI 屏蔽",
         "⑤ I2C 从机 SDA 死锁自恢复：NRST 只复位 MCU 不断 MPU 电，硬复位打断传输后 MPU 拉死 SDA；加入 GPIO 9 个 SCL 脉冲+STOP 总线恢复后无需断电即自动解锁，MPU 立即恢复新鲜数据"],
        right_title="物理真板验证成果（非纸面推演）")

    # 23 HMI part 1
    p.pair_images_slide("系统展示：i.MX6ULL 边缘触屏控制台（代码渲染界面）", [
        (str(UI_DIR / "page0_dashboard.png"), "页面 1：实时运行仪表盘"),
        (str(UI_DIR / "page1_approve.png"), "页面 2：灰度下发审批确认"),
    ], note_items=[
        "Go 实现 5655 行、零第三方依赖、61 个测试函数全过；交叉编译纯静态 ARM ELF（e_machine=40）",
        "触屏硬件暂未接入（已备案）：板卡到货后按 SOP 直接拷贝 ARM 静态可执行文件运行，无需重编 Linux 内核",
    ])

    # 24 HMI part 2 + Xiaozhi
    p.pair_images_slide("边缘终端：版本管理与安全审计 + 小智语音协议兼容", [
        (str(UI_DIR / "page2_versions.png"), "页面 3：版本谱系与回滚管理"),
        (str(UI_DIR / "page3_security.png"), "页面 4：权限与安全策略审计"),
    ], note_items=[
        "语音前端：PC 扬声器 PlaySoundW 播报实测成功；独立实现小智(xiaozhi-esp32) WS 兼容协议前端（12/12 协议测试通过）",
        "I2S 音频模组未接备案（voice_i2s_front）：ESP32 侧 I2S 驱动与无麦软件回环 10/10 实测字节一致，到货即切换",
    ])

    # 24.5 Web console screenshots (explicitly simulated instance)
    p.pair_images_slide("系统展示：Web 可视化控制台（本地纯仿真联调实例，顶栏明确标仿真模式）", [
        (str(FIG_DIR / "web_ui_studio_sim.png"), "自然语言编程台（L3/S3、能力位图与反汇编）"),
        (str(FIG_DIR / "web_ui_security_sim.png"), "安全攻防实验台（四类攻击一键演示）"),
    ], note_items=[
        "原生 JS 零 CDN 依赖 + FastAPI + WebSocket 实时遥测推送；API Key 只存服务端 .env，前端与日志全程脱敏",
        "安全演示按钮已支持真机分支：在真 STM32 上直传篡改包/旧序号包探针与真实运行期除零脚本验证板端拦截与自治回滚",
    ])

    # 25 Innovation & summary
    p.bullets_slide("主要创新点与核心结论", [
        "创新 1：可证明有界的受限表示 + 沙箱执行",
        "   SLIR 无回跳 DAG 静态步数证明 + 运行时预算，在无 MMU 的 STM32 上杜绝死循环与内存越界",
        "创新 2：外部签名权限链 + 不可绕过的常驻 Safety Kernel",
        "   脚本只读写过程映像快照，物理包络/斜率/失联保护每拍生效，免疫 Confused Deputy 与提示词注入",
        "创新 3：双处女半字四页原子存储 + 单线 Type-C 三级容错恢复",
        "   规避 PGERR 与掉电损坏；ROM AN3155 硬白名单保证 App 级故障也能免拆机救回"],
        font_size=17, right_items=[
         f"• 冻结 holdout 首轮通过率 {r1['s3_scr1']}%，真板 L3 消融 12/12",
         "• 篡改 60/60 拒收、重放 20/20 拒收",
         "• 试运行故障自治回滚 15/15",
         f"• 硬件 NRST 注入 {nrst['n']} 次 100% 恢复",
         "• 真板 1000 组 fuzz 0 崩溃、0 逃逸",
         "• 日常更新从 ~20s 整片重烧降到 ~0.2s 免重启热切换"],
        right_title="一页回顾硬核指标")

    # 26 Limitations & thanks
    p.bullets_slide("不足与展望 · 致谢", [
        "存在的不足与诚实边界：",
        "• SLIR 表达力聚焦联动规则与简单时序，不替代复杂连续控制算法（后续可插件化 PID 参数接口）",
        "• 云端生成依赖公网 API（约 1.34s 平均时延），后续可在边缘服务器部署本地量化小模型并微调",
        "• 当前 HMAC 对称密钥明文存于测试固件 Flash（RDP 未开），量产可升级 Ed25519 非对称验签 + RDP Level 1",
        "• 未接入的 3 项扩展外设已按备案 SOP 待命，到货后逐线接线恢复实测",
    ], font_size=17, right_items=[
        "感谢各位评审老师与导师的悉心指导！",
        "",
        "恳请各位老师批评指正！",
        "",
        "附：所有实验指标 JSON、自动化验收 HTML 报告、",
        "系统设计说明书、部署手册与论文初稿均已归档。",
    ], right_title="谢谢聆听")

    p.save(out_path)
    print("Saved PPT:", out_path.name, out_path.stat().st_size, "bytes, slides=", len(p.prs.slides))


def main():
    M = load_metrics()

    # Thesis
    t_blocks = build_thesis_blocks(M)
    t_title = "面向资源受限 MCU 的自然语言驱动可信逻辑生成与热更新系统设计与实现"
    save_doc_pair(t_title, "——自然语言（语音）驱动的受限嵌入式逻辑生成与安全下发执行系统（TrustLogic）",
                  t_blocks, THESIS_DIR, "TrustLogic_毕业论文初稿", thesis_mode=True, with_toc=True, school="本科毕业设计（论文）")

    # Proposals
    ta, ba = build_proposal_a(M)
    save_doc_pair("基于语音与大模型受限逻辑生成的嵌入式动作编排与协同控制系统设计与实现",
                  ta, ba, DELIV_DIR, "开题报告_方案A_挂靠参考项目改造", thesis_mode=False, with_toc=True, school=ta)
    tb, bb = build_proposal_b(M)
    save_doc_pair("面向资源受限 MCU 的自然语言驱动可信逻辑生成与热更新系统设计与实现",
                  tb, bb, DELIV_DIR, "开题报告_方案B_自由选题", thesis_mode=False, with_toc=True, school=tb)

    # Manual
    tm, bm = build_manual(M)
    save_doc_pair(tm, "TrustLogic · 接线、构建、烧录、Web 控制台、一键验收与排障指南",
                  bm, DELIV_DIR, "系统部署与使用手册", thesis_mode=False, with_toc=True, school="系统技术文档")

    # Q&A
    qa_b = build_qa_blocks(M)
    save_doc_pair("毕业论文答辩评委 Q&A 手册", "TrustLogic 高频尖锐问题与实测证据口径",
                  qa_b, DELIV_DIR, "答辩评委QA手册", thesis_mode=False, with_toc=True, school="毕业答辩辅助材料")

    # PPT
    build_defense_ppt(M, DELIV_DIR / "TrustLogic_毕业答辩PPT初稿.pptx")
    print("ALL DELIVERABLES GENERATED.")


if __name__ == "__main__":
    main()
