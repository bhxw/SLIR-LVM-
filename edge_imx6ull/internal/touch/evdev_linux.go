//go:build linux

package touch

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strconv"
	"syscall"
	"time"
	"unsafe"
)

// ioctl request numbers from <linux/input.h>.
const (
	// eviocgbit0 is EVIOCGBIT(0, 8): the device's supported event type bits.
	eviocgbit0 = 0x80084520
	// eviocgname64 is EVIOCGNAME(64): the device name string.
	eviocgname64 = 0x80404506
)

// ErrNoTouchDevice means no /dev/input/eventN exposes EV_ABS.
var ErrNoTouchDevice = errors.New("touch: 未找到支持 EV_ABS 的输入设备（检查触摸屏驱动/接线）")

// Device is an opened evdev node.
type Device struct {
	Path      string
	Name      string
	EventSize int
	file      *os.File
}

// Close releases the evdev file.
func (d *Device) Close() error {
	if d.file == nil {
		return nil
	}
	err := d.file.Close()
	d.file = nil
	return err
}

// openEvent opens one /dev/input/eventN and checks it can report absolute axes.
func openEvent(path string) (*Device, error) {
	f, err := os.OpenFile(path, os.O_RDONLY, 0)
	if err != nil {
		return nil, err
	}
	var bits [8]byte
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, f.Fd(),
		uintptr(eviocgbit0), uintptr(unsafe.Pointer(&bits[0])))
	if errno != 0 {
		_ = f.Close()
		return nil, errno
	}
	if bits[EvAbs/8]&(1<<(EvAbs%8)) == 0 {
		_ = f.Close()
		return nil, errNotAbsDevice
	}
	name := make([]byte, 64)
	_, _, _ = syscall.Syscall(syscall.SYS_IOCTL, f.Fd(),
		uintptr(eviocgname64), uintptr(unsafe.Pointer(&name[0])))
	dev := &Device{Path: path, Name: cString(name)}
	// 32-bit kernels (i.MX6ULL vendor 4.1.15) report 16-byte input_event; a
	// 64-bit host build sees 24-byte records.
	dev.EventSize = DetectEventSize(strconv.IntSize == 64)
	dev.file = f
	return dev, nil
}

var errNotAbsDevice = errors.New("touch: device has no EV_ABS axes")

func cString(b []byte) string {
	for i, c := range b {
		if c == 0 {
			return string(b[:i])
		}
	}
	return string(b)
}

// ScanTouchDevice probes /dev/input/event0..7 (or the explicit paths given) and
// returns the first node that exposes EV_ABS. i.MX6ULL ALPHA boards usually
// expose the goodix/ft5x06 touchscreen as event0 or event1.
func ScanTouchDevice(paths []string) (*Device, error) {
	if len(paths) == 0 {
		for i := 0; i < 8; i++ {
			paths = append(paths, fmt.Sprintf("/dev/input/event%d", i))
		}
	}
	var lastErr error = ErrNoTouchDevice
	for _, p := range paths {
		dev, err := openEvent(p)
		if err == nil {
			return dev, nil
		}
		if !errors.Is(err, errNotAbsDevice) && !errors.Is(err, os.ErrNotExist) {
			lastErr = err
		}
	}
	return nil, lastErr
}

// Reader streams taps from an evdev device.
type Reader struct {
	Dev      *Device
	Calib    CalibConfig
	State    *TouchState
	OnTap    func(Tap)
	ReadFreq time.Duration
}

// OpenReader opens path (or auto-scans when empty) and prepares tap decoding.
func OpenReader(path string, calib CalibConfig) (*Reader, error) {
	calib = calib.Validate()
	var dev *Device
	var err error
	if path != "" {
		dev, err = openEvent(path)
	} else {
		dev, err = ScanTouchDevice(nil)
	}
	if err != nil {
		return nil, err
	}
	return &Reader{Dev: dev, Calib: calib, State: NewTouchState(calib)}, nil
}

// Info returns a one-line description for the boot log.
func (r *Reader) Info() string {
	return fmt.Sprintf("%s (%q) input_event=%dB calib=%d..%d/%d..%d",
		r.Dev.Path, r.Dev.Name, r.Dev.EventSize,
		r.Calib.MinX, r.Calib.MaxX, r.Calib.MinY, r.Calib.MaxY)
}

// Close releases the device.
func (r *Reader) Close() error { return r.Dev.Close() }

// Loop reads events until ctx is cancelled, invoking OnTap on completed taps.
// Reads use a 200 ms deadline so cancellation is observed promptly.
func (r *Reader) Loop(ctx context.Context) error {
	size := r.Dev.EventSize
	buf := make([]byte, size*64)
	for {
		select {
		case <-ctx.Done():
			return nil
		default:
		}
		_ = r.Dev.file.SetReadDeadline(time.Now().Add(200 * time.Millisecond))
		n, err := r.Dev.file.Read(buf)
		if err != nil {
			var terr interface{ Timeout() bool }
			if errors.As(err, &terr) && terr.Timeout() {
				continue
			}
			if errors.Is(err, os.ErrDeadlineExceeded) {
				continue
			}
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		now := time.Now()
		for off := 0; off+size <= n; off += size {
			ev, perr := ParseEvent(buf[off:off+size], size)
			if perr != nil {
				continue
			}
			if tap, ok := r.State.Feed(ev, now); ok && r.OnTap != nil {
				r.OnTap(tap)
			}
		}
	}
}
