//go:build !linux

package touch

import "testing"

// TestDeviceStubFailsOffLinux locks in the platform contract: on a Windows PC
// the evdev reader must fail loudly instead of pretending to work, so the
// preview path can never block on a nonexistent /dev/input.
func TestDeviceStubFailsOffLinux(t *testing.T) {
	if _, err := ScanTouchDevice(nil); err == nil {
		t.Fatalf("ScanTouchDevice must fail on a non-Linux host")
	}
	if _, err := OpenReader("", DefaultCalib()); err == nil {
		t.Fatalf("OpenReader must fail on a non-Linux host")
	}
	r := &Reader{Calib: DefaultCalib()}
	if err := r.Loop(nil); err == nil {
		t.Fatalf("stub Loop must return an error")
	}
}
