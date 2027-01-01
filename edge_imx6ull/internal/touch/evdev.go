package touch

import (
	"encoding/binary"
	"fmt"
	"time"
)

// Linux input subsystem constants (from <linux/input-event-codes.h>).
const (
	// EvSyn is the EV_SYN event group.
	EvSyn = 0x00
	// EvKey is the EV_KEY event group (BTN_TOUCH lives here).
	EvKey = 0x01
	// EvAbs is the EV_ABS event group (touch coordinates).
	EvAbs = 0x03

	// AbsX / AbsY are single-touch axes.
	AbsX = 0x00
	AbsY = 0x01
	// AbsMTPositionX / AbsMTPositionY are multitouch protocol-B axes.
	AbsMTPositionX = 0x35
	AbsMTPositionY = 0x36

	// BtnTouch is the touch contact button code.
	BtnTouch = 0x14a

	// SynReport terminates one event packet.
	SynReport = 0x00
)

// Event is one decoded struct input_event.
//
// The kernel struct is timeval + u16 + u16 + i32, so it is 16 bytes on 32-bit
// ARM (i.MX6ULL, 2x long = 4 bytes) and 24 bytes on a 64-bit host. ParseEvent
// reads the payload relative to the end of the record, which works for both.
type Event struct {
	Type  uint16
	Code  uint16
	Value int32
	Sec   int32
	Usec  int32
}

// String renders an event for verbose logging.
func (e Event) String() string {
	return fmt.Sprintf("ev type=0x%02x code=0x%x value=%d", e.Type, e.Code, e.Value)
}

// ErrShortEvent means the buffer was smaller than one event record.
type ErrShortEvent struct{ Got, Want int }

func (e ErrShortEvent) Error() string {
	return fmt.Sprintf("touch: short input_event (%d < %d bytes)", e.Got, e.Want)
}

// ParseEvent decodes one struct input_event of the given record size (16 for
// 32-bit ARM, 24 for 64-bit, 32 for some MIPS). It is platform independent so
// the PC unit tests exercise exactly what the board runs.
func ParseEvent(buf []byte, size int) (Event, error) {
	if size < 8 {
		return Event{}, fmt.Errorf("touch: bad input_event size %d", size)
	}
	if len(buf) < size {
		return Event{}, ErrShortEvent{Got: len(buf), Want: size}
	}
	// The payload tail is fixed: type u16, code u16, value i32.
	tail := buf[size-8:]
	ev := Event{
		Type:  binary.LittleEndian.Uint16(tail[0:2]),
		Code:  binary.LittleEndian.Uint16(tail[2:4]),
		Value: int32(binary.LittleEndian.Uint32(tail[4:8])),
	}
	if size >= 16 {
		// timeval is two machine longs at the head; read them as 32-bit halves,
		// which is exact on 32-bit ARM and still monotonic on 64-bit hosts.
		ev.Sec = int32(binary.LittleEndian.Uint32(buf[0:4]))
		ev.Usec = int32(binary.LittleEndian.Uint32(buf[4:8]))
	}
	return ev, nil
}

// DetectEventSize guesses the input_event size for the running kernel word
// size. 32-bit kernels (the i.MX6ULL vendor kernel) use 16 bytes.
func DetectEventSize(is64Bit bool) int {
	if is64Bit {
		return 24
	}
	return 16
}

// TouchState accumulates an evdev packet stream into a tap detector. It is pure
// logic so it can be fed synthetic events in tests.
type TouchState struct {
	Detector *TapDetector

	x, y         int32
	haveX        bool
	haveY        bool
	touching     bool
	everBtnTouch bool
	pressTime    time.Time
	lastSyn      time.Time
}

// NewTouchState builds the accumulator for a calibration.
func NewTouchState(calib CalibConfig) *TouchState {
	return &TouchState{Detector: NewTapDetector(calib)}
}

// Feed applies one event at wall-clock time now and returns a completed tap.
func (t *TouchState) Feed(ev Event, now time.Time) (Tap, bool) {
	switch ev.Type {
	case EvAbs:
		switch ev.Code {
		case AbsX, AbsMTPositionX:
			t.x = ev.Value
			t.haveX = true
		case AbsY, AbsMTPositionY:
			t.y = ev.Value
			t.haveY = true
		}
	case EvKey:
		if ev.Code == BtnTouch {
			t.everBtnTouch = true
			if ev.Value != 0 {
				t.touching = true
				t.pressTime = now
				t.Detector.Press(t.x, t.y, now)
			} else {
				t.touching = false
				return t.Detector.Release(t.x, t.y, now)
			}
		}
	case EvSyn:
		if ev.Code != SynReport {
			return Tap{}, false
		}
		t.lastSyn = now
		// Fallback for resistive/MT panels that never report BTN_TOUCH: a
		// coordinate packet after idle counts as a press, released ~90 ms later
		// on the next packet (so a single tap still produces one clean click).
		if t.everBtnTouch || !t.haveX || !t.haveY {
			return Tap{}, false
		}
		if !t.Detector.Pressed() {
			t.pressTime = now
			t.Detector.Press(t.x, t.y, now)
			return Tap{}, false
		}
		if now.Sub(t.pressTime) >= 90*time.Millisecond {
			return t.Detector.Release(t.x, t.y, now)
		}
	}
	return Tap{}, false
}

// HasCoordinates reports whether a full (x, y) pair has been seen.
func (t *TouchState) HasCoordinates() bool { return t.haveX && t.haveY }

// Coordinates returns the last raw coordinate pair.
func (t *TouchState) Coordinates() (int32, int32) { return t.x, t.y }
