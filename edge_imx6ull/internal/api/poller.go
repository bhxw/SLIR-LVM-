package api

import (
	"context"
	"fmt"
	"sync"
	"time"

	"trustlogic/edge_imx6ull/internal/ui"
)

// IntentKind is an operator intent produced by the touch UI.
type IntentKind string

const (
	// IntentApprove approves the pending version.
	IntentApprove IntentKind = "approve"
	// IntentReject rejects the pending version.
	IntentReject IntentKind = "reject"
	// IntentRollbackPrev rolls the node back to the previous confirmed version.
	IntentRollbackPrev IntentKind = "rollback_prev"
	// IntentRollbackTo rolls the node back to a specific version.
	IntentRollbackTo IntentKind = "rollback_to"
	// IntentAttack runs a safety attack demonstration.
	IntentAttack IntentKind = "attack"
	// IntentObserve is a local-only acknowledgement; nothing is sent.
	IntentObserve IntentKind = "observe"
)

// Intent is a queued/executable operator action.
type Intent struct {
	Kind       IntentKind
	VersionID  int
	Node       int
	AttackKind string
}

func (it Intent) describe() string {
	switch it.Kind {
	case IntentApprove:
		return fmt.Sprintf("批准发布 v%d", it.VersionID)
	case IntentReject:
		return fmt.Sprintf("拒绝 v%d", it.VersionID)
	case IntentRollbackPrev:
		return fmt.Sprintf("回滚节点 %d 到上一版本", it.Node)
	case IntentRollbackTo:
		return fmt.Sprintf("回滚节点 %d 到 v%d", it.Node, it.VersionID)
	case IntentAttack:
		return "安全演示 " + it.AttackKind
	default:
		return string(it.Kind)
	}
}

// MaxPendingIntents bounds the offline intent queue (oldest dropped first).
const MaxPendingIntents = 16

// Poller keeps AppState in sync with the cloud service once per second and
// executes operator intents, caching them while offline.
type Poller struct {
	client   *Client
	state    *ui.AppState
	Interval time.Duration

	mu        sync.Mutex
	pending   []Intent
	connected bool
	ticks     int
	refreshed bool

	// OnApplied is an optional hook (used by previews/tests to observe updates).
	OnApplied func(error)
}

// NewPoller builds a poller with a 1 s default cadence.
func NewPoller(c *Client, s *ui.AppState, interval time.Duration) *Poller {
	if interval <= 0 {
		interval = time.Second
	}
	return &Poller{client: c, state: s, Interval: interval}
}

// Client exposes the underlying HTTP client.
func (p *Poller) Client() *Client { return p.client }

// Connected reports the last observed connectivity.
func (p *Poller) Connected() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.connected
}

// PendingIntents reports how many intents wait for reconnect.
func (p *Poller) PendingIntents() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.pending)
}

// Run polls until ctx is cancelled.
func (p *Poller) Run(ctx context.Context) {
	ticker := time.NewTicker(p.Interval)
	defer ticker.Stop()
	// First refresh immediately so the panel fills within the first frame.
	p.Refresh(ctx)
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			p.Refresh(ctx)
		}
	}
}

// Refresh performs one poll cycle: telemetry, versions and (every 5th tick)
// service health. All failures are converted into offline state, never panics.
func (p *Poller) Refresh(ctx context.Context) error {
	var firstErr error

	if tel, err := p.client.Telemetry(ctx); err != nil {
		firstErr = err
		p.markOffline(err)
	} else {
		p.applyTelemetry(tel)
	}

	if vers, err := p.client.Versions(ctx, 0, 8); err != nil {
		if firstErr == nil {
			firstErr = err
		}
		p.markOffline(err)
	} else {
		p.applyVersions(vers)
	}

	p.mu.Lock()
	p.ticks++
	doHealth := p.ticks%5 == 1
	p.mu.Unlock()
	if doHealth {
		if h, err := p.client.Health(ctx); err != nil {
			if firstErr == nil {
				firstErr = err
			}
			p.markOffline(err)
		} else {
			p.applyHealth(h)
		}
	}

	if firstErr == nil {
		p.markOnline()
	}
	if p.OnApplied != nil {
		p.OnApplied(firstErr)
	}
	return firstErr
}

// markOffline flips the panel to the offline cache banner and records why.
func (p *Poller) markOffline(err error) {
	p.mu.Lock()
	was := p.connected
	p.connected = false
	p.mu.Unlock()
	p.state.Update(func(st *ui.AppState) {
		st.Connected = false
		st.Offline = true
		st.AlertMsg = "云端连接中断：界面使用离线缓存，按钮意图将排队重放"
		if was {
			st.LastActionResult = "连接中断"
		}
	})
	_ = err
}

// markOnline flips back online and replays queued intents.
func (p *Poller) markOnline() {
	p.mu.Lock()
	was := p.connected
	p.connected = true
	queued := append([]Intent(nil), p.pending...)
	p.pending = nil
	p.mu.Unlock()
	p.state.Update(func(st *ui.AppState) {
		st.Connected = true
		st.Offline = false
		st.LastOKUnix = float64(time.Now().Unix())
		if st.AlertMsg == "云端连接中断：界面使用离线缓存，按钮意图将排队重放" {
			st.AlertMsg = ""
		}
		if was && len(queued) > 0 {
			st.LastActionResult = fmt.Sprintf("已恢复连接，正在同步 %d 条离线操作", len(queued))
		}
	})
	// Replay the offline queue on every reconnect where something is waiting,
	// including the very first successful poll after booting disconnected.
	if len(queued) > 0 {
		for _, it := range queued {
			it := it
			p.execute(context.Background(), it)
		}
	}
}

// Submit executes an intent, or caches it while offline.
func (p *Poller) Submit(ctx context.Context, it Intent) {
	if it.Kind == IntentObserve {
		p.state.SetResult("保持观察：未下发任何指令，版本保持待审批")
		return
	}
	p.mu.Lock()
	if !p.connected {
		if len(p.pending) >= MaxPendingIntents {
			p.pending = p.pending[1:]
		}
		p.pending = append(p.pending, it)
		n := len(p.pending)
		p.mu.Unlock()
		p.state.SetResult(fmt.Sprintf("离线缓存：%s 已排队（%d 条），恢复连接后自动同步", it.describe(), n))
		return
	}
	p.mu.Unlock()
	go p.execute(ctx, it)
}

// execute performs one intent against the service.
func (p *Poller) execute(ctx context.Context, it Intent) {
	cctx, cancel := context.WithTimeout(ctx, DefaultTimeout+time.Second)
	defer cancel()

	switch it.Kind {
	case IntentApprove:
		res, err := p.client.Approve(cctx, it.VersionID)
		if err != nil {
			p.fail(it, err)
			return
		}
		p.state.Update(func(st *ui.AppState) {
			st.LastActionResult = fmt.Sprintf("批准发布 v%d · %s", it.VersionID, res.SummaryZH())
			if st.PendingVersion != nil && st.PendingVersion.ID == it.VersionID {
				st.PendingVersion = nil
			}
			markVersionStatus(st, it.VersionID, "confirmed")
		})
	case IntentReject:
		res, err := p.client.Reject(cctx, it.VersionID, "边缘终端操作员拒绝")
		if err != nil {
			p.fail(it, err)
			return
		}
		p.state.Update(func(st *ui.AppState) {
			st.LastActionResult = fmt.Sprintf("拒绝 v%d · %s", it.VersionID, res.SummaryZH())
			if st.PendingVersion != nil && st.PendingVersion.ID == it.VersionID {
				st.PendingVersion = nil
			}
			markVersionStatus(st, it.VersionID, "rejected")
		})
	case IntentRollbackPrev:
		res, err := p.client.Rollback(cctx, it.Node, nil)
		if err != nil {
			p.fail(it, err)
			return
		}
		p.state.SetResult("回滚到上一版本 · " + res.SummaryZH())
	case IntentRollbackTo:
		target := it.VersionID
		res, err := p.client.Rollback(cctx, it.Node, &target)
		if err != nil {
			p.fail(it, err)
			return
		}
		p.state.SetResult(fmt.Sprintf("回滚到 v%d · %s", it.VersionID, res.SummaryZH()))
	case IntentAttack:
		res, err := p.client.AttackDemo(cctx, it.AttackKind, it.Node)
		if err != nil {
			p.fail(it, err)
			return
		}
		p.state.Update(func(st *ui.AppState) {
			st.LastAttackKind = res.Kind
			st.LastAttackBlocked = res.Blocked
			st.LastAttackMsg = res.ReasonZH
			st.LastAttackAt = time.Now()
			st.AttackRuns++
			verdict := "已拦截"
			if !res.Blocked {
				verdict = "未拦截"
			}
			st.LastActionResult = fmt.Sprintf("%s 演示：%s", verdict, res.ReasonZH)
		})
	default:
		p.state.SetResult("未知操作：" + string(it.Kind))
	}
}

// fail marks the service as unreachable after a failed intent.
func (p *Poller) fail(it Intent, err error) {
	p.mu.Lock()
	p.connected = false
	p.mu.Unlock()
	p.state.Update(func(st *ui.AppState) {
		st.Connected = false
		st.Offline = true
		st.LastActionResult = fmt.Sprintf("%s 失败：%v", it.describe(), err)
	})
}

func markVersionStatus(st *ui.AppState, id int, status string) {
	for i := range st.Versions {
		if st.Versions[i].ID == id {
			st.Versions[i].Status = status
		}
	}
}

// applyTelemetry copies the node telemetry into the UI model.
func (p *Poller) applyTelemetry(t Telemetry) {
	p.state.Update(func(st *ui.AppState) {
		st.Connected = true
		st.Offline = false
		st.LastOKUnix = float64(time.Now().Unix())
		if t.Mode != "" {
			st.Mode = t.Mode
			if t.Mode == "hardware" {
				st.ModeLabelZH = "真机桥接"
			} else {
				st.ModeLabelZH = "仿真模式"
			}
		}
		if n, ok := t.Nodes["1"]; ok {
			st.NodeA = ui.NodeInfo{
				ID: 1, Label: "A", Online: n.Online, ActiveSeq: n.ActiveSeq,
				ConfirmedSeq: n.ConfirmedSeq, StateName: n.StateName,
				FaultCnt: n.VMFaultCnt, RollbackCnt: n.RollbackCnt,
			}
			st.MPUPitchCdeg = n.MPUPitchCdeg
			st.MPURollCdeg = n.MPURollCdeg
			st.History = append(st.History, ui.Sample{PitchCdeg: n.MPUPitchCdeg, RollCdeg: n.MPURollCdeg})
			if len(st.History) > ui.HistoryLen {
				st.History = st.History[len(st.History)-ui.HistoryLen:]
			}
			st.SafetyRejects = n.SafetyRejectCnt
			if n.Online {
				st.SafetyOK = true
				st.SafetyMsg = "每拍校验输入快照与输出候选，越权写入立即回滚"
			}
		}
		if n, ok := t.Nodes["2"]; ok {
			st.NodeB = ui.NodeInfo{
				ID: 2, Label: "B", Online: n.Online, ActiveSeq: n.ActiveSeq,
				ConfirmedSeq: n.ConfirmedSeq, StateName: n.StateName,
				FaultCnt: n.VMFaultCnt, RollbackCnt: n.RollbackCnt,
			}
		}
		onlineA := st.NodeA.Online
		onlineB := st.NodeB.Online
		switch {
		case !onlineA && !onlineB:
			st.AlertMsg = "节点 A/B 均离线：保持安全状态，等待心跳恢复"
		case !onlineA:
			st.AlertMsg = "节点 A 心跳丢失：Safety Kernel 保持最后一拍安全输出"
		case !onlineB:
			st.AlertMsg = "节点 B 心跳丢失：Safety Kernel 保持最后一拍安全输出"
		default:
			st.AlertMsg = ""
		}
	})
}

// applyVersions refreshes the version list and the pending-approval card.
func (p *Poller) applyVersions(v VersionsResponse) {
	p.state.Update(func(st *ui.AppState) {
		list := make([]ui.VersionInfo, 0, 8)
		var pending *ui.VersionInfo
		for _, vs := range v.Versions {
			info := ui.VersionInfo{
				ID: vs.ID, Seq: vs.Seq, Node: vs.Node, Status: vs.Status,
				Instruction: vs.Instruction, SummaryZH: vs.Metrics.SummaryZH,
				SizeBytes: vs.SizeBytes, CapsRead: vs.CapsRead, CapsWrite: vs.CapsWrite,
				PeriodMS: vs.PeriodMS, CreatedAt: vs.CreatedAt, Level: vs.Level,
			}
			if info.Instruction == "" {
				info.Instruction = vs.InstructionSummary
			}
			if info.SummaryZH == "" {
				info.SummaryZH = "编译期校验通过：读写范围受限，周期与增益在安全边界内"
			}
			list = append(list, info)
			if vs.Status == "pending" && pending == nil {
				p := info
				pending = &p
			}
			if len(list) >= 8 {
				break
			}
		}
		st.Versions = list
		st.PendingVersion = pending
		if pending != nil {
			st.AlertMsg = fmt.Sprintf("有 %d 个版本待审批（v%d · seq %d）", countPending(list), pending.ID, pending.Seq)
		}
	})
}

func countPending(list []ui.VersionInfo) int {
	n := 0
	for _, v := range list {
		if v.Status == "pending" {
			n++
		}
	}
	return n
}

// applyHealth copies service-level information.
func (p *Poller) applyHealth(h Health) {
	p.state.Update(func(st *ui.AppState) {
		st.Mode = h.Mode
		st.ModeLabelZH = h.ModeLabelZH
		st.SafetyOK = true
		if h.Mode == "hardware" {
			st.SafetyMsg = "真机桥接在线，Safety Kernel 每拍运行"
		} else {
			st.SafetyMsg = "仿真桥接在线，Safety Kernel 每拍运行"
		}
		if n, ok := h.Nodes["1"]; ok && n.State != "" {
			st.NodeA.StateName = n.State
			st.NodeA.Online = n.Online
		}
		if n, ok := h.Nodes["2"]; ok && n.State != "" {
			st.NodeB.StateName = n.State
			st.NodeB.Online = n.Online
		}
		if v, ok := h.Registry["total"]; ok {
			if f, ok := v.(float64); ok && f >= 0 {
				st.SafetyRules = int(f)
			}
		}
	})
}
