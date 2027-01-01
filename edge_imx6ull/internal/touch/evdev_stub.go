//go:build !linux

package touch

import (
	"context"
	"errors"
	"fmt"
)

// ErrUnsupported is returned when evdev is opened on a non-Linux host. The PC
// preview never touches a touch panel; only the pure mapping/tap logic runs.
var ErrUnsupported = errors.New("touch: evdev 仅在 Linux/ARM 真机上可用，PC 预览模式不读取触摸屏")

// ErrNoTouchDevice is the Linux-equivalent error, kept for API parity.
var ErrNoTouchDevice = ErrUnsupported

// Device is a compile-time placeholder for non-Linux builds.
type Device struct {
	Path      string
	Name      string
	EventSize int
}

// Close is a no-op placeholder.
func (d *Device) Close() error { return nil }

// ScanTouchDevice always fails off Linux.
func ScanTouchDevice(paths []string) (*Device, error) {
	return nil, fmt.Errorf("%w (requested %v)", ErrUnsupported, paths)
}

// Reader is a compile-time placeholder for non-Linux builds.
type Reader struct {
	Dev   *Device
	Calib CalibConfig
	State *TouchState
	OnTap func(Tap)
}

// OpenReader always fails off Linux.
func OpenReader(path string, calib CalibConfig) (*Reader, error) {
	return nil, fmt.Errorf("%w (requested %q)", ErrUnsupported, path)
}

// Info describes the unsupported reader.
func (r *Reader) Info() string { return "evdev unavailable on this platform" }

// Close is a no-op placeholder.
func (r *Reader) Close() error { return nil }

// Loop returns ErrUnsupported immediately.
func (r *Reader) Loop(ctx context.Context) error { return ErrUnsupported }
