//go:build linux

package fb

import (
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"strconv"
	"strings"
	"syscall"
	"unsafe"
)

// fbioGetVScreenInfo is FBIOGET_VSCREENINFO from <linux/fb.h> (0x4600).
const fbioGetVScreenInfo = 0x4600

// DeviceFB owns an mmap'ed Linux framebuffer (/dev/fb0 on the i.MX6ULL).
//
// The canvas wraps the mapping directly (zero copy): drawing primitives write
// straight into scanout memory.  Geometry is discovered from
// FBIOGET_VSCREENINFO first and from /sys/class/graphics/fbN/* as a fallback,
// because the 4.1.15 vendor kernel exposes virtual_size/bits_per_pixel but not
// always "stride".
type DeviceFB struct {
	Path   string
	W, H   int
	Stride int
	BPP    int
	Format Format
	Canvas *Canvas

	file       *os.File
	mem        []byte
	lineLength int
}

// OpenDeviceFB opens and maps a Linux framebuffer.
func OpenDeviceFB(path string) (*DeviceFB, error) {
	if path == "" {
		path = "/dev/fb0"
	}
	f, err := os.OpenFile(path, os.O_RDWR, 0)
	if err != nil {
		return nil, fmt.Errorf("fb: open %s: %w", path, err)
	}
	d := &DeviceFB{Path: path, file: f}
	if err := d.discover(); err != nil {
		_ = f.Close()
		return nil, err
	}
	size := d.Stride * d.H
	mem, err := syscall.Mmap(int(f.Fd()), 0, size,
		syscall.PROT_READ|syscall.PROT_WRITE, syscall.MAP_SHARED)
	if err != nil {
		_ = f.Close()
		return nil, fmt.Errorf("fb: mmap %s (%d bytes): %w", path, size, err)
	}
	d.mem = mem
	d.Canvas = NewCanvasFromPix(mem, d.W, d.H, d.Stride, d.Format)
	return d, nil
}

// discover fills geometry from ioctl + sysfs.
func (d *DeviceFB) discover() error {
	w, h, bpp, stride := 0, 0, 0, 0

	// 1) FBIOGET_VSCREENINFO. The leading fields of struct fb_var_screeninfo are
	//    plain __u32 in kernel order, so offset-based parsing is stable on both
	//    32-bit ARM and 64-bit hosts.
	var vi [160]byte
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, d.file.Fd(),
		uintptr(fbioGetVScreenInfo), uintptr(unsafe.Pointer(&vi[0])))
	if errno == 0 {
		w = int(binary.LittleEndian.Uint32(vi[0:4]))
		h = int(binary.LittleEndian.Uint32(vi[4:8]))
		bpp = int(binary.LittleEndian.Uint32(vi[24:28]))
	}

	// 2) sysfs fallback / cross-check.
	dir := "/sys/class/graphics/" + baseName(d.Path)
	if w <= 0 || h <= 0 {
		if vs, err := os.ReadFile(dir + "/virtual_size"); err == nil {
			parts := strings.Split(strings.TrimSpace(string(vs)), ",")
			if len(parts) == 2 {
				w, _ = strconv.Atoi(strings.TrimSpace(parts[0]))
				h, _ = strconv.Atoi(strings.TrimSpace(parts[1]))
			}
		}
	}
	if bpp <= 0 {
		if b, err := os.ReadFile(dir + "/bits_per_pixel"); err == nil {
			bpp, _ = strconv.Atoi(strings.TrimSpace(string(b)))
		}
	}
	if st, err := os.ReadFile(dir + "/stride"); err == nil {
		stride, _ = strconv.Atoi(strings.TrimSpace(string(st)))
	}

	// 3) Defaults for the ALPHA 7" panel (1024x600) if everything failed.
	if w <= 0 {
		w = 1024
	}
	if h <= 0 {
		h = 600
	}
	if bpp != 16 && bpp != 32 {
		bpp = 16
	}
	if stride <= 0 {
		stride = w * bpp / 8
	}
	if stride < w*bpp/8 {
		stride = w * bpp / 8
	}
	d.W, d.H, d.BPP, d.Stride = w, h, bpp, stride
	d.lineLength = stride
	if bpp == 16 {
		d.Format = RGB565
	} else {
		// i.MX6ULL LDB/EPDC scanout in 32 bpp is BGRX on little-endian ARM.
		d.Format = BGRA8888
	}
	return nil
}

func baseName(p string) string {
	if i := strings.LastIndexByte(p, '/'); i >= 0 {
		return p[i+1:]
	}
	return p
}

// Info returns a human-readable geometry summary for the boot log.
func (d *DeviceFB) Info() string {
	return fmt.Sprintf("%s %dx%d stride=%d bpp=%d format=%s",
		d.Path, d.W, d.H, d.Stride, d.BPP, d.Format)
}

// Flush is a no-op: the canvas is the scanout buffer itself. It exists so the
// render loop reads the same on the board and in preview mode.
func (d *DeviceFB) Flush() error { return nil }

// Close unmaps the framebuffer and closes the device.
func (d *DeviceFB) Close() error {
	var err error
	if d.mem != nil {
		if e := syscall.Munmap(d.mem); e != nil {
			err = e
		}
		d.mem = nil
		d.Canvas = nil
	}
	if d.file != nil {
		if e := d.file.Close(); e != nil && err == nil {
			err = e
		}
		d.file = nil
	}
	return err
}

// ErrUnsupported is defined for both build flavours so callers can test it.
var ErrUnsupported = errors.New("fb: framebuffer device not supported on this platform")

// IsSupported reports whether this build can drive a real framebuffer.
func IsSupported() bool { return true }
