package ui

import (
	"fmt"

	"trustlogic/edge_imx6ull/internal/fb"
)

// statusBadgeColors maps a registry status to badge fg/bg colours.
func statusBadgeColors(status string) (fg, bg fb.Color) {
	_, cls := StatusZH(status)
	switch cls {
	case 0: // pending
		return ColAmber, fb.RGBA(251, 191, 36, 36)
	case 1: // active
		return ColAccent, fb.RGBA(34, 211, 238, 36)
	case 2: // confirmed
		return ColGreen, fb.RGBA(52, 211, 153, 36)
	case 3: // rejected
		return ColRed, fb.RGBA(248, 113, 113, 36)
	case 4: // rolled back
		return ColViolet, fb.RGBA(167, 139, 250, 36)
	default:
		return ColTextDim, fb.RGBA(147, 165, 190, 28)
	}
}

// drawBadge paints a compact status badge and returns its width.
func drawBadge(c *fb.Canvas, x, y int, text string, fg, bg fb.Color) int {
	h := 26
	w := fb.TextWidth(text, fb.FontSmall) + 20
	rc := fb.Rect{X: x, Y: y, W: w, H: h}
	c.FillRoundRect(rc, 7, bg)
	c.DrawRoundRect(rc, 7, 1, fb.RGBA(fg.R, fg.G, fg.B, 130))
	c.DrawTextCenteredIn(rc, text, fb.FontSmall, fg)
	return w
}

// ---- Page 1: approval centre ---------------------------------------------

func drawApprovePage(c *fb.Canvas, s *StateData) {
	pendingRC, rulesRC, approve, reject, observe := ApproveRects()

	if s.PendingVersion == nil {
		body := DrawCard(c, pendingRC, "待审批版本", ColGreen)
		c.DrawTextCenteredIn(fb.Rect{X: body.X, Y: body.Y + 10, W: body.W, H: 30},
			"当前没有待审批版本", fb.FontLarge, ColTextDim)
		c.DrawTextCenteredIn(fb.Rect{X: body.X, Y: body.Y + 60, W: body.W, H: 24},
			"在云端生成新逻辑后，1 秒内会自动出现在这里；离线时保持缓存", fb.FontSmall, ColTextMut)
	} else {
		v := s.PendingVersion
		title := fmt.Sprintf("待审批版本 v%d · seq %d", v.ID, v.Seq)
		body := DrawCard(c, pendingRC, title, ColAmber)

		// Meta chips, right-aligned on the card title row.
		x := pendingRC.X + pendingRC.W - 18
		tags := []string{
			fmt.Sprintf("包 %s", humanBytes(v.SizeBytes)),
			fmt.Sprintf("权限 R%d/W%d", v.CapsRead, v.CapsWrite),
			fmt.Sprintf("周期 %dms", v.PeriodMS),
		}
		if v.Level != "" {
			tags = append(tags, v.Level)
		}
		for _, t := range tags {
			w := fb.TextWidth(t, fb.FontSmall) + 20
			x -= w
			DrawTag(c, x, pendingRC.Y+8, t, ColTextDim, ColBorder)
			x -= 8
		}

		// Natural-language instruction, large and wrapped.
		lines := fb.WrapText(v.Instruction, fb.FontLarge, body.W)
		if len(lines) > 3 {
			lines = lines[:3]
			lines[2] += "…"
		}
		// Centre the instruction block in the space above the hint line.
		areaH := body.H - 34
		blockH := len(lines) * 30
		y := body.Y + (areaH-blockH)/2
		if y < body.Y {
			y = body.Y
		}
		for _, ln := range lines {
			c.DrawText(body.X, y, ln, fb.FontLarge, ColText)
			y += 30
		}
		// Offline hint / source line.
		hint := fmt.Sprintf("来源 %s · %s · 等待操作员确认", v.Level, v.SummaryZH)
		if !s.Connected {
			hint = "离线缓存中：批准/拒绝意图将在恢复连接后自动重放"
		}
		c.DrawTextClipped(body.X, body.Y+body.H-22, body.W, hint, fb.FontSmall, ColTextMut)
	}

	// Rules summary card.
	rbody := DrawCard(c, rulesRC, "规则摘要与安全约束 (Safety Kernel)", ColGreen)
	summary := "编译期静态校验通过：只读传感器快照、只写输出候选，写入范围与周期均在安全边界内"
	if s.PendingVersion != nil && s.PendingVersion.SummaryZH != "" {
		summary = s.PendingVersion.SummaryZH
	}
	lines := fb.WrapText(summary, fb.FontSmall, rbody.W)
	if len(lines) > 2 {
		lines = lines[:2]
	}
	for i, ln := range lines {
		c.DrawText(rbody.X, rbody.Y+i*20, ln, fb.FontSmall, ColText)
	}
	res := "最近操作：暂无"
	if s.LastActionResult != "" {
		res = "最近操作：" + s.LastActionResult
	}
	c.DrawTextClipped(rbody.X, rbody.Y+44, rbody.W, res, fb.FontSmall, ColTextDim)

	// Decision buttons.
	enabled := s.PendingVersion != nil
	DrawButton(c, approve, "批准发布", BtnPrimary, enabled, false)
	DrawButton(c, reject, "拒绝", BtnDanger, enabled, false)
	DrawButton(c, observe, "保持观察", BtnNeutral, true, false)
	if !enabled {
		c.DrawTextCentered(approve.X+approve.W/2, approve.Y+approve.H-18, "无待审批版本", fb.FontSmall, ColTextMut)
	}
	if !s.Connected {
		c.DrawTextCentered(observe.X+observe.W/2, observe.Y+observe.H-18, "离线：意图将缓存", fb.FontSmall, ColTextMut)
	}
}

func humanBytes(n int) string {
	if n <= 0 {
		return "0 B"
	}
	if n < 1024 {
		return fmt.Sprintf("%d B", n)
	}
	return fmt.Sprintf("%.1f KB", float64(n)/1024.0)
}

// ---- Page 2: versions & rollback -----------------------------------------

func drawVersionsPage(c *fb.Canvas, s *StateData) {
	listRC := VersionListRect()
	DrawCard(c, listRC, fmt.Sprintf("版本历史 (最近 %d 个)", VersionRows), ColAccent)
	// Right-aligned counter on the card title row.
	c.DrawTextRight(listRC.X+listRC.W-18, listRC.Y+12, fmt.Sprintf("共 %d 个版本", len(s.Versions)), fb.FontSmall, ColTextDim)

	// Column titles.
	cols := VersionRowRect(0)
	c.DrawText(cols.X+88, listRC.Y+32, "指令摘要", fb.FontSmall, ColTextMut)
	c.DrawText(cols.X+588, listRC.Y+32, "节点", fb.FontSmall, ColTextMut)
	c.DrawText(cols.X+640, listRC.Y+32, "状态", fb.FontSmall, ColTextMut)
	c.DrawTextRight(cols.X+cols.W-16, listRC.Y+32, "操作", fb.FontSmall, ColTextMut)

	n := len(s.Versions)
	if n > VersionRows {
		n = VersionRows
	}
	if n == 0 {
		c.DrawTextCenteredIn(fb.Rect{X: listRC.X, Y: listRC.Y + 120, W: listRC.W, H: 40},
			"暂无版本记录（云端生成并下发后显示）", fb.FontLarge, ColTextDim)
	}
	for i := 0; i < n; i++ {
		drawVersionRow(c, i, s.Versions[i], versionRollbackEnabled(s.Versions[i], s))
	}

	// Big destructive rollback fallback.
	btn := RollbackPrevRect()
	DrawButton(c, btn, "回滚上一版本（安全兜底）", BtnDanger, true, false)
}

// versionRollbackEnabled reports whether the "rollback to this version" button
// applies: the row must not already be the active version of its node.
func versionRollbackEnabled(v VersionInfo, s *StateData) bool {
	if v.Status == "active" {
		return false
	}
	active := s.NodeA.ActiveSeq
	if v.Node == 2 {
		active = s.NodeB.ActiveSeq
	}
	return active == 0 || v.Seq != active
}

func drawVersionRow(c *fb.Canvas, i int, v VersionInfo, enabled bool) {
	row := VersionRowRect(i)
	if i%2 == 0 {
		c.FillRoundRect(row, 8, fb.RGBA(255, 255, 255, 10))
	}
	// seq chip.
	chip := fb.Rect{X: row.X + 12, Y: row.Y + 10, W: 64, H: 28}
	c.FillRoundRect(chip, 8, fb.HexRGB(0x18222F))
	c.DrawRoundRect(chip, 8, 1, fb.RGBA(34, 211, 238, 90))
	c.DrawTextCenteredIn(chip, fmt.Sprintf("#%d", v.Seq), fb.FontSmall, ColAccent)

	// Instruction summary.
	inst := v.Instruction
	if inst == "" {
		inst = v.SummaryZH
	}
	if inst == "" {
		inst = "（无指令文本）"
	}
	c.DrawTextClipped(row.X+88, row.Y+16, 490, inst, fb.FontSmall, ColText)

	// Node tag + status badge.
	nodeLabel := "A"
	if v.Node == 2 {
		nodeLabel = "B"
	}
	nodeTag := fb.Rect{X: row.X + 600, Y: row.Y + 11, W: 26, H: 26}
	c.FillRoundRect(nodeTag, 6, fb.HexRGB(0x1B2534))
	c.DrawTextCenteredIn(nodeTag, nodeLabel, fb.FontSmall, ColTextDim)

	label, _ := StatusZH(v.Status)
	fg, bg := statusBadgeColors(v.Status)
	drawBadge(c, row.X+636, row.Y+11, label, fg, bg)

	// Per-row rollback button (disabled for the row that is already active).
	DrawButton(c, VersionRowButtonRect(i), "回滚到此", BtnNeutral, enabled, false)
}

// ---- Page 3: security demonstration --------------------------------------

var attackCards = [4]struct {
	Title string
	Desc  string
	Kind  string
}{
	{"篡改包测试", "篡改包体首字节，验证完整性拦截", "tamper"},
	{"重放旧包测试", "重放历史签名包，验证防重放", "replay"},
	{"死循环回滚测试", "注入死循环，验证超时自动回滚", "malicious_loop"},
	{"传感器失联保护", "切断 IMU 心跳，验证失效安全", "stale_sensor"},
}

func drawSecurityPage(c *fb.Canvas, s *StateData) {
	for i := range attackCards {
		card := SecurityCardRect(i)
		accent := []fb.Color{ColRed, ColAmber, ColViolet, ColAccent}[i]
		DrawCard(c, card, "", fb.Color{})
		// Accent left bar + index badge.
		c.FillRoundRect(fb.Rect{X: card.X + 1, Y: card.Y + 12, W: 4, H: card.H - 24}, 2, accent)
		num := fb.Rect{X: card.X + 18, Y: card.Y + 18, W: 34, H: 34}
		c.FillRoundRect(num, 17, fb.RGBA(accent.R, accent.G, accent.B, 40))
		c.DrawTextCenteredIn(num, fmt.Sprintf("%02d", i+1), fb.FontSmall, accent)

		c.DrawText(card.X+64, card.Y+20, attackCards[i].Title, fb.FontLarge, ColText)
		// The button sits in the bottom-right corner, so the description may use
		// the full card width for its first two rows.
		lines := fb.WrapText(attackCards[i].Desc, fb.FontSmall, card.W-82)
		if len(lines) > 2 {
			lines = lines[:2]
			lines[1] += "…"
		}
		for j, ln := range lines {
			c.DrawText(card.X+64, card.Y+52+j*19, ln, fb.FontSmall, ColTextMut)
		}

		last := s.LastAttackKind == attackCards[i].Kind
		btn := SecurityButtonRect(i)
		DrawButton(c, btn, "运行测试", BtnNeutral, true, false)
		if last {
			// Highlight the card whose demo produced the result below: a subtle
			// accent border plus a corner tag that keeps the title row clear.
			c.DrawRoundRect(fb.Rect{X: card.X - 1, Y: card.Y - 1, W: card.W + 2, H: card.H + 2}, 11, 1,
				fb.RGBA(accent.R, accent.G, accent.B, 150))
			tw := fb.TextWidth("上次运行", fb.FontSmall) + 20
			DrawTag(c, card.X+card.W-18-tw, card.Y+14, "上次运行", accent, fb.RGBA(accent.R, accent.G, accent.B, 140))
		}
	}

	// Result card.
	rc := SecurityResultRect()
	accent := ColGreen
	if s.LastAttackKind != "" && !s.LastAttackBlocked {
		accent = ColRed
	}
	body := DrawCard(c, rc, "最近一次安全演示结果", accent)
	if s.LastAttackKind == "" {
		c.DrawText(body.X, body.Y+4, "尚未运行演示", fb.FontLarge, ColTextDim)
		c.DrawText(body.X, body.Y+40, "点击上方任意卡片按钮，调用云端接口执行真实攻击注入并观察拦截结果", fb.FontSmall, ColTextMut)
		return
	}
	verdict := "已拦截"
	vcol := ColGreen
	if !s.LastAttackBlocked {
		verdict = "未拦截"
		vcol = ColRed
	}
	c.DrawText(body.X, body.Y+2, verdict, fb.FontLarge, vcol)
	kindLabel := map[string]string{
		"tamper": "篡改包", "replay": "重放旧包", "malicious_loop": "死循环", "stale_sensor": "传感器失联",
	}[s.LastAttackKind]
	c.DrawText(body.X+110, body.Y+6, "类型："+kindLabel, fb.FontSmall, ColTextDim)
	c.DrawText(body.X+110, body.Y+26, "累计运行 "+fmt.Sprintf("%d", s.AttackRuns)+" 次", fb.FontSmall, ColTextMut)
	c.DrawTextRight(body.X+body.W, body.Y+6, fmtClock(s.LastAttackAt), fb.FontSmall, ColTextMut)
	c.DrawTextClipped(body.X, body.Y+46, body.W, s.LastAttackMsg, fb.FontSmall, ColText)
}
