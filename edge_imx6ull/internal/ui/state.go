package ui

import (
	"sync"
	"time"
)

// HistoryLen is the number of pitch/roll samples kept for the live chart
// (~12 s at the 10 Hz render/telemetry rate).
const HistoryLen = 120

// NodeInfo is one controller node's live view.
type NodeInfo struct {
	ID           int
	Label        string // "A" / "B"
	Online       bool
	ActiveSeq    uint64
	ConfirmedSeq uint64
	StateName    string
	FaultCnt     int
	RollbackCnt  int
}

// VersionInfo is the compact version row shown on the approval / rollback pages.
type VersionInfo struct {
	ID          int
	Seq         uint64
	Node        int
	Status      string // pending / active / confirmed / rejected / rolled_back
	Instruction string
	SummaryZH   string
	SizeBytes   int
	CapsRead    int
	CapsWrite   int
	PeriodMS    int
	CreatedAt   float64
	Level       string
}

// Sample is one ring-buffer point of the MPU6050 history.
type Sample struct {
	PitchCdeg int32
	RollCdeg  int32
}

// StateData is an immutable-by-convention view of the HMI model. Rendering and
// hit testing only ever read a StateData, which is why they never need a lock
// and can never observe a half-updated frame.
type StateData struct {
	// Connectivity.
	Connected   bool
	Offline     bool
	LastOKUnix  float64
	PendingOps  int
	ServerURL   string
	Mode        string // "simulated" | "hardware"
	ModeLabelZH string
	PingMS      int

	// Safety kernel heartbeat.
	SafetyOK      bool
	SafetyMsg     string
	SafetyRules   int
	SafetyRejects int

	// Nodes.
	NodeA NodeInfo
	NodeB NodeInfo

	// Live attitude (MPU6050, centi-degrees).
	MPUPitchCdeg int32
	MPURollCdeg  int32
	History      []Sample

	// Versions.
	PendingVersion *VersionInfo
	Versions       []VersionInfo

	// Messages.
	AlertMsg         string
	LastActionResult string
	ActionResultAt   time.Time

	// Security demo page.
	LastAttackKind    string
	LastAttackBlocked bool
	LastAttackMsg     string
	LastAttackAt      time.Time
	AttackRuns        int

	// Bookkeeping.
	StartedAt time.Time
	UpdatedAt time.Time
}

// AppState is the live, lock-guarded HMI model. The poller goroutine mutates it
// through Update; the render loop reads it through Snapshot. StateData is
// embedded, so all model fields are directly accessible on an *AppState.
type AppState struct {
	mu sync.RWMutex
	StateData
}

// NewAppState returns an empty state with sane defaults.
func NewAppState() *AppState {
	now := time.Now()
	return &AppState{StateData: StateData{
		Connected:   false,
		ServerURL:   "http://127.0.0.1:8000",
		Mode:        "simulated",
		ModeLabelZH: "未知",
		SafetyOK:    true,
		SafetyMsg:   "Safety Kernel 每拍运行中",
		NodeA:       NodeInfo{ID: 1, Label: "A", StateName: "UNKNOWN"},
		NodeB:       NodeInfo{ID: 2, Label: "B", StateName: "UNKNOWN"},
		History:     make([]Sample, 0, HistoryLen),
		Versions:    make([]VersionInfo, 0, 8),
		StartedAt:   now,
		UpdatedAt:   now,
	}}
}

// Snapshot returns a deep-enough copy for lock-free rendering. It copies only
// plain data (never the mutex), so it is safe and cheap.
func (s *AppState) Snapshot() StateData {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := s.StateData
	out.History = append([]Sample(nil), s.History...)
	out.Versions = append([]VersionInfo(nil), s.Versions...)
	if s.PendingVersion != nil {
		p := *s.PendingVersion
		out.PendingVersion = &p
	}
	return out
}

// Update mutates the state under the write lock.
func (s *AppState) Update(fn func(*AppState)) {
	s.mu.Lock()
	defer s.mu.Unlock()
	fn(s)
	s.UpdatedAt = time.Now()
}

// PushSample appends one attitude sample, keeping the ring buffer bounded.
func (s *AppState) PushSample(pitch, roll int32) {
	s.Update(func(st *AppState) {
		st.MPUPitchCdeg = pitch
		st.MPURollCdeg = roll
		st.History = append(st.History, Sample{PitchCdeg: pitch, RollCdeg: roll})
		if len(st.History) > HistoryLen {
			st.History = st.History[len(st.History)-HistoryLen:]
		}
	})
}

// SeedHistory initialises the ring buffer with n samples from fn (preview mode
// uses this to show a realistic waveform immediately).
func (s *AppState) SeedHistory(n int, fn func(i int) (int32, int32)) {
	s.Update(func(st *AppState) {
		st.History = st.History[:0]
		for i := 0; i < n; i++ {
			p, r := fn(i)
			st.History = append(st.History, Sample{PitchCdeg: p, RollCdeg: r})
		}
		if len(st.History) > 0 {
			last := st.History[len(st.History)-1]
			st.MPUPitchCdeg = last.PitchCdeg
			st.MPURollCdeg = last.RollCdeg
		}
	})
}

// SetConnected flips the connectivity banner (offline cache is implied).
func (s *AppState) SetConnected(connected bool) {
	s.Update(func(st *AppState) {
		st.Connected = connected
		st.Offline = !connected
		if connected {
			st.LastOKUnix = float64(time.Now().Unix())
		}
	})
}

// SetResult records the outcome of a button action for the status strip.
func (s *AppState) SetResult(msg string) {
	s.Update(func(st *AppState) {
		st.LastActionResult = msg
		st.ActionResultAt = time.Now()
	})
}

// SetAlert records a prominent alert line.
func (s *AppState) SetAlert(msg string) {
	s.Update(func(st *AppState) { st.AlertMsg = msg })
}

// FindVersion returns the version with the given id (or false).
func (s *AppState) FindVersion(id int) (VersionInfo, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	for _, v := range s.Versions {
		if v.ID == id {
			return v, true
		}
	}
	return VersionInfo{}, false
}

// The accessors below mirror the product contract's field names for the
// rendering snapshot, without duplicating state.

// NodeAOnline reports node A's heartbeat state.
func (s *StateData) NodeAOnline() bool { return s.NodeA.Online }

// NodeBOnline reports node B's heartbeat state.
func (s *StateData) NodeBOnline() bool { return s.NodeB.Online }

// ActiveSeqA is node A's active (running) version sequence.
func (s *StateData) ActiveSeqA() uint64 { return s.NodeA.ActiveSeq }

// ActiveSeqB is node B's active (running) version sequence.
func (s *StateData) ActiveSeqB() uint64 { return s.NodeB.ActiveSeq }

// StatusZH maps a registry status to a Chinese badge label and colour class.
func StatusZH(status string) (string, int) {
	switch status {
	case "pending":
		return "待审批", 0
	case "active":
		return "已下发", 1
	case "confirmed":
		return "已确认", 2
	case "rejected":
		return "已拒绝", 3
	case "rolled_back":
		return "已回滚", 4
	case "failed":
		return "失败", 5
	default:
		if status == "" {
			return "未知", 6
		}
		return status, 6
	}
}
