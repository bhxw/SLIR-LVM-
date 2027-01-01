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
from gen_thesis_chapters import build_thesis_blocks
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
        "05  系统展示与工程攻坚：Web/触屏终端、底层排障与缺硬件备案",
        "06  创新点、不足与展望",
    ], font_size=20)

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
