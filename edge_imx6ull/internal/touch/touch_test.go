package touch

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestMapToScreenDefaults(t *testing.T) {
	cfg := DefaultCalib()
	cases := []struct {
		rawX, rawY int32
		wantX      int
		wantY      int
	}{
		{0, 0, 0, 0},
		{1023, 599, 1023, 599},
		{511, 299, 511, 299},
		{512, 300, 512, 300},
	}
	for _, c := range cases {
		x, y := MapToScreen(c.rawX, c.rawY, cfg)
		if absInt(x-c.wantX) > 1 || absInt(y-c.wantY) > 1 {
			t.Fatalf("MapToScreen(%d,%d)=(%d,%d) want ~(%d,%d)",
				c.rawX, c.rawY, x, y, c.wantX, c.wantY)
		}
	}
}

func TestMapToScreenClampsOutOfRange(t *testing.T) {
	cfg := DefaultCalib()
	if x, _ := MapToScreen(-500, 0, cfg); x != 0 {
		t.Fatalf("negative raw x -> %d, want clamped 0", x)
	}
	if _, y := MapToScreen(0, 99999, cfg); y != 599 {
		t.Fatalf("oversized raw y -> %d, want clamped 599", y)
	}
}

func TestMapToScreenInvertAndSwap(t *testing.T) {
	cfg := DefaultCalib()
	cfg.InvertX = true
	if x, _ := MapToScreen(0, 0, cfg); x != 1023 {
		t.Fatalf("invert_x: %d, want 1023", x)
	}
	cfg = DefaultCalib()
	cfg.InvertY = true
	if _, y := MapToScreen(0, 0, cfg); y != 599 {
		t.Fatalf("invert_y: %d, want 599", y)
	}
	cfg = DefaultCalib()
	cfg.SwapXY = true
	// With swapped axes the panel's X drives the screen's Y axis; the ranges and
	// screen bounds move with it, so a 1023 raw X lands at the bottom edge.
	x, y := MapToScreen(1023, 0, cfg)
	if x > 1 || y < 590 {
		t.Fatalf("swap_xy: (%d,%d) want (~0,~599)", x, y)
	}
}

func TestMapToScreenCustomRange(t *testing.T) {
	cfg := DefaultCalib()
	cfg.MinX, cfg.MaxX = 100, 900
	cfg.MinY, cfg.MaxY = 50, 550
	if x, _ := MapToScreen(100, 50, cfg); x != 0 {
		t.Fatalf("range min -> %d, want 0", x)
	}
	if x, _ := MapToScreen(900, 550, cfg); x != 1023 {
		t.Fatalf("range max -> %d, want 1023", x)
	}
	x, y := MapToScreen(500, 300, cfg)
	if absInt(x-511) > 2 || absInt(y-299) > 2 {
		t.Fatalf("mid range -> (%d,%d)", x, y)
	}
	// Degenerate ranges must not divide by zero.
	bad := CalibConfig{MinX: 5, MaxX: 5, MinY: 7, MaxY: 7}
	// Validate() repairs unusable ranges back to the panel defaults.
	repaired := bad.Validate()
	if repaired.MaxX <= repaired.MinX || repaired.MaxY <= repaired.MinY {
		t.Fatalf("Validate did not repair degenerate ranges: %+v", repaired)
	}
	x, y = MapToScreen(5, 7, bad)
	if x < 0 || x >= 1024 || y < 0 || y >= 600 {
		t.Fatalf("degenerate range produced out-of-screen coords: (%d,%d)", x, y)
	}
}

func TestCalibPersistence(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "touch_calib.json")
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("test precondition")
	}
	// Missing file must fall back to defaults instead of failing the boot.
	cfg, err := LoadCalib(path)
	if err != nil {
		t.Fatalf("LoadCalib missing file: %v", err)
	}
	if cfg.MaxX != 1023 {
		t.Fatalf("default calib wrong: %+v", cfg)
	}
	cfg.MinX = 40
	cfg.MaxX = 990
	cfg.InvertY = true
	if err := SaveCalib(path, cfg); err != nil {
		t.Fatalf("SaveCalib: %v", err)
	}
	got, err := LoadCalib(path)
	if err != nil {
		t.Fatalf("LoadCalib: %v", err)
	}
	if got.MinX != 40 || got.MaxX != 990 || !got.InvertY {
		t.Fatalf("round trip lost calibration: %+v", got)
	}
	// Empty path is valid and returns defaults.
	if c, err := LoadCalib(""); err != nil || c.ScreenW != 1024 {
		t.Fatalf("empty calib path: %+v %v", c, err)
	}
}

func TestParseEvent16ByteARM(t *testing.T) {
	buf := make([]byte, 16)
	putU32(buf[0:], 1234)            // tv_sec
	putU32(buf[4:], 5678)            // tv_usec
	putU16(buf[8:], EvAbs)           // type
	putU16(buf[10:], AbsMTPositionX) // code
	putU32(buf[12:], 777)            // value
	ev, err := ParseEvent(buf, 16)
	if err != nil {
		t.Fatalf("ParseEvent16: %v", err)
	}
	if ev.Type != EvAbs || ev.Code != AbsMTPositionX || ev.Value != 777 || ev.Sec != 1234 || ev.Usec != 5678 {
		t.Fatalf("bad 16-byte decode: %+v", ev)
	}
}

func TestParseEvent24Byte64(t *testing.T) {
	buf := make([]byte, 24)
	putU32(buf[0:], 11)
	putU32(buf[4:], 22)
	putU32(buf[8:], 33)  // high half of a 64-bit tv_sec
	putU32(buf[12:], 44) // high half of tv_usec
	putU16(buf[16:], EvKey)
	putU16(buf[18:], BtnTouch)
	putU32(buf[20:], 1)
	ev, err := ParseEvent(buf, 24)
	if err != nil {
		t.Fatalf("ParseEvent24: %v", err)
	}
	if ev.Type != EvKey || ev.Code != BtnTouch || ev.Value != 1 {
		t.Fatalf("bad 24-byte decode: %+v", ev)
	}
	if ev.Sec != 11 || ev.Usec != 22 {
		t.Fatalf("timeval decode wrong: %+v", ev)
	}
}

func TestParseEventErrors(t *testing.T) {
	if _, err := ParseEvent(make([]byte, 4), 16); err == nil {
		t.Fatalf("short buffer should error")
	}
	if _, err := ParseEvent(make([]byte, 16), 4); err == nil {
		t.Fatalf("bad size should error")
	}
}

func TestDetectEventSize(t *testing.T) {
	if DetectEventSize(false) != 16 {
		t.Fatalf("32-bit ARM must use 16-byte input_event")
	}
	if DetectEventSize(true) != 24 {
		t.Fatalf("64-bit host must use 24-byte input_event")
	}
}

func TestTapDetectorClick(t *testing.T) {
	d := NewTapDetector(DefaultCalib())
	t0 := time.Now()
	d.Press(500, 300, t0)
	tap, ok := d.Release(500, 300, t0.Add(60*time.Millisecond))
	if !ok {
		t.Fatalf("clean press/release should be a tap")
	}
	if tap.RawX != 500 || tap.RawY != 300 {
		t.Fatalf("raw coords wrong: %+v", tap)
	}
	if absInt(tap.X-500) > 2 || absInt(tap.Y-300) > 2 {
		t.Fatalf("mapped coords wrong: %+v", tap)
	}
	if tap.Duration != 60*time.Millisecond {
		t.Fatalf("duration %v", tap.Duration)
	}
}

func TestTapDetectorDebounce(t *testing.T) {
	d := NewTapDetector(DefaultCalib())
	t0 := time.Now()
	d.Press(100, 100, t0)
	if _, ok := d.Release(100, 100, t0.Add(50*time.Millisecond)); !ok {
		t.Fatalf("first tap rejected")
	}
	// Second tap 100 ms later is inside the 200 ms debounce window.
	d.Press(100, 100, t0.Add(100*time.Millisecond))
	if _, ok := d.Release(100, 100, t0.Add(150*time.Millisecond)); ok {
		t.Fatalf("debounce did not suppress the chatter tap")
	}
	// After the window it works again.
	d.Press(100, 100, t0.Add(400*time.Millisecond))
	if _, ok := d.Release(100, 100, t0.Add(450*time.Millisecond)); !ok {
		t.Fatalf("tap after debounce window rejected")
	}
}

func TestTapDetectorRejectsDragAndLongPress(t *testing.T) {
	d := NewTapDetector(DefaultCalib())
	t0 := time.Now()
	d.Press(100, 100, t0)
	if _, ok := d.Release(400, 400, t0.Add(50*time.Millisecond)); ok {
		t.Fatalf("drag should not be a tap")
	}
	d.Press(100, 100, t0.Add(time.Second))
	if _, ok := d.Release(100, 100, t0.Add(4*time.Second)); ok {
		t.Fatalf("long press should not be a tap")
	}
	if d.Pressed() {
		t.Fatalf("detector should be released")
	}
	// Release without press is ignored.
	if _, ok := d.Release(1, 1, t0.Add(5*time.Second)); ok {
		t.Fatalf("stray release produced a tap")
	}
}

func TestTouchStateBtnTouchSequence(t *testing.T) {
	st := NewTouchState(DefaultCalib())
	t0 := time.Now()
	feed := func(ev Event, at time.Duration) (Tap, bool) {
		return st.Feed(ev, t0.Add(at))
	}
	feed(Event{Type: EvAbs, Code: AbsX, Value: 300}, 0)
	feed(Event{Type: EvAbs, Code: AbsY, Value: 200}, 0)
	feed(Event{Type: EvSyn, Code: SynReport}, 0)
	feed(Event{Type: EvKey, Code: BtnTouch, Value: 1}, 10*time.Millisecond)
	feed(Event{Type: EvSyn, Code: SynReport}, 10*time.Millisecond)
	if _, ok := feed(Event{Type: EvKey, Code: BtnTouch, Value: 0}, 80*time.Millisecond); !ok {
		t.Fatalf("BTN_TOUCH release should emit a tap")
	}
	if st.Detector.Pressed() {
		t.Fatalf("state should be released")
	}
}

func TestTouchStateMultitouchFallback(t *testing.T) {
	st := NewTouchState(DefaultCalib())
	t0 := time.Now()
	// A panel that only reports ABS_MT coordinates: press on first packet,
	// release on a later packet.
	st.Feed(Event{Type: EvAbs, Code: AbsMTPositionX, Value: 100}, t0)
	st.Feed(Event{Type: EvAbs, Code: AbsMTPositionY, Value: 100}, t0)
	if _, ok := st.Feed(Event{Type: EvSyn, Code: SynReport}, t0); ok {
		t.Fatalf("first packet should only press")
	}
	if !st.Detector.Pressed() {
		t.Fatalf("fallback did not press")
	}
	tap, ok := st.Feed(Event{Type: EvSyn, Code: SynReport}, t0.Add(120*time.Millisecond))
	if !ok {
		t.Fatalf("fallback should release after 90 ms")
	}
	if tap.RawX != 100 || tap.RawY != 100 {
		t.Fatalf("fallback raw coords wrong: %+v", tap)
	}
}

func absInt(v int) int {
	if v < 0 {
		return -v
	}
	return v
}

func putU16(b []byte, v uint16) { b[0] = byte(v); b[1] = byte(v >> 8) }

func putU32(b []byte, v uint32) {
	b[0] = byte(v)
	b[1] = byte(v >> 8)
	b[2] = byte(v >> 16)
	b[3] = byte(v >> 24)
}
