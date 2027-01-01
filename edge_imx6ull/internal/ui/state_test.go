package ui

import (
	"testing"
	"time"
)

func TestSnapshotIsIsolated(t *testing.T) {
	s := DemoState()
	snap := s.Snapshot()
	if snap.PendingVersion == nil || snap.PendingVersion.ID != 12 {
		t.Fatalf("snapshot lost pending version: %+v", snap.PendingVersion)
	}
	snap.PendingVersion.ID = 999
	snap.Versions[0].Instruction = "mutated"
	snap.History[0].PitchCdeg = 123456
	snap.NodeA.Online = false
	again := s.Snapshot()
	if again.PendingVersion.ID != 12 || again.Versions[0].Instruction == "mutated" ||
		again.History[0].PitchCdeg == 123456 || !again.NodeA.Online {
		t.Fatalf("snapshot mutation leaked into state")
	}
}

func TestHistoryRingBufferIsBounded(t *testing.T) {
	s := NewAppState()
	for i := 0; i < HistoryLen*2; i++ {
		s.PushSample(int32(i), int32(-i))
	}
	snap := s.Snapshot()
	if len(snap.History) != HistoryLen {
		t.Fatalf("history len=%d, want %d", len(snap.History), HistoryLen)
	}
	last := snap.History[len(snap.History)-1]
	if last.PitchCdeg != int32(HistoryLen*2-1) {
		t.Fatalf("newest sample wrong: %+v", last)
	}
	if snap.MPUPitchCdeg != last.PitchCdeg || snap.MPURollCdeg != last.RollCdeg {
		t.Fatalf("latest pitch/roll not mirrored")
	}
}

func TestSeedHistory(t *testing.T) {
	s := NewAppState()
	s.SeedHistory(HistoryLen, func(i int) (int32, int32) { return int32(i * 10), int32(i) })
	snap := s.Snapshot()
	if len(snap.History) != HistoryLen {
		t.Fatalf("seeded %d samples", len(snap.History))
	}
	if snap.MPUPitchCdeg != int32((HistoryLen-1)*10) {
		t.Fatalf("seed did not set live pitch: %d", snap.MPUPitchCdeg)
	}
}

func TestSetConnectedAndResult(t *testing.T) {
	s := NewAppState()
	s.SetConnected(false)
	if snap := s.Snapshot(); snap.Connected || !snap.Offline {
		t.Fatalf("offline flags wrong: %+v", snap)
	}
	s.SetConnected(true)
	if snap := s.Snapshot(); !snap.Connected || snap.Offline {
		t.Fatalf("online flags wrong")
	}
	s.SetResult("批准发布 v12")
	if snap := s.Snapshot(); snap.LastActionResult != "批准发布 v12" || snap.ActionResultAt.IsZero() {
		t.Fatalf("result not recorded")
	}
	s.SetAlert("节点 A 心跳丢失")
	if snap := s.Snapshot(); snap.AlertMsg != "节点 A 心跳丢失" {
		t.Fatalf("alert not recorded")
	}
}

func TestStatusZH(t *testing.T) {
	cases := map[string]string{
		"pending": "待审批", "active": "已下发", "confirmed": "已确认",
		"rejected": "已拒绝", "rolled_back": "已回滚", "failed": "失败",
	}
	for in, want := range cases {
		if got, _ := StatusZH(in); got != want {
			t.Fatalf("StatusZH(%q)=%q want %q", in, got, want)
		}
	}
}

func TestFindVersion(t *testing.T) {
	s := DemoState()
	if v, ok := s.FindVersion(11); !ok || v.Seq != 42 {
		t.Fatalf("FindVersion(11) = %+v, %v", v, ok)
	}
	if _, ok := s.FindVersion(12345); ok {
		t.Fatalf("FindVersion should miss unknown id")
	}
}

// TestContractAccessors pins the product-contract names used by the review
// checklist (NodeAOnline / ActiveSeqA / MPU pitch & roll in centi-degrees).
func TestContractAccessors(t *testing.T) {
	snap := DemoState().Snapshot()
	if !snap.NodeAOnline() || !snap.NodeBOnline() {
		t.Fatalf("both demo nodes should be online")
	}
	if snap.ActiveSeqA() != 42 || snap.ActiveSeqB() != 41 {
		t.Fatalf("active seq accessors: A=%d B=%d", snap.ActiveSeqA(), snap.ActiveSeqB())
	}
	if snap.MPUPitchCdeg == 0 && snap.MPURollCdeg == 0 {
		t.Fatalf("demo pitch/roll must be non-zero")
	}
	if snap.PendingVersion == nil || snap.PendingVersion.Seq != 43 {
		t.Fatalf("pending version contract: %+v", snap.PendingVersion)
	}
	if len(snap.History) != HistoryLen {
		t.Fatalf("ring buffer must hold %d points, got %d", HistoryLen, len(snap.History))
	}
}

func TestDemoStateIsRenderable(t *testing.T) {
	s := DemoState()
	snap := s.Snapshot()
	if !snap.Connected || snap.PendingVersion == nil || len(snap.Versions) < 5 {
		t.Fatalf("demo state is not realistic: %+v", snap)
	}
	if len(snap.History) != HistoryLen {
		t.Fatalf("demo history len=%d", len(snap.History))
	}
	// Every page must accept a tap somewhere without panicking.
	for p := 0; p < int(PageCount); p++ {
		HitTest(p, 10, 10, s)
	}
}

func TestActionString(t *testing.T) {
	if ActApprove.String() != "approve" || ActRollbackPrev.String() != "rollback_prev" {
		t.Fatalf("action names wrong")
	}
	if !(Action{Kind: ActNone}).IsNone() {
		t.Fatalf("ActNone should be none")
	}
	if (Action{Kind: ActAttackLoop}).AttackKind() != "malicious_loop" {
		t.Fatalf("attack mapping wrong")
	}
}

func TestRenderPreviewFiles(t *testing.T) {
	dir := t.TempDir()
	snap := DemoState().Snapshot()
	files, err := RenderPreview(dir, &snap)
	if err != nil {
		t.Fatalf("RenderPreview: %v", err)
	}
	if len(files) != int(PageCount) {
		t.Fatalf("rendered %d files, want %d", len(files), PageCount)
	}
	for _, f := range files {
		if f.Bytes < 15*1024 {
			t.Fatalf("%s is only %d bytes (acceptance threshold 15 KiB)", f.Name, f.Bytes)
		}
		if f.W != ScreenW || f.H != ScreenH {
			t.Fatalf("%s has wrong size %dx%d", f.Name, f.W, f.H)
		}
	}
	_ = time.Now()
}
