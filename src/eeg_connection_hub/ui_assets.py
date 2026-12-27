# PURPOSE: Serve the zero-build, offline mindfulness UI bundle that ships inside the wheel,
#          plus the strict browser security headers it is served with.
# DEPENDENCIES: importlib.resources (stdlib)
"""Static assets for the bundled local mindfulness UI."""

from __future__ import annotations

from functools import lru_cache
from importlib.resources import files

UI_DIR = files("eeg_connection_hub") / "ui"

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; font-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)

# Sent on every HTTP response from the hub (UI, auth, sessions, health, errors).
BROWSER_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
)

# Request path -> (file inside ui/, Content-Type). An exact allowlist: no path is ever
# joined onto the filesystem, so traversal, encodings and case tricks cannot escape it.
STATIC_ROUTES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/ui": ("index.html", "text/html; charset=utf-8"),
    "/ui/": ("index.html", "text/html; charset=utf-8"),
    "/ui/index.html": ("index.html", "text/html; charset=utf-8"),
    "/ui/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/ui/app.css": ("app.css", "text/css; charset=utf-8"),
    "/ui/vendor/uPlot.iife.min.js": ("vendor/uPlot.iife.min.js", "text/javascript; charset=utf-8"),
    "/ui/vendor/uPlot.min.css": ("vendor/uPlot.min.css", "text/css; charset=utf-8"),
    # Browsers request /favicon.ico on their own even without a <link rel="icon">.
    # Serve the bundled SVG there (and at its own name) so neither request 404s.
    "/favicon.ico": ("favicon.svg", "image/svg+xml"),
    "/ui/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

STATIC_FILES: tuple[str, ...] = tuple(sorted({name for name, _ in STATIC_ROUTES.values()}))


@lru_cache(maxsize=len(STATIC_ROUTES))
def read_asset(name: str) -> bytes:
    """Return the bytes of a bundled UI file (name comes from STATIC_ROUTES only)."""
    target = UI_DIR
    for part in name.split("/"):
        target = target / part
    return target.read_bytes()
