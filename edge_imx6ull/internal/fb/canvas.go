// Package fb implements a dependency-free software pixel canvas for the
// i.MX6ULL edge HMI: RGB565 (16 bpp) and 32 bpp BGRA/RGBA framebuffers,
// drawing primitives, a pre-generated 1-bit CJK/Latin bitmap font and PNG
// export for PC acceptance previews.
//
// Everything here is pure Go standard library so the same code builds both for
// windows/amd64 (preview + unit tests) and linux/arm with CGO disabled.
package fb

import "math"

// Format is the on-screen pixel layout.
type Format int

const (
	// RGB565 is the classic 16 bpp i.MX6ULL panel format (little endian).
	RGB565 Format = iota
	// BGRA8888 is the 32 bpp ARM little-endian framebuffer layout (B,G,R,X).
	BGRA8888
	// RGBA8888 is a 32 bpp straight layout, handy for PNG round-trips / tests.
	RGBA8888
)

// BytesPerPixel reports the storage size of one pixel.
func (f Format) BytesPerPixel() int {
	if f == RGB565 {
		return 2
	}
	return 4
}

// String names the format for logs.
func (f Format) String() string {
	switch f {
	case RGB565:
		return "RGB565"
	case BGRA8888:
		return "BGRA8888"
	default:
		return "RGBA8888"
	}
}

// Color is an 8-bit-per-channel colour. A == 0 means fully transparent; use
// Opaque/HexRGB helpers to build opaque colours.
type Color struct {
	R, G, B, A uint8
}

// RGB returns an opaque colour.
func RGB(r, g, b uint8) Color { return Color{R: r, G: g, B: b, A: 255} }

// RGBA returns a colour with explicit alpha (alpha blended by the canvas).
func RGBA(r, g, b, a uint8) Color { return Color{R: r, G: g, B: b, A: a} }

// HexRGB builds an opaque colour from 0xRRGGBB.
func HexRGB(v uint32) Color {
	return Color{R: uint8(v >> 16), G: uint8(v >> 8), B: uint8(v), A: 255}
}

// WithAlpha returns the same colour at the given opacity.
func (c Color) WithAlpha(a uint8) Color { c.A = a; return c }

// Blend mixes c over dst with c.A as the weight.
func (c Color) Blend(dst Color) Color {
	if c.A == 0 {
		return dst
	}
	if c.A == 255 {
		return c
	}
	a := int(c.A)
	ia := 255 - a
	return Color{
		R: uint8((int(c.R)*a + int(dst.R)*ia) / 255),
		G: uint8((int(c.G)*a + int(dst.G)*ia) / 255),
		B: uint8((int(c.B)*a + int(dst.B)*ia) / 255),
		A: 255,
	}
}

// Point is a 2D integer coordinate.
type Point struct {
	X, Y int
}

// Rect is an axis-aligned rectangle in canvas pixels.
type Rect struct {
	X, Y, W, H int
}

// Empty reports whether the rectangle has no area.
func (r Rect) Empty() bool { return r.W <= 0 || r.H <= 0 }

// Contains reports whether (x, y) lies inside the rectangle (half-open).
func (r Rect) Contains(x, y int) bool {
	return x >= r.X && y >= r.Y && x < r.X+r.W && y < r.Y+r.H
}

// Inset shrinks the rectangle on all sides.
func (r Rect) Inset(d int) Rect { return Rect{r.X + d, r.Y + d, r.W - 2*d, r.H - 2*d} }

// Right returns the exclusive right edge.
func (r Rect) Right() int { return r.X + r.W }

// Bottom returns the exclusive bottom edge.
func (r Rect) Bottom() int { return r.Y + r.H }

// Canvas is a software pixel buffer. Pix is laid out row-major with Stride
// bytes per row, so it can wrap an mmap'ed /dev/fb0 (stride != W*bpp) without a
// copy.
type Canvas struct {
	W, H   int
	Stride int
	Format Format
	Pix    []byte
	bpp    int
}

// NewCanvas allocates a canvas with a tightly packed stride.
func NewCanvas(w, h int, f Format) *Canvas {
	if w <= 0 || h <= 0 {
		w, h = 1, 1
	}
	c := &Canvas{W: w, H: h, Format: f, bpp: f.BytesPerPixel()}
	c.Stride = w * c.bpp
	c.Pix = make([]byte, c.Stride*h)
	return c
}

// NewCanvasFromPix wraps caller-owned storage (e.g. a framebuffer mapping or a
// double-buffer). stride is in bytes and must be >= w*bpp.
func NewCanvasFromPix(pix []byte, w, h, stride int, f Format) *Canvas {
	bpp := f.BytesPerPixel()
	if stride < w*bpp {
		stride = w * bpp
	}
	return &Canvas{W: w, H: h, Stride: stride, Format: f, Pix: pix, bpp: bpp}
}

// Bounds returns the canvas rectangle.
func (c *Canvas) Bounds() Rect { return Rect{0, 0, c.W, c.H} }

// Clear fills the whole canvas.
func (c *Canvas) Clear(col Color) { c.FillRect(0, 0, c.W, c.H, col) }

func (c *Canvas) inBounds(x, y int) bool { return x >= 0 && y >= 0 && x < c.W && y < c.H }

func (c *Canvas) offset(x, y int) int { return y*c.Stride + x*c.bpp }

// pack16 converts a colour to RGB565 in little-endian byte order.
func (c *Canvas) pack16(col Color) (byte, byte) {
	v := uint16(col.R>>3)<<11 | uint16(col.G>>2)<<5 | uint16(col.B>>3)
	return byte(v), byte(v >> 8)
}

// SetPixel writes col at (x, y), alpha blending when needed and silently
// clipping when outside the canvas.
func (c *Canvas) SetPixel(x, y int, col Color) {
	if !c.inBounds(x, y) || col.A == 0 {
		return
	}
	o := c.offset(x, y)
	if col.A == 255 {
		switch c.Format {
		case RGB565:
			lo, hi := c.pack16(col)
			c.Pix[o] = lo
			c.Pix[o+1] = hi
		case BGRA8888:
			c.Pix[o] = col.B
			c.Pix[o+1] = col.G
			c.Pix[o+2] = col.R
			c.Pix[o+3] = 0xFF
		default:
			c.Pix[o] = col.R
			c.Pix[o+1] = col.G
			c.Pix[o+2] = col.B
			c.Pix[o+3] = 0xFF
		}
		return
	}
	c.SetPixelBlend(x, y, col)
}

// SetPixelBlend alpha-blends col over the existing pixel.
func (c *Canvas) SetPixelBlend(x, y int, col Color) {
	if !c.inBounds(x, y) || col.A == 0 {
		return
	}
	dst := c.GetPixel(x, y)
	out := col.Blend(dst)
	out.A = 255
	c.SetPixel(x, y, out)
}

// GetPixel reads a pixel; out-of-bounds reads return black.
func (c *Canvas) GetPixel(x, y int) Color {
	if !c.inBounds(x, y) {
		return Color{A: 255}
	}
	o := c.offset(x, y)
	switch c.Format {
	case RGB565:
		v := uint16(c.Pix[o]) | uint16(c.Pix[o+1])<<8
		// Expand 5/6/5 bits back to 8-bit so callers always see 0..255 channels.
		r5 := (v >> 11) & 0x1F
		g6 := (v >> 5) & 0x3F
		b5 := v & 0x1F
		return Color{
			R: uint8(r5<<3 | r5>>2),
			G: uint8(g6<<2 | g6>>4),
			B: uint8(b5<<3 | b5>>2),
			A: 255,
		}
	case BGRA8888:
		return Color{R: c.Pix[o+2], G: c.Pix[o+1], B: c.Pix[o], A: 255}
	default:
		return Color{R: c.Pix[o], G: c.Pix[o+1], B: c.Pix[o+2], A: 255}
	}
}

// FillRect fills an axis-aligned rectangle, clipping to the canvas.
func (c *Canvas) FillRect(x, y, w, h int, col Color) {
	if col.A == 0 {
		return
	}
	// Clip.
	if x < 0 {
		w += x
		x = 0
	}
	if y < 0 {
		h += y
		y = 0
	}
	if x+w > c.W {
		w = c.W - x
	}
	if y+h > c.H {
		h = c.H - y
	}
	if w <= 0 || h <= 0 {
		return
	}
	if col.A != 255 {
		for yy := y; yy < y+h; yy++ {
			for xx := x; xx < x+w; xx++ {
				c.SetPixelBlend(xx, yy, col)
			}
		}
		return
	}
	// Solid fast path: build one row then replicate.
	switch c.Format {
	case RGB565:
		lo, hi := c.pack16(col)
		for yy := y; yy < y+h; yy++ {
			row := c.Pix[yy*c.Stride:]
			for xx := x; xx < x+w; xx++ {
				row[xx*2] = lo
				row[xx*2+1] = hi
			}
		}
	case BGRA8888:
		for yy := y; yy < y+h; yy++ {
			row := c.Pix[yy*c.Stride:]
			for xx := x; xx < x+w; xx++ {
				o := xx * 4
				row[o] = col.B
				row[o+1] = col.G
				row[o+2] = col.R
				row[o+3] = 0xFF
			}
		}
	default:
		for yy := y; yy < y+h; yy++ {
			row := c.Pix[yy*c.Stride:]
			for xx := x; xx < x+w; xx++ {
				o := xx * 4
				row[o] = col.R
				row[o+1] = col.G
				row[o+2] = col.B
				row[o+3] = 0xFF
			}
		}
	}
}

// DrawRect strokes a rectangle with the given thickness (drawn inside the
// rectangle bounds).
func (c *Canvas) DrawRect(x, y, w, h, thickness int, col Color) {
	if w <= 0 || h <= 0 || thickness <= 0 {
		return
	}
	if thickness*2 >= h {
		c.FillRect(x, y, w, h, col)
		return
	}
	c.FillRect(x, y, w, thickness, col)
	c.FillRect(x, y+h-thickness, w, thickness, col)
	inner := h - 2*thickness
	c.FillRect(x, y+thickness, thickness, inner, col)
	c.FillRect(x+w-thickness, y+thickness, thickness, inner, col)
}

// DrawHLine draws a horizontal line segment.
func (c *Canvas) DrawHLine(x0, x1, y int, col Color) {
	if x1 < x0 {
		x0, x1 = x1, x0
	}
	c.FillRect(x0, y, x1-x0+1, 1, col)
}

// DrawVLine draws a vertical line segment.
func (c *Canvas) DrawVLine(x, y0, y1 int, col Color) {
	if y1 < y0 {
		y0, y1 = y1, y0
	}
	c.FillRect(x, y0, 1, y1-y0+1, col)
}

// DrawLine draws a Bresenham line.
func (c *Canvas) DrawLine(x0, y0, x1, y1 int, col Color) {
	dx := abs(x1 - x0)
	dy := -abs(y1 - y0)
	sx, sy := 1, 1
	if x0 > x1 {
		sx = -1
	}
	if y0 > y1 {
		sy = -1
	}
	err := dx + dy
	for {
		c.SetPixel(x0, y0, col)
		if x0 == x1 && y0 == y1 {
			return
		}
		e2 := 2 * err
		if e2 >= dy {
			err += dy
			x0 += sx
		}
		if e2 <= dx {
			err += dx
			y0 += sy
		}
	}
}

// DrawThickLine draws a line of the given pixel thickness (1..8).
func (c *Canvas) DrawThickLine(x0, y0, x1, y1, thickness int, col Color) {
	if thickness <= 1 {
		c.DrawLine(x0, y0, x1, y1, col)
		return
	}
	half := thickness / 2
	dx := abs(x1 - x0)
	dy := abs(y1 - y0)
	if dx >= dy {
		for d := -half; d <= half; d++ {
			c.DrawLine(x0, y0+d, x1, y1+d, col)
		}
	} else {
		for d := -half; d <= half; d++ {
			c.DrawLine(x0+d, y0, x1+d, y1, col)
		}
	}
}

// DrawPolyline draws connected line segments through pts.
func (c *Canvas) DrawPolyline(pts []Point, thickness int, col Color) {
	if len(pts) < 2 || col.A == 0 {
		return
	}
	for i := 0; i < len(pts)-1; i++ {
		c.DrawThickLine(pts[i].X, pts[i].Y, pts[i+1].X, pts[i+1].Y, thickness, col)
	}
}

// FillCircle fills a disc.
func (c *Canvas) FillCircle(cx, cy, r int, col Color) {
	if r <= 0 {
		return
	}
	r2 := r * r
	for dy := -r; dy <= r; dy++ {
		dx := int(math.Sqrt(float64(r2 - dy*dy)))
		c.FillRect(cx-dx, cy+dy, 2*dx+1, 1, col)
	}
}

// DrawCircle strokes a circle (midpoint algorithm).
func (c *Canvas) DrawCircle(cx, cy, r int, col Color) {
	if r <= 0 {
		return
	}
	x, y := r, 0
	err := 1 - r
	for x >= y {
		c.SetPixel(cx+x, cy+y, col)
		c.SetPixel(cx+y, cy+x, col)
		c.SetPixel(cx-y, cy+x, col)
		c.SetPixel(cx-x, cy+y, col)
		c.SetPixel(cx-x, cy-y, col)
		c.SetPixel(cx-y, cy-x, col)
		c.SetPixel(cx+y, cy-x, col)
		c.SetPixel(cx+x, cy-y, col)
		y++
		if err < 0 {
			err += 2*y + 1
		} else {
			x--
			err += 2*(y-x) + 1
		}
	}
}

// FillRoundRect fills a rounded rectangle (r is clamped to half the short side).
func (c *Canvas) FillRoundRect(rc Rect, r int, col Color) {
	if rc.Empty() || col.A == 0 {
		return
	}
	if r <= 0 {
		c.FillRect(rc.X, rc.Y, rc.W, rc.H, col)
		return
	}
	if max := rc.H / 2; r > max {
		r = max
	}
	if max := rc.W / 2; r > max {
		r = max
	}
	for yy := 0; yy < rc.H; yy++ {
		inset := 0
		switch {
		case yy < r:
			dy := float64(r - 1 - yy)
			inset = r - int(math.Sqrt(float64(r*r)-dy*dy)+0.5)
		case yy >= rc.H-r:
			dy := float64(yy - (rc.H - r))
			inset = r - int(math.Sqrt(float64(r*r)-dy*dy)+0.5)
		}
		if inset < 0 {
			inset = 0
		}
		c.FillRect(rc.X+inset, rc.Y+yy, rc.W-2*inset, 1, col)
	}
}

// DrawRoundRect strokes a rounded rectangle with the given thickness.
func (c *Canvas) DrawRoundRect(rc Rect, r, thickness int, col Color) {
	if rc.Empty() || thickness <= 0 || col.A == 0 {
		return
	}
	if r <= 0 {
		c.DrawRect(rc.X, rc.Y, rc.W, rc.H, thickness, col)
		return
	}
	if max := rc.H / 2; r > max {
		r = max
	}
	if max := rc.W / 2; r > max {
		r = max
	}
	x0, y0 := rc.X, rc.Y
	x1, y1 := rc.X+rc.W-1, rc.Y+rc.H-1
	// Straight edges.
	c.FillRect(x0+r, y0, rc.W-2*r, thickness, col)
	c.FillRect(x0+r, y1-thickness+1, rc.W-2*r, thickness, col)
	c.FillRect(x0, y0+r, thickness, rc.H-2*r, col)
	c.FillRect(x1-thickness+1, y0+r, thickness, rc.H-2*r, col)
	// Corner arcs, sampled densely enough to look continuous. Each corner needs
	// its own sign pair: the arc centre sits r pixels inside the corner.
	step := 1.0 / float64(maxInt(r, 1))
	corners := [4]struct {
		cx, cy int
		sx, sy int
	}{
		{x0 + r, y0 + r, -1, -1},
		{x1 - r, y0 + r, +1, -1},
		{x1 - r, y1 - r, +1, +1},
		{x0 + r, y1 - r, -1, +1},
	}
	for _, cc := range corners {
		for a := 0.0; a <= math.Pi/2+step; a += step {
			dx := int(float64(r)*math.Cos(a) + 0.5)
			dy := int(float64(r)*math.Sin(a) + 0.5)
			px := cc.cx + cc.sx*dx
			py := cc.cy + cc.sy*dy
			for t := 0; t < thickness; t++ {
				c.SetPixel(px+cc.sx*t, py, col)
				c.SetPixel(px, py+cc.sy*t, col)
			}
		}
	}
}

// FillVerticalGradient fills a rectangle by interpolating top..bottom by row.
func (c *Canvas) FillVerticalGradient(rc Rect, top, bottom Color) {
	if rc.Empty() {
		return
	}
	for yy := 0; yy < rc.H; yy++ {
		t := float64(yy) / float64(maxInt(rc.H-1, 1))
		col := Color{
			R: lerp8(top.R, bottom.R, t),
			G: lerp8(top.G, bottom.G, t),
			B: lerp8(top.B, bottom.B, t),
			A: 255,
		}
		c.FillRect(rc.X, rc.Y+yy, rc.W, 1, col)
	}
}

func lerp8(a, b uint8, t float64) uint8 {
	v := float64(a) + (float64(b)-float64(a))*t
	if v < 0 {
		v = 0
	}
	if v > 255 {
		v = 255
	}
	return uint8(v + 0.5)
}

func abs(v int) int {
	if v < 0 {
		return -v
	}
	return v
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
