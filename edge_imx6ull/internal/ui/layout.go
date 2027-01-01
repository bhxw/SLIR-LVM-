package ui

import "trustlogic/edge_imx6ull/internal/fb"

// This file is the single source of truth for page geometry: both the drawing
// code and HitTest() use these functions, so a button can never be painted in
// one place and react somewhere else.

// ---- Page 0: dashboard ---------------------------------------------------

// DashboardRects returns the node A/B cards, the chart card, the safety card and
// the alert strip.
func DashboardRects() (nodeA, nodeB, chart, safety, alert fb.Rect) {
	nodeA = fb.Rect{X: Margin, Y: ContentTop, W: 484, H: 118}
	nodeB = fb.Rect{X: ScreenW - Margin - 484, Y: ContentTop, W: 484, H: 118}
	chart = fb.Rect{X: Margin, Y: ContentTop + 130, W: 676, H: 186}
	safety = fb.Rect{X: ScreenW - Margin - 288, Y: ContentTop + 130, W: 288, H: 186}
	alert = fb.Rect{X: Margin, Y: ContentTop + 328, W: ScreenW - 2*Margin, H: 96}
	return
}

// ---- Page 1: approval centre --------------------------------------------

// ApproveRects returns the pending-version card, rules card and the three
// oversized decision buttons.
func ApproveRects() (pending, rules, approve, reject, observe fb.Rect) {
	pending = fb.Rect{X: Margin, Y: ContentTop, W: ScreenW - 2*Margin, H: 200}
	rules = fb.Rect{X: Margin, Y: ContentTop + 212, W: ScreenW - 2*Margin, H: 112}
	const bw, gap = 304, 20
	total := 3*bw + 2*gap
	x0 := Margin + (ScreenW-2*Margin-total)/2
	y := ContentTop + 340
	approve = fb.Rect{X: x0, Y: y, W: bw, H: 72}
	reject = fb.Rect{X: x0 + bw + gap, Y: y, W: bw, H: 72}
	observe = fb.Rect{X: x0 + 2*(bw+gap), Y: y, W: bw, H: 72}
	return
}

// ---- Page 2: versions & rollback ----------------------------------------

// VersionRows is how many version rows fit on the rollback page.
const VersionRows = 6

// VersionListRect is the version table card.
func VersionListRect() fb.Rect {
	return fb.Rect{X: Margin, Y: ContentTop, W: ScreenW - 2*Margin, H: 348}
}

// VersionRowRect returns the rectangle of row i (0-based) inside the list card.
func VersionRowRect(i int) fb.Rect {
	const rowH = 48
	return fb.Rect{X: Margin + 14, Y: ContentTop + 44 + i*rowH, W: ScreenW - 2*Margin - 28, H: rowH}
}

// VersionRowButtonRect returns the per-row "rollback to this version" button.
func VersionRowButtonRect(i int) fb.Rect {
	row := VersionRowRect(i)
	const bw, bh = 132, 36
	return fb.Rect{X: row.X + row.W - bw, Y: row.Y + (row.H-bh)/2, W: bw, H: bh}
}

// RollbackPrevRect is the big red "rollback to previous version" button.
func RollbackPrevRect() fb.Rect {
	return fb.Rect{X: Margin, Y: ContentTop + 360, W: ScreenW - 2*Margin, H: 64}
}

// ---- Page 3: security demonstration -------------------------------------

// SecurityCardRect returns the rectangle of security card i (0..3), laid out as
// a 2x2 grid.
func SecurityCardRect(i int) fb.Rect {
	col := i % 2
	row := i / 2
	w, h := 472, 140
	x := Margin + col*(w+16)
	y := ContentTop + row*(h+12)
	return fb.Rect{X: x, Y: y, W: w, H: h}
}

// SecurityButtonRect returns the big action button inside security card i.
func SecurityButtonRect(i int) fb.Rect {
	card := SecurityCardRect(i)
	const bw, bh = 156, 46
	return fb.Rect{X: card.X + card.W - 18 - bw, Y: card.Y + card.H - 16 - bh, W: bw, H: bh}
}

// SecurityResultRect is the bottom result card.
func SecurityResultRect() fb.Rect {
	return fb.Rect{X: Margin, Y: ContentTop + 308, W: ScreenW - 2*Margin, H: 116}
}

// NavRect returns the touch rectangle for navigation button i.
func NavRect(i int) fb.Rect { return NavButtonRect(i) }
