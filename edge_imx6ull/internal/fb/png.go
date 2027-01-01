package fb

import (
	"fmt"
	"image"
	"image/color"
	"image/png"
	"os"
)

// ToRGBA converts the canvas into a standard-library RGBA image (used by PNG
// preview export and by tests).
func (c *Canvas) ToRGBA() *image.RGBA {
	img := image.NewRGBA(image.Rect(0, 0, c.W, c.H))
	// 32 bpp formats can be copied straight across with a channel swizzle.
	swapRB := c.Format == BGRA8888
	for yy := 0; yy < c.H; yy++ {
		src := c.Pix[yy*c.Stride:]
		dst := img.Pix[yy*img.Stride:]
		switch c.Format {
		case RGB565:
			for xx := 0; xx < c.W; xx++ {
				v := uint16(src[xx*2]) | uint16(src[xx*2+1])<<8
				r := uint8((v >> 11) & 0x1F)
				g := uint8((v >> 5) & 0x3F)
				b := uint8(v & 0x1F)
				o := xx * 4
				dst[o] = r<<3 | r>>2
				dst[o+1] = g<<2 | g>>4
				dst[o+2] = b<<3 | b>>2
				dst[o+3] = 0xFF
			}
		default:
			for xx := 0; xx < c.W; xx++ {
				o := xx * 4
				if swapRB {
					dst[o] = src[o+2]
					dst[o+1] = src[o+1]
					dst[o+2] = src[o]
				} else {
					dst[o] = src[o]
					dst[o+1] = src[o+1]
					dst[o+2] = src[o+2]
				}
				dst[o+3] = 0xFF
			}
		}
	}
	return img
}

// RenderPNG writes the canvas to path as a PNG (PC acceptance preview path; the
// board itself never needs this, but it keeps the draw code identical).
func RenderPNG(c *Canvas, path string) error {
	if c == nil {
		return fmt.Errorf("fb: nil canvas")
	}
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	encErr := png.Encode(f, c.ToRGBA())
	closeErr := f.Close()
	if encErr != nil {
		return encErr
	}
	if closeErr != nil {
		return closeErr
	}
	return nil
}

// RenderPNGToImage encodes the canvas to a PNG decoder-friendly image (test helper).
func RenderPNGToImage(c *Canvas) image.Image { return c.ToRGBA() }

// PixelAtColor is a test convenience returning the canvas pixel as a stdlib colour.
func (c *Canvas) PixelAtColor(x, y int) color.Color {
	px := c.GetPixel(x, y)
	return color.RGBA{R: px.R, G: px.G, B: px.B, A: 255}
}
