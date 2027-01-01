package ui

import "trustlogic/edge_imx6ull/internal/fb"

// ActionKind enumerates every user intent the HMI can produce. Hit testing is
// pure geometry + state, so it is unit-testable on the PC without a touch panel.
type ActionKind int

const (
	// ActNone means nothing was hit.
	ActNone ActionKind = iota
	// ActNav switches to a page; Action.Page carries the target.
	ActNav
	// ActApprove approves the pending version.
	ActApprove
	// ActReject rejects the pending version.
	ActReject
	// ActObserve leaves the pending version untouched (local state only).
	ActObserve
	// ActRollbackPrev rolls node 1 back to its previous confirmed version.
	ActRollbackPrev
	// ActRollbackTo rolls node 1 back to Action.VersionID.
	ActRollbackTo
	// ActAttackTamper runs the tampered-package demo.
	ActAttackTamper
	// ActAttackReplay runs the replayed-old-package demo.
	ActAttackReplay
	// ActAttackLoop runs the malicious-loop auto-rollback demo.
	ActAttackLoop
	// ActSensorLost runs the stale-sensor protection demo.
	ActSensorLost
)

// String names the action for logs and test failures.
func (k ActionKind) String() string {
	switch k {
	case ActNone:
		return "none"
	case ActNav:
		return "nav"
	case ActApprove:
		return "approve"
	case ActReject:
		return "reject"
	case ActObserve:
		return "observe"
	case ActRollbackPrev:
		return "rollback_prev"
	case ActRollbackTo:
		return "rollback_to"
	case ActAttackTamper:
		return "attack_tamper"
	case ActAttackReplay:
		return "attack_replay"
	case ActAttackLoop:
		return "attack_loop"
	case ActSensorLost:
		return "sensor_lost"
	}
	return "unknown"
}

// Action is a resolved user intent.
type Action struct {
	Kind      ActionKind
	Page      Page
	VersionID int
	Seq       uint64
}

// IsNone reports whether no intent was produced.
func (a Action) IsNone() bool { return a.Kind == ActNone }

// AttackKind maps the security actions to the backend's attack_demo payload.
func (a Action) AttackKind() string {
	switch a.Kind {
	case ActAttackTamper:
		return "tamper"
	case ActAttackReplay:
		return "replay"
	case ActAttackLoop:
		return "malicious_loop"
	case ActSensorLost:
		return "stale_sensor"
	}
	return ""
}

// HitButton is one testable button region.
type HitButton struct {
	Rect   fb.Rect
	Action Action
	Label  string
}

// Buttons returns every button on the given page (content buttons plus the
// always-active bottom navigation bar), in paint order. It reads only the
// immutable snapshot, so the hit geometry is exactly what the painter used.
func Buttons(page int, state *StateData) []HitButton {
	var out []HitButton
	for i := 0; i < int(PageCount); i++ {
		out = append(out, HitButton{
			Rect:   NavRect(i),
			Action: Action{Kind: ActNav, Page: Page(i)},
			Label:  ShortTitles[i],
		})
	}
	if state == nil {
		return out
	}
	switch Page(page) {
	case PageApprove:
		pending, _, approve, reject, observe := ApproveRects()
		_ = pending
		if state.PendingVersion != nil {
			out = append(out,
				HitButton{Rect: approve, Action: Action{Kind: ActApprove}, Label: "批准发布"},
				HitButton{Rect: reject, Action: Action{Kind: ActReject}, Label: "拒绝"},
			)
		}
		out = append(out, HitButton{Rect: observe, Action: Action{Kind: ActObserve}, Label: "保持观察"})
	case PageVersions:
		n := len(state.Versions)
		if n > VersionRows {
			n = VersionRows
		}
		for i := 0; i < n; i++ {
			v := state.Versions[i]
			if !versionRollbackEnabled(v, state) {
				continue
			}
			out = append(out, HitButton{
				Rect:   VersionRowButtonRect(i),
				Action: Action{Kind: ActRollbackTo, VersionID: v.ID, Seq: v.Seq},
				Label:  "回滚到此",
			})
		}
		out = append(out, HitButton{Rect: RollbackPrevRect(),
			Action: Action{Kind: ActRollbackPrev}, Label: "回滚上一版本"})
	case PageSecurity:
		kinds := [4]ActionKind{ActAttackTamper, ActAttackReplay, ActAttackLoop, ActSensorLost}
		labels := [4]string{"篡改包测试", "重放旧包测试", "死循环回滚测试", "传感器失联保护"}
		for i, k := range kinds {
			out = append(out, HitButton{Rect: SecurityButtonRect(i), Action: Action{Kind: k}, Label: labels[i]})
		}
	}
	return out
}

// HitTest resolves a screen tap into an Action. It is deliberately pure
// (geometry + a state snapshot) so touch mapping and button regions can be
// unit-tested without hardware.
func HitTest(page int, x, y int, state *AppState) Action {
	if state == nil {
		return Action{Kind: ActNone}
	}
	snap := state.Snapshot()
	for _, b := range Buttons(page, &snap) {
		if b.Rect.Contains(x, y) {
			return b.Action
		}
	}
	return Action{Kind: ActNone}
}

// NavHit returns the navigation action under (x, y), if any.
func NavHit(x, y int) Action {
	for i := 0; i < int(PageCount); i++ {
		if NavRect(i).Contains(x, y) {
			return Action{Kind: ActNav, Page: Page(i)}
		}
	}
	return Action{Kind: ActNone}
}
