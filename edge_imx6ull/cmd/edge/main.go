// Command edge is the i.MX6ULL (ATK ALPHA, kernel 4.1.15, 512 MB) edge terminal:
// a pure-Go, CGO-free static binary that drives /dev/fb0 and an evdev
// touchscreen, polls the cloud orchestration service and renders a 1024x600
// industrial HMI.
//
// Two run modes:
//
//	edge -server http://192.168.1.23:8000            # on the board: fb0 + touch
//	edge -preview-out ./out                          # on a PC: 4 acceptance PNGs
//
// The preview mode never opens a device, so the identical drawing code can be
// verified on the PC while the board is not wired up yet.
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"trustlogic/edge_imx6ull/internal/api"
	"trustlogic/edge_imx6ull/internal/fb"
	"trustlogic/edge_imx6ull/internal/touch"
	"trustlogic/edge_imx6ull/internal/ui"
)

// BuildVersion is stamped by the build script (-X main.BuildVersion=...).
var BuildVersion = "dev"

func envOr(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func main() {
	log.SetFlags(log.Ltime | log.Lmicroseconds)
	log.SetPrefix("[edge] ")

	server := flag.String("server", envOr("SERVER_URL", "http://127.0.0.1:8000"),
		"云端编排服务地址，也可用环境变量 SERVER_URL 指定（板端填 PC 局域网 IP:8000）")
	fbPath := flag.String("fb", "/dev/fb0", "framebuffer 设备路径")
	touchPath := flag.String("touch", envOr("TOUCH_DEV", ""), "evdev 触摸设备路径；留空则自动扫描 /dev/input/event0..7")
	calibPath := flag.String("calib", "touch_calib.json", "触摸校准 JSON 路径（缺失时用默认校准）")
	previewOut := flag.String("preview-out", "", "PC 预览模式：把 4 个页面渲染成 PNG 到该目录后退出")
	fps := flag.Int("fps", 10, "界面重绘频率（Hz）")
	poll := flag.Duration("poll", time.Second, "云端轮询周期")
	verbose := flag.Bool("v", false, "打印详细日志")
	showVer := flag.Bool("version", false, "打印版本并退出")
	flag.Parse()

	if *showVer {
		fmt.Printf("trustlogic-edge-imx6ull %s\n", BuildVersion)
		return
	}

	if *previewOut != "" {
		os.Exit(runPreview(*previewOut))
	}
	os.Exit(runDevice(*server, *fbPath, *touchPath, *calibPath, *fps, *poll, *verbose))
}

// runPreview renders the four acceptance pages and reports their sizes.
func runPreview(dir string) int {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		log.Printf("preview: mkdir %s: %v", dir, err)
		return 1
	}
	snap := ui.DemoState().Snapshot()
	files, err := ui.RenderPreview(dir, &snap)
	if err != nil {
		log.Printf("preview: %v", err)
		return 1
	}
	abs, _ := filepath.Abs(dir)
	fmt.Printf("preview mode: %d pages -> %s\n", len(files), abs)
	rc := 0
	for _, f := range files {
		fmt.Printf("  %-22s %4dx%-4d %7d bytes  %s\n", f.Name, f.W, f.H, f.Bytes, f.Path)
		if f.Bytes < 15*1024 {
			fmt.Printf("  WARN %s 小于 15KB，画面可能过于稀疏\n", f.Name)
			rc = 3
		}
	}
	return rc
}

// runDevice is the real board loop: framebuffer + poller + touch.
func runDevice(server, fbPath, touchPath, calibPath string, fps int, poll time.Duration, verbose bool) int {
	if fps <= 0 || fps > 60 {
		fps = 10
	}
	state := ui.NewAppState()
	state.Update(func(st *ui.AppState) { st.ServerURL = server })

	client := api.NewClient(server)
	poller := api.NewPoller(client, state, poll)

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	dev, err := fb.OpenDeviceFB(fbPath)
	if err != nil {
		log.Printf("framebuffer 打开失败：%v", err)
		log.Printf("提示：无硬件时请使用 -preview-out ./out 生成 PNG 预览")
		return 2
	}
	defer func() {
		if cerr := dev.Close(); cerr != nil {
			log.Printf("framebuffer close: %v", cerr)
		}
	}()
	log.Printf("framebuffer: %s", dev.Info())
	log.Printf("server=%s poll=%s fps=%d build=%s", server, poll, fps, BuildVersion)

	var page int32
	// Render loop.
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		ticker := time.NewTicker(time.Second / time.Duration(fps))
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				snap := state.Snapshot()
				ui.DrawFrame(dev.Canvas, ui.Page(atomic.LoadInt32(&page)), &snap)
				if err := dev.Flush(); err != nil && verbose {
					log.Printf("flush: %v", err)
				}
			}
		}
	}()

	// Cloud poller.
	go poller.Run(ctx)

	// Touch input (optional: a missing panel must not stop the display).
	calib, err := touch.LoadCalib(calibPath)
	if err != nil {
		log.Printf("触摸校准读取失败，使用默认值：%v", err)
	}
	calib = calib.WithScreen(ui.ScreenW, ui.ScreenH)
	reader, terr := touch.OpenReader(touchPath, calib)
	if terr != nil {
		log.Printf("触摸输入未启用：%v", terr)
	} else {
		log.Printf("touch: %s", reader.Info())
		reader.OnTap = func(t touch.Tap) {
			handleTap(t, &page, poller, state, verbose)
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := reader.Loop(ctx); err != nil {
				log.Printf("触摸读取退出：%v", err)
			}
		}()
		defer reader.Close()
	}

	<-ctx.Done()
	log.Printf("正在退出…")
	wg.Wait()
	return 0
}

// handleTap resolves a tap into an action and dispatches it.
func handleTap(t touch.Tap, page *int32, poller *api.Poller, state *ui.AppState, verbose bool) {
	cur := ui.Page(atomic.LoadInt32(page))
	act := ui.HitTest(int(cur), t.X, t.Y, state)
	if act.IsNone() {
		if verbose {
			log.Printf("tap (%d,%d) page=%d -> no button", t.X, t.Y, cur)
		}
		return
	}
	if act.Kind == ui.ActNav {
		atomic.StoreInt32(page, int32(act.Page))
		if verbose {
			log.Printf("tap -> nav page %d (%s)", act.Page, ui.Titles[act.Page])
		}
		return
	}
	intent, ok := toIntent(act, state)
	if !ok {
		return
	}
	if verbose {
		log.Printf("tap (%d,%d) page=%d -> %s", t.X, t.Y, cur, act.Kind)
	}
	ctx, cancel := context.WithTimeout(context.Background(), api.DefaultTimeout+2*time.Second)
	defer cancel()
	poller.Submit(ctx, intent)
}

// toIntent maps a UI action onto a backend intent, resolving the version id.
func toIntent(act ui.Action, state *ui.AppState) (api.Intent, bool) {
	snap := state.Snapshot()
	node := 1
	if act.Kind == ui.ActRollbackTo {
		if v, ok := findVersion(&snap, act.VersionID); ok && v.Node > 0 {
			node = v.Node
		}
	}
	switch act.Kind {
	case ui.ActApprove:
		if snap.PendingVersion == nil {
			state.SetResult("当前没有待审批版本")
			return api.Intent{}, false
		}
		return api.Intent{Kind: api.IntentApprove, VersionID: snap.PendingVersion.ID, Node: snap.PendingVersion.Node}, true
	case ui.ActReject:
		if snap.PendingVersion == nil {
			state.SetResult("当前没有待审批版本")
			return api.Intent{}, false
		}
		return api.Intent{Kind: api.IntentReject, VersionID: snap.PendingVersion.ID, Node: snap.PendingVersion.Node}, true
	case ui.ActObserve:
		return api.Intent{Kind: api.IntentObserve}, true
	case ui.ActRollbackPrev:
		return api.Intent{Kind: api.IntentRollbackPrev, Node: 1}, true
	case ui.ActRollbackTo:
		return api.Intent{Kind: api.IntentRollbackTo, VersionID: act.VersionID, Node: node}, true
	case ui.ActAttackTamper, ui.ActAttackReplay, ui.ActAttackLoop, ui.ActSensorLost:
		return api.Intent{Kind: api.IntentAttack, AttackKind: act.AttackKind(), Node: 1}, true
	}
	return api.Intent{}, false
}

func findVersion(snap *ui.StateData, id int) (ui.VersionInfo, bool) {
	for _, v := range snap.Versions {
		if v.ID == id {
			return v, true
		}
	}
	return ui.VersionInfo{}, false
}
