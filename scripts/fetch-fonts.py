#!/usr/bin/env python3
"""Download the engraving fonts used by the portal's "Engrave Text" job type.

Fonts are not kept in git. This script fills config/fonts/ (mounted into the portal at /config/fonts) with:

- outline fonts from Google Fonts (static .ttf files, one per style), grouped by category and family;
- single-line Hershey fonts (.jhf), which engrave fastest because each letter is one stroke wide.

Layout written:  config/fonts/<Category>/<Family>/<Style>.ttf   (or .jhf)

Add your own fonts the same way, e.g. config/fonts/Custom/My Font/Regular.ttf, or drop loose files such as
config/fonts/Custom/MyFont-Bold.ttf. The portal rescans the folder on every request.

Usage: scripts/fetch-fonts.py [destination]      (default: config/fonts next to this script's parent)
Only the Python standard library is needed. Files that already exist are left alone.
"""

from __future__ import annotations

import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GOOGLE_CSS = "https://fonts.googleapis.com/css2"
HERSHEY_RAW = "https://raw.githubusercontent.com/kamalmostafa/hershey-fonts/master/hershey-fonts"
# A non-browser user agent makes Google Fonts answer with plain TrueType files instead of WOFF2.
UA = "makera-fetch-fonts/1.0"

# style name -> (italic flag, weight)
STYLES = {"Regular": (0, 400), "Bold": (0, 700), "Italic": (1, 400), "Bold Italic": (1, 700)}

GOOGLE_FAMILIES: dict[str, list[str]] = {
    "Sans serif": [
        "Roboto", "Open Sans", "Lato", "Montserrat", "Inter", "Poppins", "Nunito", "Source Sans 3",
        "Oswald", "Raleway", "Barlow Condensed",
    ],
    "Serif": [
        "Merriweather", "Playfair Display", "Libre Baskerville", "EB Garamond", "Lora",
        "Cormorant Garamond", "Cinzel", "Crimson Text",
    ],
    "Slab serif": ["Roboto Slab", "Arvo", "Bitter", "Zilla Slab"],
    "Monospace": ["Roboto Mono", "JetBrains Mono", "Space Mono", "Share Tech Mono", "Courier Prime"],
    "Script": ["Dancing Script", "Great Vibes", "Pacifico", "Sacramento", "Allura", "Caveat", "Kaushan Script"],
    "Display": [
        "Bebas Neue", "Anton", "Orbitron", "Righteous", "Staatliches", "Russo One", "Audiowide", "Alfa Slab One",
    ],
    "Stencil": ["Stardos Stencil", "Allerta Stencil", "Saira Stencil One", "Black Ops One"],
    "Blackletter": ["UnifrakturMaguntia", "Pirata One"],
}

# family -> {style name: Hershey file}
HERSHEY_FAMILIES: dict[str, dict[str, str]] = {
    "Hershey Sans": {"Light": "futural", "Bold": "futuram"},
    "Hershey Roman": {"Simplex": "rowmans", "Duplex": "rowmand", "Triplex": "rowmant"},
    "Hershey Serif": {"Regular": "timesr", "Bold": "timesrb", "Italic": "timesi", "Bold Italic": "timesib"},
    "Hershey Script": {"Simplex": "scripts", "Complex": "scriptc"},
    "Hershey Cursive": {"Regular": "cursive"},
    "Hershey Gothic": {"English": "gothiceng", "German": "gothicger", "Italian": "gothicita"},
}
HERSHEY_CATEGORY = "Single-line"


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


def _google_ttf_url(family: str, italic: int, weight: int) -> str | None:
    """Return the static .ttf URL for one style, or None when the family has no such style."""
    spec = f"{family}:ital,wght@1,{weight}" if italic else f"{family}:wght@{weight}"
    url = f"{GOOGLE_CSS}?{urllib.parse.urlencode({'family': spec})}"
    try:
        css = _get(url).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            return None
        raise
    match = re.search(r"src:\s*url\((https://[^)]+\.(?:ttf|otf))\)", css)
    return match.group(1) if match else None


def _fetch_google(dest: Path, category: str, family: str, style: str) -> str:
    target = dest / category / family / f"{style}.ttf"
    if target.exists() and target.stat().st_size > 1000:
        return "have"
    italic, weight = STYLES[style]
    url = _google_ttf_url(family, italic, weight)
    if not url:
        return "none"
    data = _get(url)
    if data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
        return "bad"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return "new"


def _fetch_hershey(dest: Path, family: str, style: str, name: str) -> str:
    target = dest / HERSHEY_CATEGORY / family / f"{style}.jhf"
    if target.exists() and target.stat().st_size > 500:
        return "have"
    data = _get(f"{HERSHEY_RAW}/{name}.jhf")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return "new"


def main() -> int:
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "config" / "fonts"
    dest.mkdir(parents=True, exist_ok=True)
    jobs = []
    for category, families in GOOGLE_FAMILIES.items():
        for family in families:
            for style in STYLES:
                jobs.append((f"{category}/{family}/{style}", _fetch_google, (dest, category, family, style)))
    for family, styles in HERSHEY_FAMILIES.items():
        for style, name in styles.items():
            jobs.append((f"{HERSHEY_CATEGORY}/{family}/{style}", _fetch_hershey, (dest, family, style, name)))

    counts = {"new": 0, "have": 0, "none": 0, "bad": 0, "error": 0}
    failures: list[str] = []

    def run(job):
        label, fn, args = job
        try:
            return label, fn(*args)
        except Exception as exc:  # network trouble on one file should not stop the rest
            return label, f"error: {exc}"

    with ThreadPoolExecutor(max_workers=6) as pool:
        for label, result in pool.map(run, jobs):
            if result.startswith("error"):
                counts["error"] += 1
                failures.append(f"{label}: {result}")
            else:
                counts[result] += 1
                if result == "bad":
                    failures.append(f"{label}: not a font file")

    families = sum(1 for cat in dest.iterdir() if cat.is_dir() for fam in cat.iterdir() if fam.is_dir())
    files = sum(1 for f in dest.rglob("*") if f.suffix.lower() in (".ttf", ".otf", ".jhf"))
    size_mb = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) / 1e6
    print(f"Fonts in {dest}: {families} families, {files} files, {size_mb:.1f} MB")
    print(
        f"downloaded {counts['new']}, already present {counts['have']}, "
        f"styles a family does not offer {counts['none']}, failed {counts['error'] + counts['bad']}"
    )
    for line in failures:
        print("  " + line)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
