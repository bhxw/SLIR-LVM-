package fb

import (
	"encoding/base64"
	"strings"
	"sync"
)

// FontSize selects a pre-generated dot-matrix bucket.
type FontSize int

const (
	// FontSmall is the body font: 16x16 CJK cells, 8x16 ASCII cells.
	FontSmall FontSize = iota
	// FontLarge is the heading font: 24x24 CJK cells, 12x24 ASCII cells.
	FontLarge
)

// LineHeight returns the pixel height of one text row for the given size.
func LineHeight(size FontSize) int {
	if size == FontLarge {
		return 24
	}
	return 16
}

var (
	fontOnce  sync.Once
	fontBlobs [2][]byte
	fontNames [2]string
	fontIndex [2]map[rune]GlyphRef
)

func initFont() {
	fontOnce.Do(func() {
		fontBlobs[FontSmall] = mustDecode(fontSmallData)
		fontBlobs[FontLarge] = mustDecode(fontLargeData)
		fontIndex[FontSmall] = fontSmallIndex
		fontIndex[FontLarge] = fontLargeIndex
	})
}

func mustDecode(s string) []byte {
	b, err := base64.StdEncoding.DecodeString(s)
	if err != nil {
		// A corrupted generated table must be visible, not silently blank.
		panic("fb: corrupt bitmap font blob: " + err.Error())
	}
	return b
}

// Glyph returns the glyph reference and its bits for r. Unknown runes fall back
// to '?' so the UI never renders holes.
func Glyph(r rune, size FontSize) (GlyphRef, []byte, bool) {
	initFont()
	if size != FontSmall && size != FontLarge {
		size = FontSmall
	}
	idx := fontIndex[size]
	ref, ok := idx[r]
	if !ok {
		ref, ok = idx['?']
		if !ok {
			return GlyphRef{}, nil, false
		}
	}
	blob := fontBlobs[size]
	start := int(ref.Off)
	n := ref.bytes()
	if start < 0 || start+n > len(blob) {
		return GlyphRef{}, nil, false
	}
	return ref, blob[start : start+n], true
}

// bytes returns the byte size of the glyph's 1-bit mask.
func (g GlyphRef) bytes() int {
	if g.W == 0 || g.H == 0 {
		return 0
	}
	stride := (int(g.W) + 7) / 8
	return stride * int(g.H)
}

// HasGlyph reports whether a real (non-fallback) glyph exists for r.
func HasGlyph(r rune, size FontSize) bool {
	initFont()
	if size != FontSmall && size != FontLarge {
		size = FontSmall
	}
	_, ok := fontIndex[size][r]
	return ok
}

// Advance returns the horizontal advance in pixels for r.
func Advance(r rune, size FontSize) int {
	ref, _, ok := Glyph(r, size)
	if !ok {
		return LineHeight(size) / 2
	}
	return int(ref.W)
}

// TextWidth measures a string in pixels.
func TextWidth(s string, size FontSize) int {
	w := 0
	for _, r := range s {
		w += Advance(r, size)
	}
	return w
}

// DrawText draws s with its top-left corner at (x, y) and returns the advance
// width. Glyph masks are OR-blitted, so the caller controls the colour.
func (c *Canvas) DrawText(x, y int, s string, size FontSize, col Color) int {
	if col.A == 0 {
		return 0
	}
	cursor := x
	for _, r := range s {
		ref, mask, ok := Glyph(r, size)
		if !ok {
			continue
		}
		if cursor >= c.W {
			break
		}
		c.drawGlyph(cursor, y, ref, mask, col)
		cursor += int(ref.W)
	}
	return cursor - x
}

// DrawTextClipped draws text but stops before exceeding maxWidth, appending an
// ellipsis when it had to cut.
func (c *Canvas) DrawTextClipped(x, y, maxWidth int, s string, size FontSize, col Color) int {
	full := TextWidth(s, size)
	if full <= maxWidth {
		return c.DrawText(x, y, s, size, col)
	}
	ell := "…"
	ellW := TextWidth(ell, size)
	budget := maxWidth - ellW
	cursor := x
	used := 0
	for _, r := range s {
		a := Advance(r, size)
		if used+a > budget {
			break
		}
		ref, mask, ok := Glyph(r, size)
		if ok {
			c.drawGlyph(cursor, y, ref, mask, col)
		}
		cursor += int(ref.W)
		used += a
	}
	// ASCII fallback if the ellipsis rune is missing from the table.
	if !HasGlyph('…', size) {
		ell = "..."
	}
	c.DrawText(cursor, y, ell, size, col)
	return cursor + TextWidth(ell, size) - x
}

// DrawTextRight draws s so that it ends at rightX.
func (c *Canvas) DrawTextRight(rightX, y int, s string, size FontSize, col Color) int {
	return c.DrawText(rightX-TextWidth(s, size), y, s, size, col)
}

// DrawTextCentered draws s horizontally centred on centerX.
func (c *Canvas) DrawTextCentered(centerX, y int, s string, size FontSize, col Color) int {
	return c.DrawText(centerX-TextWidth(s, size)/2, y, s, size, col)
}

// DrawTextCenteredIn centres s in rc both horizontally and vertically.
func (c *Canvas) DrawTextCenteredIn(rc Rect, s string, size FontSize, col Color) int {
	h := LineHeight(size)
	y := rc.Y + (rc.H-h)/2
	return c.DrawTextCentered(rc.X+rc.W/2, y, s, size, col)
}

func (c *Canvas) drawGlyph(x, y int, ref GlyphRef, mask []byte, col Color) {
	w, h := int(ref.W), int(ref.H)
	if w == 0 || h == 0 {
		return
	}
	stride := (w + 7) / 8
	if col.A == 255 {
		for row := 0; row < h; row++ {
			base := row * stride
			yy := y + row
			if yy < 0 || yy >= c.H {
				continue
			}
			for bit := 0; bit < w; bit++ {
				if mask[base+(bit>>3)]&(0x80>>(uint(bit)&7)) == 0 {
					continue
				}
				xx := x + bit
				if xx < 0 || xx >= c.W {
					continue
				}
				c.SetPixel(xx, yy, col)
			}
		}
		return
	}
	for row := 0; row < h; row++ {
		base := row * stride
		yy := y + row
		if yy < 0 || yy >= c.H {
			continue
		}
		for bit := 0; bit < w; bit++ {
			if mask[base+(bit>>3)]&(0x80>>(uint(bit)&7)) == 0 {
				continue
			}
			xx := x + bit
			if xx < 0 || xx >= c.W {
				continue
			}
			c.SetPixelBlend(xx, yy, col)
		}
	}
}

// WrapText greedily wraps s into lines no wider than maxWidth pixels. Explicit
// '\n' always starts a new line. CJK text wraps per rune; ASCII words wrap at
// spaces when a word fits on a line.
func WrapText(s string, size FontSize, maxWidth int) []string {
	if maxWidth <= 0 {
		return []string{s}
	}
	var lines []string
	for _, paragraph := range strings.Split(s, "\n") {
		runes := []rune(paragraph)
		if len(runes) == 0 {
			lines = append(lines, "")
			continue
		}
		var cur []rune
		curW := 0
		flush := func() {
			lines = append(lines, string(cur))
			cur = nil
			curW = 0
		}
		lastSpace := -1
		for _, r := range runes {
			a := Advance(r, size)
			if curW+a > maxWidth && len(cur) > 0 {
				// Prefer breaking at the last space for Latin text.
				if lastSpace >= 0 && lastSpace < len(cur)-1 {
					rest := append([]rune{}, cur[lastSpace+1:]...)
					// Keep the trailing space on the finished line so no character
					// is lost across the wrap.
					cur = cur[:lastSpace+1]
					flush()
					cur = rest
					for _, rr := range rest {
						curW += Advance(rr, size)
					}
					lastSpace = -1
				} else {
					flush()
					lastSpace = -1
				}
			}
			cur = append(cur, r)
			curW += a
			if r == ' ' || r == '\t' {
				lastSpace = len(cur) - 1
			}
		}
		if len(cur) > 0 {
			flush()
		}
	}
	return lines
}
