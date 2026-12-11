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

# name -> source URL (pinned versions)
FILES = {
    "marked.min.js": "https://cdnjs.cloudflare.com/ajax/libs/marked/15.0.7/marked.min.js",
    "purify.min.js": "https://cdnjs.cloudflare.com/ajax/libs/dompurify/3.2.4/purify.min.js",
    "highlight.min.js": "https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/highlight.min.js",
    "github.min.css": "https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/styles/github.min.css",
}


def main() -> int:
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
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
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
