#!/usr/bin/env python3
"""Record before/after I2C SDA deadlock recovery evidence and verify fresh live MPU samples now."""
import json
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.esp_bridge import BridgeClient
from compiler import constants as C

bc = BridgeClient(port="COM7")
bc.connect()
bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)

samples = []
for _ in range(12):
    t = bc.query_telemetry(1, timeout_s=1.5)
    if t:
        samples.append({k: t[k] for k in ("uptime_ms", "mpu_pitch_cdeg", "mpu_roll_cdeg", "mpu_acc_mg", "flags", "out_alarm", "active_seq")})
    time.sleep(0.18)
bc.close()

fresh = [s for s in samples if (s["flags"] & 0x20) and 400 <= s["mpu_acc_mg"] <= 1600 and abs(s["mpu_pitch_cdeg"]) < 9000]
out = {
    "date": time.strftime("%Y-%m-%d %H:%M:%S"),
    "simulated_hardware": False,
    "incident_summary_zh": "在多次硬件 NRST 硬复位测试后，MPU6050（3.3V 常供电，不受 MCU NRST 复位）出现典型 I2C SDA 死锁：A 板重启/硬复位/重新烧录 App 固件后，MPU 输出 pitch=0/roll=0/acc_mg=0 且 Safety Kernel 持续触发失联保护（out_alarm=2、强制舵机回 90° 中位），而主控通信、脚本引擎与 4h 长跑心跳全程保持正常。",
    "root_cause_zh": "硬复位恰发生在 I2C 字节传输中途时，从机 MPU6050 停留在等待主机后续时钟位的状态并把 SDA 拉低；单纯复位 MCU 无法重置不断电从机的 I2C 状态机。",
    "fix_implemented_zh": "在 stm32/app/tasks_sensor.c 中加入标准 I2C Bus Recovery：将 PB6/PB7 切为开漏输出，手动打最多 9 个 SCL 时钟脉冲直至 SDA 释放，再产生标准 STOP 条件，随后重新执行 HAL_I2C_Init 恢复外设；在 mpu_init 重试前自动执行。",
    "before_fix_after_plain_nrst": {
        "note_zh": "实测记录：硬复位前后连续 14 帧遥测 pitch=0, roll=0, acc_mg=0, out_alarm=2（文件 hw_smoke_latest.json 亦有记录）",
        "acc_mg": 0, "pitch_cdeg": 0, "safety_protection_triggered_out_alarm": 2,
    },
    "after_fix_live_samples": samples,
    "fresh_valid_mpu_samples": len(fresh),
    "pass": len(fresh) >= 3,
}
(ROOT / "artifacts" / "metrics" / "i2c_bus_recovery_evidence.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
print("I2C bus recovery evidence pass=", out["pass"], "valid samples=", len(fresh), "sample0=", samples[0] if samples else None)
sys.exit(0 if out["pass"] else 1)
