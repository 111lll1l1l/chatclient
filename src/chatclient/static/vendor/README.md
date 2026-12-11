# Vendored browser libraries

The web UI loads these files from the local service, so it works offline and
does not depend on a CDN at runtime. They are third-party code, copied here
unmodified. To update them, edit the versions in `tools/fetch_vendor.py` and run
`uv run python tools/fetch_vendor.py`.

| File | Library | Version | License | Source |
|---|---|---|---|---|
| `marked.min.js` | marked | 15.0.7 | MIT | https://github.com/markedjs/marked |
| `purify.min.js` | DOMPurify | 3.2.4 | Apache-2.0 OR MPL-2.0 | https://github.com/cure53/DOMPurify |
| `highlight.min.js` | highlight.js | 11.11.1 | BSD-3-Clause | https://github.com/highlightjs/highlight.js |
| `github.min.css` | highlight.js theme (GitHub Light) | 11.11.1 | BSD-3-Clause | https://github.com/highlightjs/highlight.js |

Downloads come from cdnjs.cloudflare.com.
