package fb

import (
	"image/png"
	"os"
	"path/filepath"
	"testing"
)

func TestNewCanvasGeometry(t *testing.T) {
	c := NewCanvas(64, 32, RGB565)
	if c.Stride != 128 || len(c.Pix) != 128*32 {
		t.Fatalf("RGB565 geometry: stride=%d len=%d", c.Stride, len(c.Pix))
	}
	c32 := NewCanvas(10, 5, BGRA8888)
	if c32.Stride != 40 || len(c32.Pix) != 200 {
		t.Fatalf("BGRA geometry: stride=%d len=%d", c32.Stride, len(c32.Pix))
	}
	// Wrapping external storage keeps the caller's stride.
	buf := make([]byte, 130*32)
	w := NewCanvasFromPix(buf, 64, 32, 130, RGB565)
	if w.Stride != 130 {
		t.Fatalf("stride not preserved: %d", w.Stride)
	}
}

func TestFillRectClippingDoesNotPanic(t *testing.T) {
	c := NewCanvas(32, 24, RGB565)
	bg := HexRGB(0x000000)
	c.Clear(bg)
	red := HexRGB(0xFF0000)
	cases := []Rect{
		{-100, -100, 10, 10},
		{-5, -5, 30, 30},
		{20, 18, 100, 100},
		{31, 23, 1, 1},
		{0, 0, 1, 1000},
		{1000, 0, 1, 1},
		{5, 5, 0, 10},
		{5, 5, -4, -4},
	}
	for _, rc := range cases {
		c.FillRect(rc.X, rc.Y, rc.W, rc.H, red)
	}
	// The visible part of the clipped rectangles must be painted.
	if got := c.GetPixel(0, 0); got.R < 240 {
		t.Fatalf("clipped rect should paint (0,0), got %+v", got)
	}
	if got := c.GetPixel(31, 23); got.R < 240 {
		t.Fatalf("clipped rect should paint last pixel, got %+v", got)
	}
	// A point outside every clipped rectangle must stay background.
	if got := c.GetPixel(31, 0); got.R > 40 || got.G > 40 {
		t.Fatalf("unexpected paint at (31,0): %+v", got)
	}
}

func TestRGB565RoundTrip(t *testing.T) {
	c := NewCanvas(4, 4, RGB565)
	col := RGB(0x22, 0xD3, 0xEE)
	c.SetPixel(1, 1, col)
	got := c.GetPixel(1, 1)
	if absInt(int(got.R)-0x22) > 8 || absInt(int(got.G)-0xD3) > 8 || absInt(int(got.B)-0xEF) > 8 {
		t.Fatalf("RGB565 quantisation too far off: %+v", got)
	}
	// Little-endian storage: low byte first.
	o := 1*c.Stride + 1*2
	if c.Pix[o] == 0 && c.Pix[o+1] == 0 {
		t.Fatalf("pixel not written at offset %d", o)
	}
}

func TestBGRAStorageIsSwapped(t *testing.T) {
	c := NewCanvas(2, 2, BGRA8888)
	c.SetPixel(0, 0, RGB(10, 20, 30))
	o := 0
	if c.Pix[o] != 30 || c.Pix[o+1] != 20 || c.Pix[o+2] != 10 {
		t.Fatalf("BGRA order wrong: %v", c.Pix[:4])
	}
	img := c.ToRGBA()
	if got := img.RGBAAt(0, 0); got.R != 10 || got.G != 20 || got.B != 30 {
		t.Fatalf("ToRGBA swizzle wrong: %+v", got)
	}
}

func TestAlphaBlend(t *testing.T) {
	c := NewCanvas(4, 4, RGBA8888)
	c.Clear(RGB(0, 0, 0))
	c.SetPixel(0, 0, RGBA(255, 255, 255, 128))
	got := c.GetPixel(0, 0)
	if got.R < 120 || got.R > 136 {
		t.Fatalf("half alpha white over black = %d, want ~128", got.R)
	}
	// Fully transparent must be a no-op.
	c.SetPixel(0, 0, RGBA(0, 0, 0, 0))
	if c.GetPixel(0, 0).R != got.R {
		t.Fatalf("alpha=0 wrote a pixel")
	}
}

func TestPrimitivesNeverPanicOnHugeCoordinates(t *testing.T) {
	c := NewCanvas(64, 48, RGB565)
	col := HexRGB(0x22D3EE)
	c.DrawRect(-500, -500, 20000, 3, 2, col)
	c.DrawLine(-1000, -1000, 5000, 5000, col)
	c.DrawThickLine(0, 0, 63, 47, 5, col)
	c.DrawPolyline([]Point{{-5, -5}, {30, 100}, {200, 10}}, 2, col)
	c.FillCircle(-30, -30, 50, col)
	c.DrawCircle(200, 200, 30, col)
	c.FillRoundRect(Rect{-10, -10, 200, 100}, 12, col)
	c.DrawRoundRect(Rect{-10, -10, 200, 100}, 12, 2, col)
	c.FillVerticalGradient(Rect{150, 0, 100, 100}, col, HexRGB(0))
	if got := c.GetPixel(32, 24); got.A != 255 {
		t.Fatalf("canvas pixel alpha invalid: %+v", got)
	}
}

func TestFillRoundRectHasRoundedCorners(t *testing.T) {
	c := NewCanvas(40, 40, RGBA8888)
	c.Clear(RGB(0, 0, 0))
	c.FillRoundRect(Rect{5, 5, 30, 30}, 10, RGB(255, 255, 255))
	if c.GetPixel(5, 5).R > 10 {
		t.Fatalf("corner (~5,5) should stay background")
	}
	if c.GetPixel(20, 20).R < 240 {
		t.Fatalf("centre should be filled")
	}
	if c.GetPixel(5, 20).R < 240 {
		t.Fatalf("straight edge should be filled")
	}
}

func TestTextRenderingProducesInk(t *testing.T) {
	c := NewCanvas(300, 60, RGB565)
	c.Clear(RGB(0, 0, 0))
	text := "节点 A 批准 v12"
	w := c.DrawText(4, 4, text, FontSmall, RGB(255, 255, 255))
	if w != TextWidth(text, FontSmall) || w <= 0 {
		t.Fatalf("DrawText advance=%d TextWidth=%d", w, TextWidth(text, FontSmall))
	}
	ink := 0
	for y := 0; y < 60; y++ {
		for x := 0; x < 300; x++ {
			if c.GetPixel(x, y).R > 100 {
				ink++
			}
		}
	}
	if ink < 30 {
		t.Fatalf("glyphs drew only %d ink pixels", ink)
	}
	// Every UI rune must be present in the generated table.
	for _, r := range "节点审批回滚安全内核报警离线缓存" {
		if !HasGlyph(r, FontSmall) {
			t.Fatalf("missing glyph %q in small bucket", r)
		}
		if !HasGlyph(r, FontLarge) {
			t.Fatalf("missing glyph %q in large bucket", r)
		}
	}
	if !HasGlyph('A', FontSmall) || Advance('A', FontSmall) != 8 {
		t.Fatalf("ASCII advance must be 8 px at FontSmall")
	}
	if Advance('节', FontLarge) != 24 {
		t.Fatalf("CJK advance must be 24 px at FontLarge")
	}
}

func TestDrawTextClippedAddsEllipsis(t *testing.T) {
	c := NewCanvas(200, 40, RGB565)
	long := "当倾角超过十五度持续半秒舵机回中并红灯报警"
	w := c.DrawTextClipped(0, 0, 80, long, FontSmall, RGB(255, 255, 255))
	if w > 80 {
		t.Fatalf("clipped text width %d exceeds budget 80", w)
	}
	if w < 40 {
		t.Fatalf("clipped text drew almost nothing (%d)", w)
	}
}

func TestWrapTextRespectsWidth(t *testing.T) {
	text := "当 MPU6050 倾角超过 15.0 度并持续 500 ms 时，将舵机回中并点亮红灯"
	lines := WrapText(text, FontLarge, 400)
	if len(lines) < 2 {
		t.Fatalf("expected wrapping, got %d line(s)", len(lines))
	}
	for _, ln := range lines {
		if w := TextWidth(ln, FontLarge); w > 400 {
			t.Fatalf("line %q width %d > 400", ln, w)
		}
	}
	if joined := joinLines(lines); len([]rune(joined)) != len([]rune(text)) {
		t.Fatalf("wrapping lost characters: %d != %d", len([]rune(joined)), len([]rune(text)))
	}
	// Explicit newlines are preserved.
	if got := WrapText("a\nb", FontSmall, 500); len(got) != 2 {
		t.Fatalf("explicit newline not preserved: %v", got)
	}
}

func joinLines(lines []string) string {
	out := ""
	for _, l := range lines {
		out += l
	}
	return out
}

func TestRenderPNG(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "frame.png")
	c := NewCanvas(120, 80, RGB565)
	c.Clear(HexRGB(0x182230))
	c.FillRect(10, 10, 40, 20, HexRGB(0x22D3EE))
	c.DrawText(10, 40, "测试", FontSmall, RGB(255, 255, 255))
	if err := RenderPNG(c, path); err != nil {
		t.Fatalf("RenderPNG: %v", err)
	}
	st, err := os.Stat(path)
	if err != nil || st.Size() == 0 {
		t.Fatalf("png not written: %v", err)
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	img, err := png.Decode(f)
	if err != nil {
		t.Fatalf("decode png: %v", err)
	}
	if img.Bounds().Dx() != 120 || img.Bounds().Dy() != 80 {
		t.Fatalf("wrong png size %v", img.Bounds())
	}
	r, g, b, _ := img.At(20, 20).RGBA()
	if r>>8 < 20 || g>>8 < 180 || b>>8 < 200 {
		t.Fatalf("filled rect colour wrong in png: %d,%d,%d", r>>8, g>>8, b>>8)
	}
}

func TestRenderPNGNilCanvas(t *testing.T) {
	if err := RenderPNG(nil, filepath.Join(t.TempDir(), "x.png")); err == nil {
		t.Fatalf("nil canvas should fail")
	}
}

func TestFormats(t *testing.T) {
	if RGB565.BytesPerPixel() != 2 || BGRA8888.BytesPerPixel() != 4 {
		t.Fatalf("bytes per pixel wrong")
	}
	if RGB565.String() != "RGB565" || BGRA8888.String() != "BGRA8888" || RGBA8888.String() != "RGBA8888" {
		t.Fatalf("format names wrong")
	}
}

func absInt(v int) int {
	if v < 0 {
		return -v
	}
	return v
}
