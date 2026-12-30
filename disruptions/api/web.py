"""The front-ends' server: the web image (demo/Dockerfile), release `smart-avvik-web`.

It serves the six Vite bundles at their bases, which the ingress routes to this release (the API
serves every other path). The rules come from the API's own modules, not copies of them:

- cache policy: static_files._VersionedStaticFiles (`assets/` immutable, every other file
  `no-cache`, and an asset's 404 never marked immutable);
- the SSO page gate: sso.PROTECTED_PREFIXES, sso.required() and the session cookie's name. It
  sees only that a cookie exists: the web release has no session secret. A stale or forged cookie
  gets the page shell, whose API calls answer 401 and clear it (sso._gate), so the next page load
  goes to login;
- logging: logging_setup, JSON on stdout with the /health probe muted.

Compression is done at build time (demo/Dockerfile gzips the text files): a browser that takes
gzip gets the .gz beside the file, and no request pays for compressing.

Redirects carry a relative Location: behind the ingress, the request's own scheme and host are
wrong. Run: uvicorn web:app (SMART_AVVIK_WEB_ROOT names the bundles' directory).
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlencode

import logging_setup  # noqa: F401  (import side effect: JSON logging on stdout)
import sso
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send
from static_files import _VersionedStaticFiles

# Each app's Vite `base`, which is also its directory under the root (test_web_image.py pins both
# against demo/Dockerfile and the vite configs).
PAGES = ("demo", "varsel", "historikk", "meldinger", "rushvarsel", "rushhistorikk")

# dev serves its own icon set under the prd names, so a dev install can't be mistaken for prd on a
# home screen or in a notification. make_icons.py writes both sets.
DEV_ICONS = {
    "/varsel/icons/pwa-192.png": "/varsel/icons/pwa-192-dev.png",
    "/varsel/icons/pwa-512.png": "/varsel/icons/pwa-512-dev.png",
    "/varsel/icons/pwa-512-maskable.png": "/varsel/icons/pwa-512-maskable-dev.png",
    "/varsel/icons/apple-touch-icon-180.png": "/varsel/icons/apple-touch-icon-180-dev.png",
    "/varsel/favicon.svg": "/varsel/favicon-dev.svg",
    "/varsel/favicon-32.png": "/varsel/favicon-dev-32.png",
    "/varsel/favicon-16.png": "/varsel/favicon-dev-16.png",
}

# The gated apps: the page entries of sso.PROTECTED_PREFIXES ("/historikk"), not their APIs.
_GATED_PAGES = tuple(p.lstrip("/") for p in sso.PROTECTED_PREFIXES if not p.endswith("-api"))


def _is_dev() -> bool:
    return os.environ.get("SMART_AVVIK_ENVIRONMENT", "").strip().lower() == "dev"


def _is_gated_page(path: str) -> bool:
    """A page of an SSO-gated app. Its assets are not: the bundles need no session."""
    parts = path.split("/", 3)
    if parts[1] not in _GATED_PAGES:
        return False
    return not (len(parts) > 2 and parts[2] == "assets")


def _has_dot_segment(path: str) -> bool:
    """`.` or `..` in the path. StaticFiles resolves them only after the gate has looked, so
    /historikk/assets/../ would pass the gate as an asset and serve the page. Browsers remove dot
    segments before they send, so only a hand-made request has one."""
    return any(segment in (".", "..") for segment in path.split("/"))


def _with_query(path: str, scope: Scope) -> str:
    query = scope.get("query_string", b"").decode("latin-1")
    return path + (f"?{query}" if query else "")


def _login_redirect(scope: Scope) -> Response:
    """To login and back, the page's query inside `next` (sso._safe_next takes it as it is). From
    the raw path, so an encoded `?` or `%` in it stays encoded."""
    raw = scope.get("raw_path")
    path = raw.decode("latin-1") if raw else scope["path"]
    return RedirectResponse(
        f"/auth/login?{urlencode({'next': _with_query(path, scope)})}", status_code=302
    )


def _cookie_names(scope: Scope) -> set[str]:
    """The names of the request's cookies that have a value."""
    names = set()
    for key, value in scope.get("headers", []):
        if key == b"cookie":
            for part in value.decode("latin-1").split(";"):
                name, _, cookie = part.strip().partition("=")
                if cookie:
                    names.add(name)
    return names


def _accepts_gzip(scope: Scope) -> bool:
    for key, value in scope.get("headers", []):
        if key == b"accept-encoding":
            for token in value.decode("latin-1").lower().split(","):
                coding, _, params = token.strip().partition(";")
                if coding.strip() == "gzip" and params.replace(" ", "") not in ("q=0", "q=0.0"):
                    return True
    return False


class _PageFiles(_VersionedStaticFiles):
    """One app's bundle, with the cache policy, served from the .gz beside a file when the browser
    takes gzip."""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        gz = f"{full_path}.gz"
        if not os.path.isfile(gz):
            return super().file_response(full_path, stat_result, scope, status_code)
        if _accepts_gzip(scope):
            # Starlette types foo.js.gz by its inner extension, so the content type stays the
            # file's own. The .gz has its own ETag, so the two encodings never share one.
            response = super().file_response(gz, os.stat(gz), scope, status_code)
            response.headers["cache-control"] = self._cache_control(full_path)
            if response.status_code != 304:
                response.headers["content-encoding"] = "gzip"
        else:
            response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["vary"] = "Accept-Encoding"
        return response


class _PageRouting:
    """Everything in front of the static mounts, in this order: dot segments, the SSO page gate,
    the dev icon swap and the trailing-slash redirect. Pure ASGI, so no response passes through a
    buffer."""

    def __init__(self, app: ASGIApp, root: Path) -> None:
        self.app = app
        self.root = root.resolve()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if not path.startswith("/") or _has_dot_segment(path):
            # `OPTIONS *` has no path to route; a dot segment is never a browser's.
            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            return
        if sso.required() and _is_gated_page(path) and sso._COOKIE_NAME not in _cookie_names(scope):
            await _login_redirect(scope)(scope, receive, send)
            return
        if _is_dev() and path in DEV_ICONS:
            scope = dict(scope, path=DEV_ICONS[path], raw_path=DEV_ICONS[path].encode())
        elif not path.endswith("/") and self._is_page_dir(path):
            # /varsel and /varsel/personvern are directories: their pages are at the slash.
            await RedirectResponse(_with_query(path + "/", scope), status_code=301)(
                scope, receive, send
            )
            return
        await self.app(scope, receive, send)

    def _is_page_dir(self, path: str) -> bool:
        """A directory inside one of the apps, never anything outside them (a symlink out)."""
        if path.split("/", 2)[1] not in PAGES:
            return False
        try:
            target = (self.root / path.lstrip("/")).resolve()
        except (OSError, ValueError):
            return False
        return target.is_relative_to(self.root) and target.is_dir()


async def _health(_request) -> Response:
    return PlainTextResponse("ok\n")


_ROOT = Path(os.environ.get("SMART_AVVIK_WEB_ROOT", "/srv/smart-avvik"))

app = Starlette(
    routes=[
        Route("/health", _health, methods=["GET", "HEAD"]),
        *(
            Mount(f"/{page}", app=_PageFiles(directory=_ROOT / page, html=True), name=page)
            for page in PAGES
        ),
    ]
)
app.add_middleware(_PageRouting, root=_ROOT)
