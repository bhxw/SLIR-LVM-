package ui

import (
	"fmt"
	"math"
	"os"
	"path/filepath"
	"time"

	"trustlogic/edge_imx6ull/internal/fb"
)

// PreviewPage names one rendered acceptance PNG.
type PreviewPage struct {
	Name  string
	Path  string
	W, H  int
	Bytes int64
}

// RenderPreview renders all four pages to PNG files in dir using the real
// renderer and an RGB565 canvas (the exact panel pixel format). It returns the
// written files; the caller prints them for the acceptance record.
func RenderPreview(dir string, snap *StateData) ([]PreviewPage, error) {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	files := [PageCount]string{
		"page0_dashboard.png",
		"page1_approve.png",
		"page2_versions.png",
		"page3_security.png",
	}
	var out []PreviewPage
	for p := Page(0); p < PageCount; p++ {
		c := fb.NewCanvas(ScreenW, ScreenH, fb.RGB565)
		DrawFrame(c, p, snap)
		path := filepath.Join(dir, files[p])
		if err := fb.RenderPNG(c, path); err != nil {
			return out, err
		}
		st, err := os.Stat(path)
		if err != nil {
			return out, err
		}
		out = append(out, PreviewPage{
			Name: files[p], Path: path, W: ScreenW, H: ScreenH, Bytes: st.Size(),
		})
	}
	return out, nil
}

// DemoState builds the rich, realistic state used for PC acceptance previews:
// waving pitch/roll history, a pending natural-language version, six version
// rows and a blocked tamper demo.
func DemoState() *AppState {
	s := NewAppState()
	now := time.Now()
	s.Update(func(st *AppState) {
		st.Connected = true
		st.Offline = false
		st.ServerURL = "http://192.168.1.23:8000"
		st.Mode = "simulated"
		st.ModeLabelZH = "仿真模式"
		st.PingMS = 12
		st.LastOKUnix = float64(now.Unix())

		st.NodeA = NodeInfo{ID: 1, Label: "A", Online: true, ActiveSeq: 42, ConfirmedSeq: 42,
			StateName: "RUN", FaultCnt: 1, RollbackCnt: 1}
		st.NodeB = NodeInfo{ID: 2, Label: "B", Online: true, ActiveSeq: 41, ConfirmedSeq: 41,
			StateName: "RUN", FaultCnt: 0, RollbackCnt: 0}

		st.SafetyOK = true
		st.SafetyMsg = "每拍校验输入快照与输出候选，越权写入立即回滚"
		st.SafetyRules = 12
		st.SafetyRejects = 3

		st.AlertMsg = "节点 A 触发越权写入拦截，已自动回滚并保持安全状态"
		st.LastActionResult = "批准发布 v11 · 已下发并确认（1.2 s）"
		st.ActionResultAt = now.Add(-42 * time.Second)

		st.PendingVersion = &VersionInfo{
			ID: 12, Seq: 43, Node: 1, Status: "pending", Level: "L3",
			Instruction: "当 MPU6050 倾角超过 15.0 度并持续 500 ms 时，将舵机回中并点亮红灯，同时上报 fault_event",
			SummaryZH:   "倾角 > 15.0° 持续 0.5 s → 舵机回中 + 红灯告警 + 上报故障",
			SizeBytes:   1843, CapsRead: 2, CapsWrite: 1, PeriodMS: 50,
			CreatedAt: float64(now.Add(-30 * time.Second).Unix()),
		}
		st.Versions = []VersionInfo{
			{ID: 12, Seq: 43, Node: 1, Status: "pending", Level: "L3",
				Instruction: "当倾角超过 15.0 度持续 500 ms，舵机回中并红灯报警", SizeBytes: 1843, PeriodMS: 50},
			{ID: 11, Seq: 42, Node: 1, Status: "confirmed", Level: "L3",
				Instruction: "温度超过 45 度时启动风扇并上报告警", SizeBytes: 1712, PeriodMS: 50},
			{ID: 10, Seq: 41, Node: 2, Status: "active", Level: "L2",
				Instruction: "每 100 ms 采样一次电压，低于 3.3 V 时切备用通道", SizeBytes: 1520, PeriodMS: 100},
			{ID: 9, Seq: 40, Node: 1, Status: "rejected", Level: "L3",
				Instruction: "读取 ADC 通道 2 并写舵机 PWM 占空比", SizeBytes: 968, PeriodMS: 20},
			{ID: 8, Seq: 39, Node: 1, Status: "rolled_back", Level: "L3",
				Instruction: "按比例控制电机转速（越权写入被 Safety Kernel 拦截）", SizeBytes: 2048, PeriodMS: 20},
			{ID: 7, Seq: 38, Node: 2, Status: "confirmed", Level: "L1",
				Instruction: "周期上报心跳与状态机名称", SizeBytes: 512, PeriodMS: 500},
		}

		st.LastAttackKind = "tamper"
		st.LastAttackBlocked = true
		st.LastAttackMsg = "HMAC-SHA256 校验失败：包体与签名不匹配，已在下载阶段拦截，未写入 Flash"
		st.LastAttackAt = now.Add(-75 * time.Second)
		st.AttackRuns = 3
	})
	// A realistic ±8° pitch wave with a small roll component.
	s.SeedHistory(HistoryLen, func(i int) (int32, int32) {
		t := float64(i) / float64(HistoryLen)
		pitch := 620*math.Sin(2*math.Pi*1.7*t) + 260*math.Sin(2*math.Pi*0.45*t+1.1) + 60*math.Sin(2*math.Pi*6*t)
		roll := 210*math.Sin(2*math.Pi*0.8*t+2.0) + 40*math.Sin(2*math.Pi*5*t)
		return int32(pitch), int32(roll)
	})
	return s
}

// PreviewSummary is a one-line description printed by the preview command.
func PreviewSummary(files []PreviewPage) string {
	out := ""
	for _, f := range files {
		if out != "" {
			out += ", "
		}
		out += fmt.Sprintf("%s(%d B)", f.Name, f.Bytes)
	}
	return out
}
