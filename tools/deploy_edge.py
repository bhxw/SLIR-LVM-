#!/usr/bin/env python3
"""Deploy TrustLogic i.MX6ULL Go edge HMI binary to the ALPHA board (deferred item helper).

Uses paramiko (installed in trustlogic/.venv) for password SSH/SCP without extra tools.
Only run once i.MX6ULL is powered with its proper adapter and reachable over Ethernet.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDGE_DIR = ROOT / "edge_imx6ull"


def cross_compile_go() -> Path:
    out_bin = ROOT / "artifacts" / "edge_imx6ull_arm"
    import os
    env = dict(os.environ)
    env.update({"GOOS": "linux", "GOARCH": "arm", "GOARM": "7", "CGO_ENABLED": "0"})
    go_exe = r"E:\tools\go\bin\go.exe" if Path(r"E:\tools\go\bin\go.exe").exists() else "go"
    subprocess.run([go_exe, "build", "-trimpath", "-ldflags=-s -w", "-o", str(out_bin), "./cmd/edge"],
                   cwd=str(EDGE_DIR), env=env, check=True)
    return out_bin


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", default="root")
    ap.add_argument("--password", default=None)
    ap.add_argument("--server", required=True, help="TrustLogic orchestration server URL reachable from board, e.g. http://192.168.137.1:8000")
    ap.add_argument("--local-bin", default=None, help="Skip Go build and use given binary")
    args = ap.parse_args()

    import paramiko

    local_bin = Path(args.local_bin) if args.local_bin else cross_compile_go()
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(hostname=args.host, port=22, username=args.user, password=args.password, timeout=8.0)

    def run(cmd: str) -> str:
        _i, o, e = client.exec_command(cmd, timeout=30)
        out = o.read().decode("utf-8", errors="replace")
        err = e.read().decode("utf-8", errors="replace")
        print(f"$ {cmd}\n{out}{err}")
        return out

    run("uname -a; cat /sys/class/graphics/fb0/virtual_size 2>/dev/null; ls /dev/input/event* 2>/dev/null; aplay -l 2>/dev/null | head -10")
    run("mkdir -p /root/trustlogic")
    sftp = client.open_sftp()
    sftp.put(str(local_bin), "/root/trustlogic/edge.new")
    sftp.close()
    run("chmod +x /root/trustlogic/edge.new && mv -f /root/trustlogic/edge.new /root/trustlogic/edge")
    # Start detached via busybox start-stop-daemon or nohup; log to file
    run("pkill -f /root/trustlogic/edge || true; sleep 1")
    run(f"cd /root/trustlogic && SERVER_URL={args.server} nohup ./edge > edge.log 2>&1 < /dev/null &")
    out = run("sleep 2; ps | grep edge | grep -v grep; tail -n 20 /root/trustlogic/edge.log")
    client.close()
    ok = "edge" in out
    print("Deployment looks OK:", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
