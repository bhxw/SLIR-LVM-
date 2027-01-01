// Package api is the HTTP client and background poller for the cloud
// orchestration service (cloud/api.py). It is standard-library only
// (net/http), keeps a 4 s timeout, degrades gracefully to the offline cache and
// replays queued operator intents once connectivity returns.
package api

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// DefaultTimeout bounds every single HTTP call. The panel must stay responsive
// even when the PC service is unplugged, so this is deliberately short.
const DefaultTimeout = 4 * time.Second

// Client talks to the cloud orchestration REST API.
type Client struct {
	// BaseURL is like http://192.168.1.23:8000 (no trailing slash required).
	BaseURL string
	HTTP    *http.Client
}

// NewClient builds a client with the 4 s timeout contract.
func NewClient(baseURL string) *Client {
	return &Client{BaseURL: strings.TrimRight(baseURL, "/"), HTTP: &http.Client{Timeout: DefaultTimeout}}
}

// NewClientWithHTTP injects a custom http.Client (tests / proxy).
func NewClientWithHTTP(baseURL string, hc *http.Client) *Client {
	c := NewClient(baseURL)
	if hc != nil {
		c.HTTP = hc
	}
	return c
}

// Endpoint joins the base URL and a path safely.
func (c *Client) Endpoint(path string) string { return c.BaseURL + path }

// doJSON performs a request and decodes a JSON response.
func (c *Client) doJSON(ctx context.Context, method, path string, body any, out any) error {
	var rdr io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return err
		}
		rdr = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.Endpoint(path), rdr)
	if err != nil {
		return err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", "trustlogic-edge-imx6ull/1.0")
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("%s %s: HTTP %d: %s", method, path, resp.StatusCode, truncate(string(payload), 200))
	}
	if out == nil {
		return nil
	}
	if err := json.Unmarshal(payload, out); err != nil {
		return fmt.Errorf("%s %s: decode: %w", method, path, err)
	}
	return nil
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n] + "…"
}

// ---- Response models, mirrored from cloud/api.py -------------------------

// NodeHealth is one entry of /api/v1/health "nodes".
type NodeHealth struct {
	Online       bool   `json:"online"`
	ActiveSeq    uint64 `json:"active_seq"`
	ConfirmedSeq uint64 `json:"confirmed_seq"`
	FaultCnt     int    `json:"fault_cnt"`
	State        string `json:"state"`
}

// Health mirrors the subset of /api/v1/health the panel needs.
type Health struct {
	OK          bool                  `json:"ok"`
	Service     string                `json:"service"`
	Version     string                `json:"version"`
	UptimeS     float64               `json:"uptime_s"`
	Mode        string                `json:"mode"`
	ModeLabelZH string                `json:"mode_label_zh"`
	BridgeConn  bool                  `json:"bridge_connected"`
	Simulated   bool                  `json:"simulated"`
	Nodes       map[string]NodeHealth `json:"nodes"`
	Registry    map[string]any        `json:"registry"`
	Timestamp   float64               `json:"timestamp"`
}

// TelemetryNode is one node's telemetry frame (see spec/abi_spec.py
// TELEMETRY_FIELDS). JSON keys are the python-side field names.
type TelemetryNode struct {
	Node            int     `json:"node"`
	Online          bool    `json:"online"`
	State           int     `json:"state"`
	StateName       string  `json:"state_name"`
	Flags           int     `json:"flags"`
	ActiveSeq       uint64  `json:"active_seq"`
	ConfirmedSeq    uint64  `json:"confirmed_seq"`
	MaxSeq          uint64  `json:"max_seq"`
	UptimeMS        uint64  `json:"uptime_ms"`
	MPUPitchCdeg    int32   `json:"mpu_pitch_cdeg"`
	MPURollCdeg     int32   `json:"mpu_roll_cdeg"`
	MPUAccMg        int32   `json:"mpu_acc_mg"`
	OutServo1Cdeg   int32   `json:"out_servo1_cdeg"`
	OutServo2Cdeg   int32   `json:"out_servo2_cdeg"`
	OutLEDMask      uint32  `json:"out_led_mask"`
	OutAlarm        int32   `json:"out_alarm"`
	VMFaultCnt      int     `json:"vm_fault_cnt"`
	SafetyRejectCnt int     `json:"safety_reject_cnt"`
	RollbackCnt     int     `json:"rollback_cnt"`
	ActiveConfirmed bool    `json:"active_confirmed"`
	Mode            string  `json:"mode"`
	VirtualTimeS    float64 `json:"virtual_time_s"`
}

// Telemetry mirrors GET /api/v1/telemetry.
type Telemetry struct {
	TS      float64                  `json:"ts"`
	Mode    string                   `json:"mode"`
	Nodes   map[string]TelemetryNode `json:"nodes"`
	History []map[string]any         `json:"history"`
}

// VersionSummary mirrors an entry of GET /api/v1/versions.
type VersionSummary struct {
	ID                 int          `json:"id"`
	Node               int          `json:"node"`
	Seq                uint64       `json:"monotonic_seq"`
	ParentSeq          uint64       `json:"parent_seq"`
	Semver             string       `json:"semver"`
	Level              string       `json:"level"`
	Instruction        string       `json:"instruction"`
	InstructionSummary string       `json:"instruction_summary"`
	Sha256             string       `json:"sha256"`
	SizeBytes          int          `json:"size_bytes"`
	CapsRead           int          `json:"caps_read"`
	CapsWrite          int          `json:"caps_write"`
	PeriodMS           int          `json:"period_ms"`
	Status             string       `json:"status"`
	CreatedAt          float64      `json:"created_at"`
	Metrics            VersionStats `json:"metrics"`
}

// VersionStats is the subset of version metrics used on the HMI.
type VersionStats struct {
	SummaryZH string `json:"summary_zh"`
}

// VersionsResponse mirrors GET /api/v1/versions.
type VersionsResponse struct {
	Versions []VersionSummary `json:"versions"`
	Stats    map[string]any   `json:"stats"`
}

// ActionResult is the shared shape returned by approve/reject/rollback.
type ActionResult struct {
	OK       bool   `json:"ok"`
	Stage    string `json:"stage"`
	ReasonZH string `json:"reason_zh"`
	Node     int    `json:"node"`
}

// SummaryZH renders an action result as one Chinese line.
func (r ActionResult) SummaryZH() string {
	if r.OK {
		if r.ReasonZH != "" {
			return "操作成功：" + r.ReasonZH
		}
		if r.Stage != "" {
			return "操作成功（阶段 " + r.Stage + "）"
		}
		return "操作成功"
	}
	if r.ReasonZH != "" {
		return "操作被拒绝：" + r.ReasonZH
	}
	return "操作失败（服务端未返回原因）"
}

// AttackResult mirrors POST /api/v1/safety/attack_demo.
type AttackResult struct {
	Kind     string `json:"kind"`
	Node     int    `json:"node"`
	Blocked  bool   `json:"blocked"`
	Stage    string `json:"stage"`
	ReasonZH string `json:"reason_zh"`
}

// ---- Endpoints -----------------------------------------------------------

// Health fetches the service health snapshot.
func (c *Client) Health(ctx context.Context) (Health, error) {
	var out Health
	err := c.doJSON(ctx, http.MethodGet, "/api/v1/health", nil, &out)
	return out, err
}

// Telemetry fetches the cached telemetry of both nodes.
func (c *Client) Telemetry(ctx context.Context) (Telemetry, error) {
	var out Telemetry
	err := c.doJSON(ctx, http.MethodGet, "/api/v1/telemetry", nil, &out)
	return out, err
}

// Versions fetches the most recent versions (node 0 means all nodes).
func (c *Client) Versions(ctx context.Context, node int, limit int) (VersionsResponse, error) {
	if limit <= 0 {
		limit = 8
	}
	q := url.Values{}
	if node > 0 {
		q.Set("node", strconv.Itoa(node))
	}
	q.Set("limit", strconv.Itoa(limit))
	var out VersionsResponse
	err := c.doJSON(ctx, http.MethodGet, "/api/v1/versions?"+q.Encode(), nil, &out)
	return out, err
}

// Approve approves and deploys the given version.
func (c *Client) Approve(ctx context.Context, versionID int) (ActionResult, error) {
	path := fmt.Sprintf("/api/v1/versions/%d/approve", versionID)
	var out ActionResult
	err := c.doJSON(ctx, http.MethodPost, path, map[string]any{}, &out)
	return out, err
}

// Reject rejects the given version.
func (c *Client) Reject(ctx context.Context, versionID int, reason string) (ActionResult, error) {
	path := fmt.Sprintf("/api/v1/versions/%d/reject", versionID)
	body := map[string]any{}
	if reason != "" {
		body["reason"] = reason
	}
	var out ActionResult
	err := c.doJSON(ctx, http.MethodPost, path, body, &out)
	return out, err
}

// Rollback rolls a node back to targetVersionID, or to its previous confirmed
// version when target is nil (the JSON body sends an explicit null).
func (c *Client) Rollback(ctx context.Context, node int, targetVersionID *int) (ActionResult, error) {
	path := fmt.Sprintf("/api/v1/nodes/%d/rollback", node)
	var target any
	if targetVersionID != nil {
		target = *targetVersionID
	}
	body := map[string]any{"target_version_id": target}
	var out ActionResult
	err := c.doJSON(ctx, http.MethodPost, path, body, &out)
	return out, err
}

// AttackDemo runs one safety demonstration on the cloud side.
func (c *Client) AttackDemo(ctx context.Context, kind string, node int) (AttackResult, error) {
	body := map[string]any{"kind": kind, "node": node}
	var out AttackResult
	err := c.doJSON(ctx, http.MethodPost, "/api/v1/safety/attack_demo", body, &out)
	return out, err
}
