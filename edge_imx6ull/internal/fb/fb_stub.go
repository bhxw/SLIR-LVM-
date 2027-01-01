//go:build !linux

package fb

import (
	"errors"
	"fmt"
)

// ErrUnsupported is returned when a real framebuffer is requested on a host OS.
var ErrUnsupported = errors.New("fb: /dev/fb0 is only available on linux/arm; use -preview-out for PNG previews")

// DeviceFB is a compile-time placeholder so cmd/edge builds natively on Windows
// for the PNG preview mode. On non-Linux hosts it never wraps real hardware.
type DeviceFB struct {
	Path   string
	W, H   int
	Stride int
	BPP    int
	Format Format
	Canvas *Canvas
}

// OpenDeviceFB always fails off Linux: the preview path must not touch a device.
func OpenDeviceFB(path string) (*DeviceFB, error) {
	return nil, fmt.Errorf("%w (requested %q)", ErrUnsupported, path)
}

// OpenSimulatedFB is a convenience for non-Linux smoke tests: an in-memory
// framebuffer with the same geometry the ALPHA panel reports.
func OpenSimulatedFB(w, h int) (*DeviceFB, error) {
	if w <= 0 || h <= 0 {
		return nil, fmt.Errorf("fb: invalid simulated geometry %dx%d", w, h)
	}
	d := &DeviceFB{Path: "simulated", W: w, H: h, BPP: 16, Format: RGB565}
	d.Stride = w * 2
	d.Canvas = NewCanvas(w, h, d.Format)
	return d, nil
}

// Info returns a human-readable geometry summary.
func (d *DeviceFB) Info() string {
	return fmt.Sprintf("%s(simulated) %dx%d stride=%d bpp=%d format=%s",
		d.Path, d.W, d.H, d.Stride, d.BPP, d.Format)
}

// Flush is a no-op for the simulated device.
func (d *DeviceFB) Flush() error { return nil }

// Close releases the simulated canvas.
func (d *DeviceFB) Close() error {
	d.Canvas = nil
	return nil
}

// IsSupported reports whether this build can drive a real framebuffer.
func IsSupported() bool { return false }
