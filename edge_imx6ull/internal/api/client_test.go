package api

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"trustlogic/edge_imx6ull/internal/ui"
)

const telemetryJSON = `{
  "ts": 1700000000.0,
  "mode": "simulated",
  "nodes": {
    "1": {"node":1,"online":true,"state":1,"state_name":"RUN","active_seq":42,"confirmed_seq":42,
          "max_seq":43,"uptime_ms":90000,"mpu_pitch_cdeg":620,"mpu_roll_cdeg":-120,
          "vm_fault_cnt":1,"safety_reject_cnt":3,"rollback_cnt":1,"active_confirmed":true},
    "2": {"node":2,"online":false,"state":3,"state_name":"SAFE_HOLD","active_seq":41,"confirmed_seq":41,
          "mpu_pitch_cdeg":600,"mpu_roll_cdeg":100}
  },
  "history": []
}`

const versionsJSON = `{
  "versions": [
    {"id":12,"node":1,"monotonic_seq":43,"status":"pending","level":"L3","provider":"deepseek",
     "instruction":"当倾角超过 15.0 度并持续 500 ms 时，将舵机回中并点亮红灯","instruction_summary":"当倾角超过",
     "size_bytes":1843,"caps_read":2,"caps_write":1,"period_ms":50,"created_at":1700000000.0,
     "metrics":{"summary_zh":"倾角 > 15.0° 持续 0.5 s → 舵机回中 + 红灯告警"}},
    {"id":11,"node":1,"monotonic_seq":42,"status":"confirmed","level":"L3",
     "instruction":"温度超过 45 度时启动风扇","size_bytes":1712,"period_ms":50,"metrics":{}},
    {"id":7,"node":2,"monotonic_seq":38,"status":"confirmed","level":"L1",
     "instruction":"周期上报心跳","size_bytes":512,"period_ms":500,"metrics":{}}
  ],
  "stats": {"total": 3}
}`

const healthJSON = `{
  "ok": true, "service": "TrustLogic 云端编排服务", "version": "1.0.0", "uptime_s": 12.5,
  "mode": "simulated", "mode_label_zh": "仿真模式", "bridge_connected": false, "simulated": true,
  "nodes": {"1":{"online":true,"active_seq":42,"confirmed_seq":42,"fault_cnt":1,"state":"RUN"},
            "2":{"online":false,"active_seq":41,"confirmed_seq":41,"fault_cnt":0,"state":"SAFE_HOLD"}},
  "registry": {"total": 12}, "timestamp": 1700000000.0
}`

// fakeService is a minimal stand-in for cloud/api.py.
type fakeService struct {
	mu       sync.Mutex
	requests []string
	bodies   map[string]string
	approve  map[string]bool
	attack   bool
	offline  bool
}

func newFakeService() *fakeService {
	return &fakeService{bodies: map[string]string{}, approve: map[string]bool{}, attack: true}
}

func (f *fakeService) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/telemetry", func(w http.ResponseWriter, r *http.Request) {
		f.record(r, "")
		io.WriteString(w, telemetryJSON)
	})
	mux.HandleFunc("/api/v1/versions", func(w http.ResponseWriter, r *http.Request) {
		f.record(r, "")
		io.WriteString(w, versionsJSON)
	})
	mux.HandleFunc("/api/v1/health", func(w http.ResponseWriter, r *http.Request) {
		f.record(r, "")
		io.WriteString(w, healthJSON)
	})
	mux.HandleFunc("/api/v1/versions/", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		f.record(r, string(body))
		f.mu.Lock()
		f.approve[r.URL.Path] = true
		f.mu.Unlock()
		io.WriteString(w, `{"ok":true,"stage":"confirmed","reason_zh":"已下发并确认"}`)
	})
	mux.HandleFunc("/api/v1/nodes/", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		f.record(r, string(body))
		io.WriteString(w, `{"ok":true,"stage":"rolled_back","reason_zh":"已回滚到上一版本"}`)
	})
	mux.HandleFunc("/api/v1/safety/attack_demo", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		f.record(r, string(body))
		io.WriteString(w, `{"kind":"tamper","node":1,"blocked":true,"stage":"verify",
		                    "reason_zh":"HMAC-SHA256 校验失败，已拦截"}`)
	})
	return mux
}

func (f *fakeService) record(r *http.Request, body string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	key := r.Method + " " + r.URL.Path
	if r.URL.RawQuery != "" {
		key += "?" + r.URL.RawQuery
	}
	f.requests = append(f.requests, key)
	if body != "" {
		f.bodies[key] = body
	}
}

func (f *fakeService) saw(prefix string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, r := range f.requests {
		if strings.HasPrefix(r, prefix) {
			return true
		}
	}
	return false
}

func (f *fakeService) bodyFor(prefix string) string {
	f.mu.Lock()
	defer f.mu.Unlock()
	for k, v := range f.bodies {
		if strings.HasPrefix(k, prefix) {
			return v
		}
	}
	return ""
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timeout waiting for %s", what)
}

func TestClientTelemetryParsing(t *testing.T) {
	srv := httptest.NewServer(newFakeService().handler())
	defer srv.Close()
	c := NewClient(srv.URL)
	tel, err := c.Telemetry(context.Background())
	if err != nil {
		t.Fatalf("Telemetry: %v", err)
	}
	if tel.Mode != "simulated" || len(tel.Nodes) != 2 {
		t.Fatalf("bad telemetry envelope: %+v", tel)
	}
	n := tel.Nodes["1"]
	if !n.Online || n.ActiveSeq != 42 || n.MPUPitchCdeg != 620 || n.MPURollCdeg != -120 {
		t.Fatalf("node 1 telemetry wrong: %+v", n)
	}
	if n.StateName != "RUN" || n.SafetyRejectCnt != 3 {
		t.Fatalf("node 1 extras wrong: %+v", n)
	}
	if tel.Nodes["2"].StateName != "SAFE_HOLD" {
		t.Fatalf("node 2 telemetry wrong: %+v", tel.Nodes["2"])
	}
}

func TestClientVersionsParsing(t *testing.T) {
	srv := httptest.NewServer(newFakeService().handler())
	defer srv.Close()
	c := NewClient(srv.URL)
	vs, err := c.Versions(context.Background(), 1, 8)
	if err != nil {
		t.Fatalf("Versions: %v", err)
	}
	if len(vs.Versions) != 3 {
		t.Fatalf("got %d versions", len(vs.Versions))
	}
	v := vs.Versions[0]
	if v.ID != 12 || v.Seq != 43 || v.Status != "pending" || v.SizeBytes != 1843 {
		t.Fatalf("version summary wrong: %+v", v)
	}
	if v.Metrics.SummaryZH == "" {
		t.Fatalf("metrics.summary_zh not decoded")
	}
}

func TestClientApproveAndReject(t *testing.T) {
	fake := newFakeService()
	srv := httptest.NewServer(fake.handler())
	defer srv.Close()
	c := NewClient(srv.URL)

	res, err := c.Approve(context.Background(), 12)
	if err != nil {
		t.Fatalf("Approve: %v", err)
	}
	if !res.OK || res.ReasonZH == "" {
		t.Fatalf("approve result wrong: %+v", res)
	}
	if !fake.saw("POST /api/v1/versions/12/approve") {
		t.Fatalf("approve path not hit: %v", fake.requests)
	}
	if _, err := c.Reject(context.Background(), 12, "操作员拒绝"); err != nil {
		t.Fatalf("Reject: %v", err)
	}
	if !fake.saw("POST /api/v1/versions/12/reject") {
		t.Fatalf("reject path not hit: %v", fake.requests)
	}
	if body := fake.bodyFor("POST /api/v1/versions/12/reject"); !strings.Contains(body, "操作员拒绝") {
		t.Fatalf("reject body missing reason: %q", body)
	}
}

func TestRollbackSendsExplicitNullTarget(t *testing.T) {
	fake := newFakeService()
	srv := httptest.NewServer(fake.handler())
	defer srv.Close()
	c := NewClient(srv.URL)
	res, err := c.Rollback(context.Background(), 1, nil)
	if err != nil {
		t.Fatalf("Rollback: %v", err)
	}
	if !res.OK {
		t.Fatalf("rollback result: %+v", res)
	}
	body := fake.bodyFor("POST /api/v1/nodes/1/rollback")
	if strings.TrimSpace(body) != `{"target_version_id":null}` {
		t.Fatalf("rollback body = %q, want explicit null target", body)
	}
	target := 7
	if _, err := c.Rollback(context.Background(), 1, &target); err != nil {
		t.Fatalf("Rollback to target: %v", err)
	}
	body = fake.bodyFor("POST /api/v1/nodes/1/rollback")
	if !strings.Contains(body, "7") {
		t.Fatalf("rollback target not sent: %q", body)
	}
}

func TestClientAttackDemo(t *testing.T) {
	srv := httptest.NewServer(newFakeService().handler())
	defer srv.Close()
	c := NewClient(srv.URL)
	res, err := c.AttackDemo(context.Background(), "tamper", 1)
	if err != nil {
		t.Fatalf("AttackDemo: %v", err)
	}
	if !res.Blocked || res.Kind != "tamper" || res.ReasonZH == "" {
		t.Fatalf("attack result wrong: %+v", res)
	}
}

func TestClientHTTPErrorSurfaces(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "boom", http.StatusInternalServerError)
	}))
	defer srv.Close()
	c := NewClient(srv.URL)
	if _, err := c.Health(context.Background()); err == nil {
		t.Fatalf("expected HTTP 500 to surface as error")
	}
}

// TestPollRefreshFillsState is the end-to-end polling contract.
func TestPollRefreshFillsState(t *testing.T) {
	srv := httptest.NewServer(newFakeService().handler())
	defer srv.Close()
	state := ui.NewAppState()
	p := NewPoller(NewClient(srv.URL), state, time.Second)

	if err := p.Refresh(context.Background()); err != nil {
		t.Fatalf("Refresh: %v", err)
	}
	snap := state.Snapshot()
	if !snap.Connected || snap.Offline {
		t.Fatalf("connection flags wrong: connected=%v offline=%v", snap.Connected, snap.Offline)
	}
	if snap.NodeA.ActiveSeq != 42 || snap.NodeA.StateName != "RUN" {
		t.Fatalf("node A not applied: %+v", snap.NodeA)
	}
	if snap.NodeB.Online {
		t.Fatalf("node B should be offline per fixture")
	}
	if snap.MPUPitchCdeg != 620 || snap.MPURollCdeg != -120 {
		t.Fatalf("attitude not applied: %d/%d", snap.MPUPitchCdeg, snap.MPURollCdeg)
	}
	if len(snap.History) != 1 {
		t.Fatalf("history should have one sample, got %d", len(snap.History))
	}
	if snap.PendingVersion == nil || snap.PendingVersion.ID != 12 {
		t.Fatalf("pending version not detected: %+v", snap.PendingVersion)
	}
	if len(snap.Versions) != 3 || snap.Versions[0].SummaryZH == "" {
		t.Fatalf("versions not applied: %+v", snap.Versions)
	}
	if snap.ModeLabelZH != "仿真模式" {
		t.Fatalf("mode label not applied: %q", snap.ModeLabelZH)
	}
	// Node B offline must raise the safety alert.
	if snap.AlertMsg == "" {
		t.Fatalf("offline node should raise an alert")
	}
}

func TestPollerGoesOfflineAndRecovers(t *testing.T) {
	fake := newFakeService()
	srv := httptest.NewServer(fake.handler())
	state := ui.NewAppState()
	c := NewClient(srv.URL)
	p := NewPoller(c, state, time.Second)

	if err := p.Refresh(context.Background()); err != nil {
		t.Fatalf("initial refresh: %v", err)
	}
	if !state.Snapshot().Connected {
		t.Fatalf("should be online")
	}
	// Simulate an unplugged network.
	srv.Close()
	if err := p.Refresh(context.Background()); err == nil {
		t.Fatalf("refresh against a closed server should fail")
	}
	snap := state.Snapshot()
	if snap.Connected || !snap.Offline {
		t.Fatalf("offline state not set: %+v", snap)
	}
	if !strings.Contains(snap.AlertMsg, "离线") {
		t.Fatalf("offline alert not shown: %q", snap.AlertMsg)
	}
	if p.Connected() {
		t.Fatalf("poller should report disconnected")
	}
	// Cached data must survive for display.
	if snap.NodeA.ActiveSeq != 42 || len(snap.Versions) != 3 {
		t.Fatalf("cached state was dropped on disconnect")
	}
}

// TestOfflineIntentQueueIsReplayed is the "cache intent, sync on recovery" contract.
func TestOfflineIntentQueueIsReplayed(t *testing.T) {
	fake := newFakeService()
	srv := httptest.NewServer(fake.handler())
	defer srv.Close()

	state := ui.NewAppState()
	c := NewClient("http://127.0.0.1:1") // unreachable
	p := NewPoller(c, state, time.Second)
	if err := p.Refresh(context.Background()); err == nil {
		t.Fatalf("unreachable server should fail")
	}
	ctx := context.Background()
	p.Submit(ctx, Intent{Kind: IntentApprove, VersionID: 12, Node: 1})
	if got := p.PendingIntents(); got != 1 {
		t.Fatalf("pending intents = %d, want 1", got)
	}
	if msg := state.Snapshot().LastActionResult; !strings.Contains(msg, "离线") {
		t.Fatalf("offline intent should be reported: %q", msg)
	}
	// Network comes back.
	c.BaseURL = srv.URL
	if err := p.Refresh(ctx); err != nil {
		t.Fatalf("recovery refresh: %v", err)
	}
	if got := p.PendingIntents(); got != 0 {
		t.Fatalf("queue not flushed: %d", got)
	}
	if !fake.saw("POST /api/v1/versions/12/approve") {
		t.Fatalf("queued approve was not replayed: %v", fake.requests)
	}
}

func TestPollerExecutesOnlineIntents(t *testing.T) {
	fake := newFakeService()
	srv := httptest.NewServer(fake.handler())
	defer srv.Close()
	state := ui.NewAppState()
	p := NewPoller(NewClient(srv.URL), state, time.Second)
	if err := p.Refresh(context.Background()); err != nil {
		t.Fatalf("refresh: %v", err)
	}
	ctx := context.Background()
	p.Submit(ctx, Intent{Kind: IntentApprove, VersionID: 12, Node: 1})
	waitFor(t, "approve result", func() bool {
		return strings.Contains(state.Snapshot().LastActionResult, "批准")
	})
	snap := state.Snapshot()
	if snap.PendingVersion != nil {
		t.Fatalf("pending version should be cleared after approval")
	}
	if snap.Versions[0].Status != "confirmed" {
		t.Fatalf("version status not updated locally: %q", snap.Versions[0].Status)
	}

	p.Submit(ctx, Intent{Kind: IntentAttack, AttackKind: "tamper", Node: 1})
	waitFor(t, "attack result", func() bool {
		return state.Snapshot().LastAttackKind == "tamper"
	})
	snap = state.Snapshot()
	if !snap.LastAttackBlocked || !strings.Contains(snap.LastAttackMsg, "拦截") {
		t.Fatalf("attack state wrong: %+v", snap.LastAttackMsg)
	}
	if snap.AttackRuns != 1 {
		t.Fatalf("attack runs = %d", snap.AttackRuns)
	}
	if !strings.Contains(snap.LastActionResult, "已拦截") {
		t.Fatalf("attack action result wrong: %q", snap.LastActionResult)
	}
}

func TestPollerObserveIsLocalOnly(t *testing.T) {
	fake := newFakeService()
	srv := httptest.NewServer(fake.handler())
	defer srv.Close()
	state := ui.NewAppState()
	p := NewPoller(NewClient(srv.URL), state, time.Second)
	if err := p.Refresh(context.Background()); err != nil {
		t.Fatalf("refresh: %v", err)
	}
	before := len(fake.requests)
	p.Submit(context.Background(), Intent{Kind: IntentObserve})
	if msg := state.Snapshot().LastActionResult; !strings.Contains(msg, "保持观察") {
		t.Fatalf("observe message wrong: %q", msg)
	}
	time.Sleep(80 * time.Millisecond)
	fake.mu.Lock()
	after := len(fake.requests)
	fake.mu.Unlock()
	if after != before {
		t.Fatalf("observe must not hit the network (%d -> %d)", before, after)
	}
}

func TestIntentDescribeAndQueueBound(t *testing.T) {
	it := Intent{Kind: IntentRollbackTo, VersionID: 7, Node: 1}
	if !strings.Contains(it.describe(), "v7") {
		t.Fatalf("describe: %q", it.describe())
	}
	p := NewPoller(NewClient("http://127.0.0.1:1"), ui.NewAppState(), time.Second)
	for i := 0; i < MaxPendingIntents+5; i++ {
		p.Submit(context.Background(), Intent{Kind: IntentReject, VersionID: i})
	}
	if got := p.PendingIntents(); got != MaxPendingIntents {
		t.Fatalf("queue bound = %d, want %d", got, MaxPendingIntents)
	}
	// The oldest entries are dropped, newest kept.
	p.mu.Lock()
	first := p.pending[0]
	p.mu.Unlock()
	if first.VersionID != 5 {
		t.Fatalf("queue should drop oldest, first id=%d", first.VersionID)
	}
}

func TestActionResultSummary(t *testing.T) {
	if got := (ActionResult{OK: true, ReasonZH: "已下发"}).SummaryZH(); !strings.Contains(got, "已下发") {
		t.Fatalf("ok summary: %q", got)
	}
	if got := (ActionResult{OK: false, ReasonZH: "签名无效"}).SummaryZH(); !strings.Contains(got, "签名无效") {
		t.Fatalf("fail summary: %q", got)
	}
	if got := (ActionResult{OK: true, Stage: "active"}).SummaryZH(); !strings.Contains(got, "active") {
		t.Fatalf("stage summary: %q", got)
	}
}

func TestJSONRoundTripOfNulls(t *testing.T) {
	// Guard the rollback body contract at the JSON level.
	body := map[string]any{"target_version_id": nil}
	b, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	if string(b) != `{"target_version_id":null}` {
		t.Fatalf("json body = %s", b)
	}
}
