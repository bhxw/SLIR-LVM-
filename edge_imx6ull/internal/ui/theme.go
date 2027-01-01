// Package ui implements the 1024x600 industrial HMI for the edge terminal:
// a dark blue-grey shell with cyan accents, four pages and oversized touch
// targets. It is pure Go and renders through internal/fb, so the exact same
// drawing code produces the on-panel image and the PC acceptance PNGs.
package ui

import "trustlogic/edge_imx6ull/internal/fb"

// Design resolution of the ALPHA 7" panel.
const (
	ScreenW = 1024
	ScreenH = 600
)

// Chrome metrics.
const (
	HeaderH       = 64  // top status bar
	NavH          = 84  // bottom navigation bar
	NavButtonH    = 60  // >= 56 px finger target
	NavButtonW    = 232 // >= 200 px finger target
	NavGap        = 16
	Margin        = 24
	ContentTop    = HeaderH + 16
	ContentBottom = ScreenH - NavH - 8
)

// Palette: one dark blue-grey shell, cyan primary, card grey, traffic-light
// status colours. Kept deliberately small so every page reads as one product.
var (
	ColBgTop    = fb.HexRGB(0x1B2536)
	ColBg       = fb.HexRGB(0x182230)
	ColBgDeep   = fb.HexRGB(0x111925)
	ColCard     = fb.HexRGB(0x243044)
	ColCardHi   = fb.HexRGB(0x2C3A52)
	ColBorder   = fb.HexRGB(0x354864)
	ColBorderHi = fb.HexRGB(0x4A6488)
	ColText     = fb.HexRGB(0xE9EFF8)
	ColTextDim  = fb.HexRGB(0x93A5BE)
	ColTextMut  = fb.HexRGB(0x6C7F99)
	ColAccent   = fb.HexRGB(0x22D3EE)
	ColAccentD  = fb.HexRGB(0x0E7490)
	ColInk      = fb.HexRGB(0x08131D)
	ColGreen    = fb.HexRGB(0x34D399)
	ColGreenD   = fb.HexRGB(0x036B4E)
	ColRed      = fb.HexRGB(0xF87171)
	ColRedD     = fb.HexRGB(0x7F1D1D)
	ColAmber    = fb.HexRGB(0xFBBF24)
	ColAmberD   = fb.HexRGB(0x78350F)
	ColViolet   = fb.HexRGB(0xA78BFA)
)

// ButtonStyle selects a button's colour treatment.
type ButtonStyle int

const (
	// BtnPrimary is the cyan affirmative action.
	BtnPrimary ButtonStyle = iota
	// BtnDanger is the red destructive action.
	BtnDanger
	// BtnNeutral is the dark secondary action.
	BtnNeutral
	// BtnSuccess is the green confirming action.
	BtnSuccess
)

// Page identifies one of the four HMI pages.
type Page int

const (
	// PageDashboard is the overview dashboard.
	PageDashboard Page = iota
	// PageApprove is the version approval centre.
	PageApprove
	// PageVersions is the version list and rollback page.
	PageVersions
	// PageSecurity is the safety demonstration page.
	PageSecurity
	// PageCount is the number of pages.
	PageCount
)

// Titles are the navigation labels, in page order.
var Titles = [PageCount]string{"总览仪表盘", "审批中心", "版本回滚", "安全演示"}

// ShortTitles are used in the compact nav bar.
var ShortTitles = [PageCount]string{"总览", "审批", "版本", "安全"}

// NavButtonRect returns the touch rectangle of nav button i.
func NavButtonRect(i int) fb.Rect {
	totalW := int(PageCount)*NavButtonW + (int(PageCount)-1)*NavGap
	x0 := (ScreenW - totalW) / 2
	return fb.Rect{
		X: x0 + i*(NavButtonW+NavGap),
		Y: ScreenH - NavH + (NavH-NavButtonH)/2,
		W: NavButtonW,
		H: NavButtonH,
	}
}

// ContentRect is the usable content area between header and nav bar.
func ContentRect() fb.Rect {
	return fb.Rect{X: Margin, Y: ContentTop, W: ScreenW - 2*Margin, H: ContentBottom - ContentTop}
}

// fillBackground paints the shell: a subtle vertical gradient plus a cyan hair
// line under the header.
func fillBackground(c *fb.Canvas) {
	c.FillVerticalGradient(c.Bounds(), ColBgTop, ColBgDeep)
}
