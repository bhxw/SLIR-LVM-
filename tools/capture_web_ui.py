#!/usr/bin/env python3
"""Capture Web console screenshots in PURE SimulatedTransport mode on port 18765 (never COM7)."""
from __future__ import annotations
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import uvicorn
from cloud.api import create_app
from cloud.transport_sim import SimulatedTransport
from cloud.registry import VersionRegistry
from compiler import api as capi
from cloud.deploy import DeploymentManager

DB = ROOT / "artifacts" / "tmp" / "web_ui_demo_sim.db"
if DB.exists():
    DB.unlink()

reg = VersionRegistry(db_path=str(DB))
tr = SimulatedTransport(time_scale=1.0)
mgr = DeploymentManager(registry=reg, transport=tr, poll_interval_s=0.01)

for i, sl in enumerate([
    "task tilt_safe\nperiod 50 ms\nif pitch() > 20.0 then\nwrite servo1(50.0)\nelse\nwrite servo1(95.0)\nend\n",
    "task lux_link\nperiod 50 ms\nif pitch() > 15.0 then\nwrite led_on(7)\nwrite alarm(1)\nelse\nwrite led_on(1)\nend\n",
]):
    c = capi.compile_slir(sl, target_node=1, period_ms=50, monotonic_seq=500 + i)
    vid = reg.add_version(node=1, monotonic_seq=500 + i, level="L3", body=c.body, package=c.pkg,
                          slir_text=sl, instruction="倾角大于20度舵机回50度报警" if i == 0 else "俯仰超过15度点亮告警灯",
                          caps_read=c.header["caps_read"], caps_write=c.header["caps_write"], period_ms=50, status="draft")
    mgr.deploy_package(1, c.pkg, {"version_id": vid}, mode="auto_trial", trial_window_s=0.2)

# Attach bridge_client=None so hardware endpoints report simulated mode (never connect COM7)
app = create_app(registry=reg, transport=tr, bridge_client=None, db_path=str(DB), start_poller=True)
cfg = uvicorn.Config(app, host="127.0.0.1", port=18765, log_level="warning")
srv = uvicorn.Server(cfg)
th = threading.Thread(target=srv.run, daemon=True)
th.start()

chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
out_dir = ROOT / "docs" / "thesis" / "figures"
out_dir.mkdir(parents=True, exist_ok=True)

time.sleep(2.5)
# Verify API reachable and in simulated mode
import httpx
r = httpx.get("http://127.0.0.1:18765/api/v1/health", timeout=5.0)
print("health status:", r.status_code, r.text[:200])

# Pre-seed a couple of metrics caches via API metrics endpoint so charts populate
shots = [
    ("web_ui_dashboard_sim.png", "http://127.0.0.1:18765/"),
    ("web_ui_studio_sim.png", "http://127.0.0.1:18765/#studio"),
    ("web_ui_versions_sim.png", "http://127.0.0.1:18765/#versions"),
    ("web_ui_security_sim.png", "http://127.0.0.1:18765/#security"),
    ("web_ui_metrics_sim.png", "http://127.0.0.1:18765/#metrics"),
]
profile_dir = ROOT / "artifacts" / "tmp" / "chrome_shot_prof"
for fname, url in shots:
    dst = out_dir / fname
    cmd = [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
           f"--user-data-dir={profile_dir}_{fname}",
           "--window-size=1440,1000", "--virtual-time-budget=7000",
           f"--screenshot={dst}", url]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    print(fname, "exists=", dst.is_file(), "size=", dst.stat().st_size if dst.is_file() else 0)

srv.should_exit = True
th.join(timeout=5.0)
print("Temporary sim server stopped; COM7 was never touched.")
