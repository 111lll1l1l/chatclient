"""Download the third-party browser libraries into src/chatclient/static/vendor.

The web UI loads these from the local service, so it works offline and does
not depend on a CDN at runtime. Run this again to update a library:

    uv run python tools/fetch_vendor.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx

VENDOR_DIR = Path(__file__).resolve().parents[1] / "src" / "chatclient" / "static" / "vendor"

KATEX_VERSION = "0.16.11"

# name -> source URL (pinned versions)
FILES = {
    "marked.min.js": "https://cdnjs.cloudflare.com/ajax/libs/marked/15.0.7/marked.min.js",
    "purify.min.js": "https://cdnjs.cloudflare.com/ajax/libs/dompurify/3.2.4/purify.min.js",
    "highlight.min.js": "https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/highlight.min.js",
    "github.min.css": "https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/styles/github.min.css",
    "katex.min.js": f"https://cdnjs.cloudflare.com/ajax/libs/KaTeX/{KATEX_VERSION}/katex.min.js",
    "auto-render.min.js": f"https://cdnjs.cloudflare.com/ajax/libs/KaTeX/{KATEX_VERSION}/contrib/auto-render.min.js",
    "katex.min.css": f"https://cdnjs.cloudflare.com/ajax/libs/KaTeX/{KATEX_VERSION}/katex.min.css",
}

# KaTeX's stylesheet refers to these files under fonts/. Only the woff2 build is
# kept; every browser that can run the rest of the UI supports it.
KATEX_FONTS = (
    "KaTeX_AMS-Regular",
    "KaTeX_Caligraphic-Bold",
    "KaTeX_Caligraphic-Regular",
    "KaTeX_Fraktur-Bold",
    "KaTeX_Fraktur-Regular",
    "KaTeX_Main-Bold",
    "KaTeX_Main-BoldItalic",
    "KaTeX_Main-Italic",
    "KaTeX_Main-Regular",
    "KaTeX_Math-BoldItalic",
    "KaTeX_Math-Italic",
    "KaTeX_SansSerif-Bold",
    "KaTeX_SansSerif-Italic",
    "KaTeX_SansSerif-Regular",
    "KaTeX_Script-Regular",
    "KaTeX_Size1-Regular",
    "KaTeX_Size2-Regular",
    "KaTeX_Size3-Regular",
    "KaTeX_Size4-Regular",
    "KaTeX_Typewriter-Regular",
)


def main() -> int:
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    fonts_dir = VENDOR_DIR / "fonts"
    fonts_dir.mkdir(exist_ok=True)
    failed = False
    with httpx.Client(follow_redirects=True, timeout=60.0) as client:
        for name, url in FILES.items():
            try:
                response = client.get(url)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                print(f"{name}: FAILED ({exc})", file=sys.stderr)
                failed = True
                continue
            (VENDOR_DIR / name).write_bytes(response.content)
            print(f"{name}: {len(response.content)} bytes")
        for font in KATEX_FONTS:
            url = f"https://cdnjs.cloudflare.com/ajax/libs/KaTeX/{KATEX_VERSION}/fonts/{font}.woff2"
            try:
                response = client.get(url)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                print(f"fonts/{font}.woff2: FAILED ({exc})", file=sys.stderr)
                failed = True
                continue
            (fonts_dir / f"{font}.woff2").write_bytes(response.content)
            print(f"fonts/{font}.woff2: {len(response.content)} bytes")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
