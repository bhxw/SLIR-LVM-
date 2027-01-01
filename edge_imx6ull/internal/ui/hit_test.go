package ui

import (
	"testing"

	"trustlogic/edge_imx6ull/internal/fb"
)

func centerOf(r fb.Rect) (int, int) { return r.X + r.W/2, r.Y + r.H/2 }

// TestNavButtonsHitEveryPage is the core touch contract: the bottom bar must be
// reachable from every page, with every button at least 56 px high.
func TestNavButtonsHitEveryPage(t *testing.T) {
	state := DemoState()
	for page := 0; page < int(PageCount); page++ {
		for i := 0; i < int(PageCount); i++ {
			x, y := centerOf(NavRect(i))
			act := HitTest(page, x, y, state)
			if act.Kind != ActNav || int(act.Page) != i {
				t.Fatalf("page %d nav %d: got %v/%v", page, i, act.Kind, act.Page)
			}
		}
	}
	for i := 0; i < int(PageCount); i++ {
		rc := NavRect(i)
		if rc.H < 56 {
			t.Fatalf("nav button %d height %d < 56 px", i, rc.H)
		}
		if rc.W < 200 {
			t.Fatalf("nav button %d width %d < 200 px", i, rc.W)
		}
	}
}

// TestApprovePageButtons covers approve / reject / observe regions.
func TestApprovePageButtons(t *testing.T) {
	state := DemoState()
	_, _, approve, reject, observe := ApproveRects()
	cases := []struct {
		rect fb.Rect
		want ActionKind
	}{
		{approve, ActApprove},
		{reject, ActReject},
		{observe, ActObserve},
	}
	for _, c := range cases {
		x, y := centerOf(c.rect)
		act := HitTest(int(PageApprove), x, y, state)
		if act.Kind != c.want {
			t.Fatalf("approve page %v: got %v", c.want, act.Kind)
		}
	}
	if approve.H < 56 || reject.H < 56 || observe.H < 56 {
		t.Fatalf("decision buttons must be >= 56 px tall")
	}
}

// TestApproveButtonsDisabledWithoutPendingVersion keeps hit-regions in sync with
// the painted (disabled) state.
func TestApproveButtonsDisabledWithoutPendingVersion(t *testing.T) {
	state := NewAppState()
	_, _, approve, reject, observe := ApproveRects()
	x, y := centerOf(approve)
	if act := HitTest(int(PageApprove), x, y, state); act.Kind != ActNone {
		t.Fatalf("approve without pending version should be inert, got %v", act.Kind)
	}
	x, y = centerOf(reject)
	if act := HitTest(int(PageApprove), x, y, state); act.Kind != ActNone {
		t.Fatalf("reject without pending version should be inert, got %v", act.Kind)
	}
	x, y = centerOf(observe)
	if act := HitTest(int(PageApprove), x, y, state); act.Kind != ActObserve {
		t.Fatalf("observe must stay active, got %v", act.Kind)
	}
}

// TestVersionRowsHit resolves per-row rollback buttons and skips the active row.
func TestVersionRowsHit(t *testing.T) {
	state := DemoState() // node A active seq 42, node B active seq 41
	rows := []struct {
		index     int
		wantNone  bool
		wantVerID int
	}{
		{0, false, 12}, // pending seq 43
		{1, true, 0},   // seq 42 == node A active -> disabled
		{2, true, 0},   // seq 41 == node B active -> disabled
		{3, false, 9},  // rejected seq 40
		{4, false, 8},  // rolled back seq 39
		{5, false, 7},  // confirmed seq 38
	}
	for _, r := range rows {
		x, y := centerOf(VersionRowButtonRect(r.index))
		act := HitTest(int(PageVersions), x, y, state)
		if r.wantNone {
			if act.Kind != ActNone {
				t.Fatalf("row %d should be inert, got %v v%d", r.index, act.Kind, act.VersionID)
			}
			continue
		}
		if act.Kind != ActRollbackTo || act.VersionID != r.wantVerID {
			t.Fatalf("row %d: got %v v%d want rollback_to v%d", r.index, act.Kind, act.VersionID, r.wantVerID)
		}
	}
}

// TestRollbackPrevButton covers the big red bottom button.
func TestRollbackPrevButton(t *testing.T) {
	state := DemoState()
	x, y := centerOf(RollbackPrevRect())
	act := HitTest(int(PageVersions), x, y, state)
	if act.Kind != ActRollbackPrev {
		t.Fatalf("got %v, want rollback_prev", act.Kind)
	}
	if RollbackPrevRect().H < 56 {
		t.Fatalf("rollback button too small")
	}
}

// TestSecurityButtonsHit maps the four demo cards to their attack kinds.
func TestSecurityButtonsHit(t *testing.T) {
	state := DemoState()
	want := []ActionKind{ActAttackTamper, ActAttackReplay, ActAttackLoop, ActSensorLost}
	wantKinds := []string{"tamper", "replay", "malicious_loop", "stale_sensor"}
	for i, w := range want {
		x, y := centerOf(SecurityButtonRect(i))
		act := HitTest(int(PageSecurity), x, y, state)
		if act.Kind != w {
			t.Fatalf("security card %d: got %v want %v", i, act.Kind, w)
		}
		if act.AttackKind() != wantKinds[i] {
			t.Fatalf("security card %d: attack kind %q want %q", i, act.AttackKind(), wantKinds[i])
		}
		if SecurityButtonRect(i).H < 44 {
			t.Fatalf("security button %d too small", i)
		}
	}
}

// TestHitTestMissAndEdges verifies boundaries and empty areas.
func TestHitTestMissAndEdges(t *testing.T) {
	state := DemoState()
	// Empty header area.
	if act := HitTest(int(PageDashboard), 500, 30, state); act.Kind != ActNone {
		t.Fatalf("header area should be inert, got %v", act.Kind)
	}
	// Just below the screen.
	if act := HitTest(int(PageDashboard), 500, ScreenH+10, state); act.Kind != ActNone {
		t.Fatalf("off-screen should be inert, got %v", act.Kind)
	}
	// Top-left corner of a button is inside (half-open rect).
	rc := NavRect(0)
	if act := HitTest(int(PageDashboard), rc.X, rc.Y, state); act.Kind != ActNav {
		t.Fatalf("button top-left corner must hit, got %v", act.Kind)
	}
	// One pixel past the right edge is outside.
	if act := HitTest(int(PageDashboard), rc.Right(), rc.Y+1, state); act.Kind == ActNav && act.Page == 0 {
		t.Fatalf("point past right edge must not hit nav 0")
	}
}

// TestButtonsNeverOverlap guards against copy/paste layout mistakes.
func TestButtonsNeverOverlap(t *testing.T) {
	state := DemoState()
	for page := 0; page < int(PageCount); page++ {
		snap := state.Snapshot()
		btns := Buttons(page, &snap)
		for i := 0; i < len(btns); i++ {
			for j := i + 1; j < len(btns); j++ {
				if rectsOverlap(btns[i].Rect, btns[j].Rect) {
					t.Fatalf("page %d buttons %q and %q overlap", page, btns[i].Label, btns[j].Label)
				}
			}
		}
	}
}

func rectsOverlap(a, b fb.Rect) bool {
	return a.X < b.X+b.W && b.X < a.X+a.W && a.Y < b.Y+b.H && b.Y < a.Y+a.H
}

// TestButtonRegionConsistencyDoubleChecks that a hit action can be reproduced
// from its own rectangle centre for every page/state combination.
func TestButtonRegionConsistency(t *testing.T) {
	state := DemoState()
	for page := 0; page < int(PageCount); page++ {
		snap := state.Snapshot()
		for _, b := range Buttons(page, &snap) {
			x, y := centerOf(b.Rect)
			got := HitTest(page, x, y, state)
			if got.Kind != b.Action.Kind || got.VersionID != b.Action.VersionID {
				t.Fatalf("page %d button %q at %v: hit %v want %v",
					page, b.Label, b.Rect, got.Kind, b.Action.Kind)
			}
		}
	}
}
