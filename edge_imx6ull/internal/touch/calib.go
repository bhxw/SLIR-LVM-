package touch

import (
	"encoding/json"
	"errors"
	"os"
	"time"
)

// CalibConfig maps raw panel ADC coordinates onto screen pixels.
//
// The ALPHA 7" panel reports 0..1023 / 0..599 but vendor kernels differ, so the
// calibration is loaded from touch_calib.json on the board (and falls back to
// the defaults below when the file is absent).
type CalibConfig struct {
	MinX    int32 `json:"min_x"`
	MaxX    int32 `json:"max_x"`
	MinY    int32 `json:"min_y"`
	MaxY    int32 `json:"max_y"`
	InvertX bool  `json:"invert_x"`
	InvertY bool  `json:"invert_y"`
	SwapXY  bool  `json:"swap_xy"`
	ScreenW int   `json:"screen_w"`
	ScreenH int   `json:"screen_h"`
}

// DefaultCalib is the factory calibration described in the deployment notes.
func DefaultCalib() CalibConfig {
	return CalibConfig{
		MinX: 0, MaxX: 1023,
		MinY: 0, MaxY: 599,
		ScreenW: 1024, ScreenH: 600,
	}
}

// WithScreen overrides the target resolution.
func (c CalibConfig) WithScreen(w, h int) CalibConfig {
	if w > 0 {
		c.ScreenW = w
	}
	if h > 0 {
		c.ScreenH = h
	}
	return c
}

// Validate normalises a calibration to something usable.
func (c CalibConfig) Validate() CalibConfig {
	if c.ScreenW <= 0 {
		c.ScreenW = 1024
	}
	if c.ScreenH <= 0 {
		c.ScreenH = 600
	}
	if c.MaxX <= c.MinX {
		c.MinX, c.MaxX = 0, 1023
	}
	if c.MaxY <= c.MinY {
		c.MinY, c.MaxY = 0, 599
	}
	return c
}

// LoadCalib reads touch_calib.json, returning DefaultCalib when it does not
// exist (a missing file must not stop the HMI from booting).
func LoadCalib(path string) (CalibConfig, error) {
	if path == "" {
		return DefaultCalib(), nil
	}
	b, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return DefaultCalib(), nil
		}
		return DefaultCalib(), err
	}
	cfg := DefaultCalib()
	if err := json.Unmarshal(b, &cfg); err != nil {
		return DefaultCalib(), err
	}
	return cfg.Validate(), nil
}

// SaveCalib writes the calibration as JSON (used by the calibration helper).
func SaveCalib(path string, c CalibConfig) error {
	b, err := json.MarshalIndent(c.Validate(), "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, b, 0o644)
}

// MapToScreen converts raw touch coordinates to screen pixels, applying swap,
// inversion and clamping. Pure function: unit-tested on the PC.
func MapToScreen(rawX, rawY int32, cfg CalibConfig) (int, int) {
	cfg = cfg.Validate()
	// With SwapXY the panel's X axis drives the screen's Y axis, so the ranges
	// (and inversions) must move with them.
	if cfg.SwapXY {
		rawX, rawY = rawY, rawX
		cfg.MinX, cfg.MinY = cfg.MinY, cfg.MinX
		cfg.MaxX, cfg.MaxY = cfg.MaxY, cfg.MaxX
		cfg.InvertX, cfg.InvertY = cfg.InvertY, cfg.InvertX
	}
	return mapAxis(rawX, cfg.MinX, cfg.MaxX, cfg.ScreenW, cfg.InvertX),
		mapAxis(rawY, cfg.MinY, cfg.MaxY, cfg.ScreenH, cfg.InvertY)
}

func mapAxis(v, min, max int32, size int, invert bool) int {
	if size <= 0 {
		return 0
	}
	span := float64(max - min)
	if span <= 0 {
		span = 1
	}
	t := float64(v-min) / span
	if invert {
		t = 1 - t
	}
	if t < 0 {
		t = 0
	}
	if t > 1 {
		t = 1
	}
	px := int(t*float64(size-1) + 0.5)
	if px >= size {
		px = size - 1
	}
	if px < 0 {
		px = 0
	}
	return px
}

// Tap is a completed press/release cycle mapped to screen pixels.
type Tap struct {
	X, Y     int
	RawX     int32
	RawY     int32
	At       time.Time
	Duration time.Duration
}

// TapDetector turns a raw evdev press/release stream into debounced taps.
//
// Guards: a tap must last <= MaxDuration, move no more than SlopRaw raw units,
// and two taps must be at least Debounce apart. This kills the classic cheap
// resistive panel chatter (double triggers on one press).
type TapDetector struct {
	Calib       CalibConfig
	Debounce    time.Duration
	SlopRaw     int32
	MaxDuration time.Duration

	pressed bool
	startAt time.Time
	startX  int32
	startY  int32
	lastTap time.Time
}

// NewTapDetector builds a detector with sensible defaults (200 ms debounce).
func NewTapDetector(calib CalibConfig) *TapDetector {
	return &TapDetector{
		Calib:       calib.Validate(),
		Debounce:    200 * time.Millisecond,
		SlopRaw:     40,
		MaxDuration: 1500 * time.Millisecond,
	}
}

// Press records the start of a touch.
func (d *TapDetector) Press(rawX, rawY int32, now time.Time) {
	if d.pressed {
		// Some panels only report ABS_MT moves; keep the original anchor.
		return
	}
	d.pressed = true
	d.startAt = now
	d.startX = rawX
	d.startY = rawY
}

// Release finishes a touch and reports whether it counts as a tap.
func (d *TapDetector) Release(rawX, rawY int32, now time.Time) (Tap, bool) {
	if !d.pressed {
		return Tap{}, false
	}
	d.pressed = false
	dur := now.Sub(d.startAt)
	if dur > d.MaxDuration {
		return Tap{}, false
	}
	dx := rawX - d.startX
	dy := rawY - d.startY
	if dx < 0 {
		dx = -dx
	}
	if dy < 0 {
		dy = -dy
	}
	if dx > d.SlopRaw || dy > d.SlopRaw {
		return Tap{}, false // drag, not a tap
	}
	if !d.lastTap.IsZero() && now.Sub(d.lastTap) < d.Debounce {
		return Tap{}, false
	}
	d.lastTap = now
	x, y := MapToScreen(rawX, rawY, d.Calib)
	return Tap{X: x, Y: y, RawX: rawX, RawY: rawY, At: now, Duration: dur}, true
}

// Pressed reports whether a finger is currently down (for visual feedback).
func (d *TapDetector) Pressed() bool { return d.pressed }
