package ui

import (
	"fmt"
	"time"

	"trustlogic/edge_imx6ull/internal/fb"
)

// DrawFrame paints the whole screen for one page: gradient shell, header, page
// body and the navigation bar.
func DrawFrame(c *fb.Canvas, page Page, snap *StateData) {
	fillBackground(c)
	drawPage(c, page, snap)
	drawHeader(c, snap, page)
	drawNav(c, snap, page)
}

// drawHeader paints the top status bar: brand, live connectivity pill, server
// URL and mode badge.
func drawHeader(c *fb.Canvas, s *StateData, page Page) {
	band := fb.Rect{X: 0, Y: 0, W: ScreenW, H: HeaderH}
	c.FillVerticalGradient(band, fb.HexRGB(0x101A27), fb.HexRGB(0x0D1520))
	c.FillRect(0, HeaderH-2, ScreenW, 2, fb.RGBA(34, 211, 238, 70))

	// Brand mark.
	mark := fb.Rect{X: Margin, Y: 14, W: 36, H: 36}
	c.FillRoundRect(mark, 9, ColAccent)
	c.FillRoundRect(fb.Rect{X: mark.X + 3, Y: mark.Y + 3, W: mark.W - 6, H: mark.H / 2}, 7, fb.RGBA(255, 255, 255, 40))
	c.DrawTextCenteredIn(mark, "TL", fb.FontSmall, ColInk)

	c.DrawText(Margin+48, 8, "TrustLogic 边缘终端", fb.FontLarge, ColText)
	c.DrawText(Margin+48, 38, "i.MX6ULL · 1024×600 · 本地安全内核自治", fb.FontSmall, ColTextMut)

	// Right cluster, laid out from the right edge leftwards.
	x := ScreenW - Margin
	if s.Connected {
		x -= drawStatusPill(c, x, 12, "在线云端同步", ColGreen)
	} else {
		x -= drawStatusPill(c, x, 12, "离线缓存", ColRed)
	}
	x -= 10
	mode := s.ModeLabelZH
	if mode == "" {
		mode = s.Mode
	}
	modeCol := ColAmber
	if s.Mode == "hardware" {
		modeCol = ColAccent
	}
	x -= drawStatusPill(c, x, 12, mode, modeCol)
	// Server + clock line under the pills.
	right := fmt.Sprintf("%s   %s", s.ServerURL, time.Now().Format("15:04:05"))
	c.DrawTextRight(ScreenW-Margin, 36, right, fb.FontSmall, ColTextMut)
}

// drawStatusPill draws a dot + label chip whose right edge is at rightX, and
// returns its width.
func drawStatusPill(c *fb.Canvas, rightX, y int, label string, col fb.Color) int {
	w := fb.TextWidth(label, fb.FontSmall) + 34
	rc := fb.Rect{X: rightX - w, Y: y, W: w, H: 26}
	c.FillRoundRect(rc, 13, fb.RGBA(col.R, col.G, col.B, 34))
	c.DrawRoundRect(rc, 13, 1, fb.RGBA(col.R, col.G, col.B, 120))
	c.FillCircle(rc.X+13, rc.Y+13, 4, col)
	c.DrawText(rc.X+22, rc.Y+5, label, fb.FontSmall, col)
	return w
}

// drawNav paints the bottom navigation bar and highlights the active page.
func drawNav(c *fb.Canvas, s *StateData, page Page) {
	band := fb.Rect{X: 0, Y: ScreenH - NavH, W: ScreenW, H: NavH}
	c.FillVerticalGradient(band, fb.HexRGB(0x0F1723), fb.HexRGB(0x0B1119))
	c.FillRect(0, band.Y, ScreenW, 2, fb.RGBA(53, 72, 100, 255))
	for i := 0; i < int(PageCount); i++ {
		rc := NavRect(i)
		active := Page(i) == page
		style := BtnNeutral
		if active {
			style = BtnPrimary
		}
		// Small page index above the label keeps the bar readable at a glance.
		DrawButton(c, rc, ShortTitles[i], style, true, false)
		if active {
			c.FillRoundRect(fb.Rect{X: rc.X + rc.W/2 - 22, Y: rc.Y - 8, W: 44, H: 4}, 2, ColAccent)
		}
	}
}

// drawPage dispatches to the page body painter.
func drawPage(c *fb.Canvas, page Page, s *StateData) {
	switch page {
	case PageApprove:
		drawApprovePage(c, s)
	case PageVersions:
		drawVersionsPage(c, s)
	case PageSecurity:
		drawSecurityPage(c, s)
	default:
		drawDashboardPage(c, s)
	}
}

// ---- Page 0 ---------------------------------------------------------------

func drawDashboardPage(c *fb.Canvas, s *StateData) {
	nodeA, nodeB, chart, safety, alert := DashboardRects()
	drawNodeCard(c, nodeA, s.NodeA)
	drawNodeCard(c, nodeB, s.NodeB)

	// Live attitude chart.
	body := DrawCard(c, chart, "实时姿态曲线 (最近 120 点)", ColAccent)
	c.DrawTextRight(body.X+body.W, body.Y, fmt.Sprintf("Pitch %s   Roll %s", degText(s.MPUPitchCdeg), degText(s.MPURollCdeg)), fb.FontSmall, ColTextDim)
	c.DrawTextRight(body.X+body.W, body.Y+16, fmt.Sprintf("周期 %d ms", 100), fb.FontSmall, ColTextMut)
	chartBody := fb.Rect{X: body.X, Y: body.Y + 24, W: body.W, H: body.H - 26}
	DrawChart(c, chartBody, s.History, ChartStyle{Min: -1200, Max: 1200, Unit: "°", ShowRoll: true}, ColAccent)

	// Safety kernel summary.
	sbody := DrawCard(c, safety, "Safety Kernel", ColGreen)
	if !s.SafetyOK {
		c.DrawText(sbody.X, sbody.Y+2, "已降级", fb.FontLarge, ColRed)
	} else {
		c.DrawText(sbody.X, sbody.Y+2, "正常运行", fb.FontLarge, ColGreen)
	}
	msgLines := fb.WrapText(s.SafetyMsg, fb.FontSmall, sbody.W)
	if len(msgLines) > 2 {
		msgLines = msgLines[:2]
		msgLines[1] += "…"
	}
	for i, ln := range msgLines {
		c.DrawText(sbody.X, sbody.Y+34+i*18, ln, fb.FontSmall, ColTextDim)
	}
	lines := []struct{ k, v string }{
		{"规则条数", fmt.Sprintf("%d", s.SafetyRules)},
		{"拦截次数", fmt.Sprintf("%d", s.SafetyRejects)},
		{"执行周期", "50 ms"},
	}
	for i, ln := range lines {
		y := sbody.Y + 76 + i*20
		c.DrawText(sbody.X, y, ln.k, fb.FontSmall, ColTextMut)
		c.DrawTextRight(sbody.X+sbody.W, y, ln.v, fb.FontSmall, ColText)
	}

	// Alert strip.
	accent := ColGreen
	if s.AlertMsg != "" {
		accent = ColRed
	}
	abody := DrawCard(c, alert, "最新告警", accent)
	msg := s.AlertMsg
	fg := ColRed
	if msg == "" {
		msg = "系统运行正常，无待处理告警"
		fg = ColGreen
	}
	c.DrawTextClipped(abody.X, abody.Y+2, abody.W-160, msg, fb.FontLarge, fg)
	c.DrawTextRight(abody.X+abody.W, abody.Y+2, time.Now().Format("15:04:05"), fb.FontSmall, ColTextMut)
	c.DrawText(abody.X, abody.Y+34, "Safety Kernel 每拍校验输入快照与输出候选，越权写入将立即回滚", fb.FontSmall, ColTextMut)
}

func drawNodeCard(c *fb.Canvas, rc fb.Rect, n NodeInfo) {
	accent := ColGreen
	if !n.Online {
		accent = ColRed
	}
	body := DrawCard(c, rc, "节点 "+n.Label+" · 控制执行", accent)
	DrawLamp(c, body.X+22, body.Y+34, 15, n.Online, accent)

	state := n.StateName
	if state == "" {
		state = "UNKNOWN"
	}
	c.DrawText(body.X+50, body.Y+12, "运行状态", fb.FontSmall, ColTextMut)
	status := state
	statusCol := ColGreen
	if !n.Online {
		status = "离线"
		statusCol = ColRed
	}
	c.DrawText(body.X+50, body.Y+32, status, fb.FontLarge, statusCol)

	// Right block: active sequence and confirmation.
	x := body.X + body.W
	c.DrawTextRight(x, body.Y+12, "当前版本 seq", fb.FontSmall, ColTextMut)
	c.DrawTextRight(x, body.Y+30, fmt.Sprintf("%d", n.ActiveSeq), fb.FontLarge, ColText)
	conf := "未确认"
	confCol := ColAmber
	if n.ConfirmedSeq != 0 && n.ConfirmedSeq == n.ActiveSeq {
		conf = "已确认"
		confCol = ColGreen
	}
	c.DrawTextRight(x, body.Y+60, conf, fb.FontSmall, confCol)
	c.DrawTextRight(x-70, body.Y+60, fmt.Sprintf("回滚 %d 次", n.RollbackCnt), fb.FontSmall, ColTextMut)
}

// (page 1 to 3 below)

func degText(cdeg int32) string {
	return fmt.Sprintf("%+.1f°", float64(cdeg)/100.0)
}

func fmtClock(t time.Time) string {
	if t.IsZero() {
		return "--:--:--"
	}
	return t.Format("15:04:05")
}
