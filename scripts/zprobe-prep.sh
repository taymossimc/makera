#!/bin/sh
# Two-step Z Probe — Step 1:
# Pick up the Wireless Probe (T0), move to safe Z and the current work origin (WCS X0 Y0),
# and switch to Manual + ShuttleXpress Jog Wheel mode so you can position the probe over the stock.
set -eu

URL="${CARVERA_PORTAL_URL:-http://127.0.0.1:8088}"

python3 - "$URL" <<'PY'
import json
import sys
import urllib.error
import urllib.request

base = sys.argv[1].rstrip("/")
req = urllib.request.Request(
    f"{base}/api/machine/zprobe/prep",
    data=b"{}",
    headers={"Content-Type": "application/json"},
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
except urllib.error.HTTPError as exc:
    raw = exc.read().decode("utf-8", "replace")
    try:
        msg = json.loads(raw).get("detail", raw)
    except Exception:
        msg = raw
    print(f"Cannot start Z-probe Step 1 (HTTP {exc.code}): {msg}", file=sys.stderr)
    sys.exit(1)
except Exception as exc:
    print(f"Failed to contact Carvera portal at {base}: {exc}", file=sys.stderr)
    sys.exit(1)

if data.get("switching_to_wireless_probe"):
    print("Step 1 started: switching to Wireless Probe (T0), moving to work origin, and enabling Manual Jog Wheel.")
else:
    print("Step 1 started: Wireless Probe (T0) already loaded; moving to work origin and enabling Manual Jog Wheel.")
print("Jog the probe over your workpiece, then run ./scripts/zprobe-touch.sh (or click '2. Probe Z Here').")
PY
