#!/bin/sh
# Switch Carvera to the Wireless Probe (T0) and run a laser perimeter margin scan
# over the currently loaded job's XY bounding box.
set -eu

URL="${CARVERA_PORTAL_URL:-http://127.0.0.1:8088}"

python3 - "$URL" <<'PY'
import json
import sys
import urllib.error
import urllib.request

base = sys.argv[1].rstrip("/")
req = urllib.request.Request(
    f"{base}/api/machine/margin-scan",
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
    print(f"Cannot start margin scan (HTTP {exc.code}): {msg}", file=sys.stderr)
    sys.exit(1)
except Exception as exc:
    print(f"Failed to contact Carvera portal at {base}: {exc}", file=sys.stderr)
    sys.exit(1)

b = data.get("bounds") or {}
step = "Switching to Wireless Probe (T0), then scanning" if data.get("switching_to_wireless_probe") else "Wireless Probe (T0) already loaded; scanning"
print(f"{step} perimeter of {data.get('file', '(loaded job)')}:")
print(f"  X: {b.get('xmin')} .. {b.get('xmax')} mm")
print(f"  Y: {b.get('ymin')} .. {b.get('ymax')} mm")
PY
