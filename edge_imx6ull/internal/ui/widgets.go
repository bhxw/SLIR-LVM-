package ui

import (
	"fmt"
	"math"

	"trustlogic/edge_imx6ull/internal/fb"
)

// DrawCard paints a rounded panel with an optional 4 px accent bar and returns
// the usable content rectangle inside it.
func DrawCard(c *fb.Canvas, rc fb.Rect, title string, accent fb.Color) fb.Rect {
	const radius = 10
	// Soft drop shadow keeps cards visually lifted off the gradient shell.
	c.FillRoundRect(fb.Rect{X: rc.X, Y: rc.Y + 3, W: rc.W, H: rc.H}, radius, fb.RGBA(0, 0, 0, 80))
	c.FillRoundRect(rc, radius, ColCard)
	c.DrawRoundRect(rc, radius, 1, ColBorder)
	if accent.A != 0 {
		bar := fb.Rect{X: rc.X + 1, Y: rc.Y + 12, W: 4, H: rc.H - 24}
		c.FillRoundRect(bar, 2, accent)
	}
	if title != "" {
		c.DrawText(rc.X+18, rc.Y+12, title, fb.FontSmall, ColTextDim)
		return fb.Rect{X: rc.X + 18, Y: rc.Y + 34, W: rc.W - 36, H: rc.H - 46}
	}
	return fb.Rect{X: rc.X + 18, Y: rc.Y + 16, W: rc.W - 36, H: rc.H - 32}
}

// styleColors resolves foreground/background for a button style.
func styleColors(style ButtonStyle) (bg, fg, border fb.Color) {
	switch style {
	case BtnDanger:
		return ColRed, fb.HexRGB(0xFFF6F6), fb.HexRGB(0xFF9E9E)
	case BtnSuccess:
		return ColGreen, ColInk, fb.HexRGB(0x6EE7B7)
	case BtnNeutral:
		return ColCardHi, ColText, ColBorderHi
	default:
		return ColAccent, ColInk, fb.HexRGB(0x67E8F9)
	}
}

// DrawButton paints an oversized touch button. When enabled is false the button
// renders in a muted "offline / unavailable" state but keeps its label legible.
func DrawButton(c *fb.Canvas, rc fb.Rect, label string, style ButtonStyle, enabled, pressed bool) {
	bg, fg, border := styleColors(style)
	if !enabled {
		bg, fg, border = ColCardHi, ColTextMut, ColBorder
	}
	if pressed {
		bg = lighten(bg, 0.18)
	}
	radius := rc.H / 3
	if radius > 16 {
		radius = 16
	}
	if radius < 6 {
		radius = 6
	}
	c.FillRoundRect(fb.Rect{X: rc.X, Y: rc.Y + 2, W: rc.W, H: rc.H}, radius, fb.RGBA(0, 0, 0, 90))
	c.FillRoundRect(rc, radius, bg)
	// Thin top highlight + bottom shade give a physical key feel without turning
	// the button into a "pill inside a pill".
	c.FillRoundRect(fb.Rect{X: rc.X + 4, Y: rc.Y + 3, W: rc.W - 8, H: 3}, 2, fb.RGBA(255, 255, 255, 34))
	c.FillRoundRect(fb.Rect{X: rc.X + 4, Y: rc.Y + rc.H - 5, W: rc.W - 8, H: 2}, 1, fb.RGBA(0, 0, 0, 45))
	c.DrawRoundRect(rc, radius, 1, border)

	size := fb.FontSmall
	if rc.H >= 64 && rc.W >= 240 {
		size = fb.FontLarge
	}
	c.DrawTextCenteredIn(fb.Rect{X: rc.X, Y: rc.Y, W: rc.W, H: rc.H}, label, size, fg)
}

// DrawLamp draws a round status indicator with a soft glow.
func DrawLamp(c *fb.Canvas, cx, cy, r int, on bool, col fb.Color) {
	glow := col
	glow.A = 70
	c.FillCircle(cx, cy, r+4, glow)
	body := col
	if !on {
		body = fb.HexRGB(0x475569)
	}
	c.FillCircle(cx, cy, r, body)
	c.FillCircle(cx-r/3, cy-r/3, r/3, fb.RGBA(255, 255, 255, 110))
}

// DrawPill draws a rounded label chip and returns its width.
func DrawPill(c *fb.Canvas, x, y int, text string, fg, bg fb.Color, size fb.FontSize) int {
	h := fb.LineHeight(size) + 8
	w := fb.TextWidth(text, size) + 18
	rc := fb.Rect{X: x, Y: y, W: w, H: h}
	c.FillRoundRect(rc, h/2, bg)
	c.DrawTextCenteredIn(rc, text, size, fg)
	return w
}

// DrawTag draws a small bordered tag and returns its width.
func DrawTag(c *fb.Canvas, x, y int, text string, fg, border fb.Color) int {
	h := 26
	w := fb.TextWidth(text, fb.FontSmall) + 20
	rc := fb.Rect{X: x, Y: y, W: w, H: h}
	c.FillRoundRect(rc, 6, fb.RGBA(255, 255, 255, 12))
	c.DrawRoundRect(rc, 6, 1, border)
	c.DrawTextCenteredIn(rc, text, fb.FontSmall, fg)
	return w
}

// DrawProgress draws a thin progress bar (frac in [0,1]).
func DrawProgress(c *fb.Canvas, rc fb.Rect, frac float64, col fb.Color) {
	if frac < 0 {
		frac = 0
	}
	if frac > 1 {
		frac = 1
	}
	c.FillRoundRect(rc, rc.H/2, fb.HexRGB(0x1B2433))
	if frac > 0 {
		w := int(float64(rc.W) * frac)
		if w < rc.H {
			w = rc.H
		}
		c.FillRoundRect(fb.Rect{X: rc.X, Y: rc.Y, W: w, H: rc.H}, rc.H/2, col)
	}
}

// ChartStyle configures a chart card body.
type ChartStyle struct {
	Min, Max int32
	Unit     string
	Label    string
	ShowRoll bool
}

// DrawChart renders a scrolling line chart of pitch (and optionally roll) into
// rc. Samples are oldest-first; the newest sample sits on the right edge.
func DrawChart(c *fb.Canvas, rc fb.Rect, samples []Sample, st ChartStyle, col fb.Color) {
	if rc.W <= 4 || rc.H <= 10 {
		return
	}
	// Grid.
	for i := 1; i < 4; i++ {
		y := rc.Y + rc.H*i/4
		for x := rc.X; x < rc.X+rc.W; x += 6 {
			c.FillRect(x, y, 3, 1, fb.RGBA(255, 255, 255, 16))
		}
	}
	// Range labels.
	c.DrawText(rc.X, rc.Y-2, fmt.Sprintf("%d%s", st.Max/100, st.Unit), fb.FontSmall, ColTextMut)
	c.DrawText(rc.X, rc.Y+rc.H-16, fmt.Sprintf("%d%s", st.Min/100, st.Unit), fb.FontSmall, ColTextMut)
	left := rc.X + 34
	plot := fb.Rect{X: left, Y: rc.Y, W: rc.W - 34, H: rc.H}
	if plot.W < 8 {
		return
	}
	c.DrawVLine(left-6, rc.Y, rc.Y+rc.H-1, fb.RGBA(255, 255, 255, 30))
	c.DrawHLine(left, rc.X+plot.W, rc.Y+plot.H/2, fb.RGBA(255, 255, 255, 24))

	if len(samples) < 2 {
		c.DrawTextCenteredIn(plot, "等待遥测数据", fb.FontSmall, ColTextMut)
		return
	}
	span := float64(st.Max - st.Min)
	if span <= 0 {
		span = 1
	}
	toY := func(v int32) int {
		f := float64(v-st.Min) / span
		if f < 0 {
			f = 0
		}
		if f > 1 {
			f = 1
		}
		return plot.Y + plot.H - 1 - int(f*float64(plot.H-1))
	}
	idxFor := func(x int) int {
		t := float64(x) / float64(plot.W-1)
		i := int(t * float64(len(samples)-1))
		if i < 0 {
			i = 0
		}
		if i >= len(samples) {
			i = len(samples) - 1
		}
		return i
	}
	// Area fill under the pitch curve (alpha) then the curve itself.
	baseY := plot.Y + plot.H - 1
	for x := 0; x < plot.W; x++ {
		i := idxFor(x)
		y := toY(samples[i].PitchCdeg)
		if y < baseY {
			c.FillRect(plot.X+x, y, 1, baseY-y, fb.RGBA(col.R, col.G, col.B, 38))
		}
	}
	pts := make([]fb.Point, 0, plot.W)
	for x := 0; x < plot.W; x++ {
		i := idxFor(x)
		pts = append(pts, fb.Point{X: plot.X + x, Y: toY(samples[i].PitchCdeg)})
	}
	c.DrawPolyline(pts, 2, col)
	if st.ShowRoll {
		pts = pts[:0]
		for x := 0; x < plot.W; x++ {
			i := idxFor(x)
			pts = append(pts, fb.Point{X: plot.X + x, Y: toY(samples[i].RollCdeg)})
		}
		c.DrawPolyline(pts, 1, ColViolet)
	}
	// Latest value marker.
	last := samples[len(samples)-1]
	my := toY(last.PitchCdeg)
	c.FillCircle(plot.X+plot.W-2, my, 4, col)
	c.FillCircle(plot.X+plot.W-2, my, 2, ColCard)
}

// DrawRing draws a circular gauge for a value in [-range, +range] degrees.
func DrawRing(c *fb.Canvas, cx, cy, r int, valueCdeg int32, maxCdeg int32, col fb.Color) {
	c.DrawCircle(cx, cy, r, fb.HexRGB(0x1E2A3B))
	c.DrawCircle(cx, cy, r-1, fb.HexRGB(0x1E2A3B))
	frac := 0.0
	if maxCdeg > 0 {
		frac = float64(valueCdeg) / float64(maxCdeg)
	}
	if frac > 1 {
		frac = 1
	}
	if frac < -1 {
		frac = -1
	}
	// Draw the arc by sampling the sweep from -135 deg (min) to +135 deg.
	steps := int(270 * math.Abs(frac))
	dir := 1.0
	if frac < 0 {
		dir = -1
	}
	start := -135.0
	if frac < 0 {
		start = -135.0 + 270.0
	}
	for i := 0; i < steps; i++ {
		a := (start + dir*float64(i)) * math.Pi / 180
		x := cx + int(float64(r-3)*math.Cos(a))
		y := cy + int(float64(r-3)*math.Sin(a))
		c.FillCircle(x, y, 2, col)
	}
}

// lighten mixes a colour towards white.
func lighten(c fb.Color, t float64) fb.Color {
	mix := func(v uint8) uint8 {
		f := float64(v) + (255-float64(v))*t
		if f > 255 {
			f = 255
		}
		return uint8(f)
	}
	return fb.RGBA(mix(c.R), mix(c.G), mix(c.B), c.A)
}

// darken mixes a colour towards black.
func darken(c fb.Color, t float64) fb.Color {
	mix := func(v uint8) uint8 { return uint8(float64(v) * (1 - t)) }
	return fb.RGB(mix(c.R), mix(c.G), mix(c.B))
}
