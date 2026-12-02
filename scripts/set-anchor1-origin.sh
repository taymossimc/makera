#!/bin/sh
# Set the Carvera's current WCS XY origin to its preset Anchor1 position
# (optionally adding x_offset and y_offset in mm: ./scripts/set-anchor1-origin.sh [x_off] [y_off]).
set -eu

URL="${CARVERA_PORTAL_URL:-http://127.0.0.1:8088}"
X_OFF="${1:-0}"
Y_OFF="${2:-0}"

python3 - "$URL" "$X_OFF" "$Y_OFF" <<'PY'
import json
import sys
import urllib.error
import urllib.request

base = sys.argv[1].rstrip("/")
payload = json.dumps({"x_offset": float(sys.argv[2]), "y_offset": float(sys.argv[3])}).encode("utf-8")
req = urllib.request.Request(
    f"{base}/api/machine/anchor1",
    data=payload,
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
    print(f"Cannot set Anchor1 origin (HTTP {exc.code}): {msg}", file=sys.stderr)
    sys.exit(1)
except Exception as exc:
    print(f"Failed to contact Carvera portal at {base}: {exc}", file=sys.stderr)
    sys.exit(1)

o = data.get("origin_mcs") or {}
off = data.get("offset") or {}
print(f"Work origin (WCS X0 Y0) set to Anchor1 (offset {off.get('x', 0)}, {off.get('y', 0)} mm):")
print(f"  MCS X = {o.get('x')} mm, Y = {o.get('y')} mm")
PY
