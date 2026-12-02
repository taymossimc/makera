#!/bin/sh
# Two-step Z Probe — Step 2:
# Requires Wireless Probe (T0) loaded and manually positioned over the workpiece.
# Probes Z negative until touch (M495), records WCS Z=0, and retracts.
set -eu

URL="${CARVERA_PORTAL_URL:-http://127.0.0.1:8088}"

python3 - "$URL" <<'PY'
import json
import sys
import urllib.error
import urllib.request

base = sys.argv[1].rstrip("/")
req = urllib.request.Request(
    f"{base}/api/machine/zprobe/touch",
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
    print(f"Cannot start Z-probe Step 2 (HTTP {exc.code}): {msg}", file=sys.stderr)
    sys.exit(1)
except Exception as exc:
    print(f"Failed to contact Carvera portal at {base}: {exc}", file=sys.stderr)
    sys.exit(1)

p = data.get("probe_wcs_xy") or {}
print(f"Step 2 started: probing Z down at WCS X={p.get('x')} Y={p.get('y')} to touch off and record Z=0.")
PY
