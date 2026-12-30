"""Checks for web.py, the front-ends' server, over a temp directory shaped like the image's.

demo/check.sh runs the same rules against the built image; these run without Docker, in the API
suites' loop.

Run: uv run --with fastapi --with httpx python test_web.py  (or pytest)
"""

import asyncio
import gzip
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
_ROOT = Path(_TMP.name)
_BUNDLE = "console.log(1);" * 100
for _page in ("demo", "varsel", "historikk", "meldinger", "rushvarsel", "rushhistorikk"):
    (_ROOT / _page / "assets").mkdir(parents=True)
    (_ROOT / _page / "index.html").write_text(f"<!doctype html><title>{_page}</title>")
    (_ROOT / _page / "assets" / "main-abc123.js").write_text(_BUNDLE)
# As demo/Dockerfile's node stage leaves them: the .gz beside each text file over 1 KiB.
(_ROOT / "varsel" / "assets" / "main-abc123.js.gz").write_bytes(gzip.compress(_BUNDLE.encode()))
(_ROOT / "varsel" / "index.html.gz").write_bytes(gzip.compress(b"<!doctype html><title>gz</title>"))
(_ROOT / "varsel" / "personvern").mkdir()
(_ROOT / "varsel" / "personvern" / "index.html").write_text("personvern")
(_ROOT / "varsel" / "manifest.webmanifest").write_text("{}")
(_ROOT / "varsel" / "favicon.svg").write_text("<svg>prd</svg>")
(_ROOT / "varsel" / "favicon-dev.svg").write_text("<svg>dev</svg>")
os.environ["SMART_AVVIK_WEB_ROOT"] = str(_ROOT)

import web  # reads SMART_AVVIK_WEB_ROOT at import
from starlette.testclient import TestClient

_client = TestClient(web.app, follow_redirects=False)
_SESSION = {"Cookie": "smart_avvik_sso=present"}
_GZIP = {"Accept-Encoding": "gzip"}
_IDENTITY = {"Accept-Encoding": "identity"}


@contextmanager
def _env(**values):
    """Sets (or, for None, unsets) the variables, and puts them back after."""
    saved = {name: os.environ.get(name) for name in values}
    try:
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _raw(path: str, method: str = "GET", headers=()) -> tuple[int, dict]:
    """One request straight into the ASGI app, path exactly as given: httpx (and so TestClient)
    removes dot segments before sending, as a browser does, so it can't send what curl
    --path-as-is can."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "server": ("test", 80),
        "client": ("test", 1),
    }
    sent = []
    requested = []

    async def receive():
        # The body once, then nothing until the response is done: Starlette listens for a
        # disconnect while it sends, and cancels that wait when it is finished.
        if not requested:
            requested.append(True)
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    asyncio.run(web.app(scope, receive, send))
    start = sent[0]
    return start["status"], {k.decode(): v.decode() for k, v in start["headers"]}


def test_health():
    response = _client.get("/health")
    assert response.status_code == 200 and response.text == "ok\n"


def test_assets_are_immutable_and_pages_revalidate():
    with _env(SSO_REQUIRED="false"):
        asset = _client.get("/varsel/assets/main-abc123.js")
        assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
        page = _client.get("/varsel/", headers=_IDENTITY)
        assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
        revalidated = _client.get(
            "/varsel/", headers={**_IDENTITY, "If-None-Match": page.headers["etag"]}
        )
        assert revalidated.status_code == 304 and revalidated.headers["cache-control"] == "no-cache"
        missing = _client.get("/varsel/assets/missing-0000.js")
        assert missing.status_code == 404
        assert "immutable" not in missing.headers.get("cache-control", "")


def test_the_gz_beside_a_file_is_served_to_a_browser_that_takes_gzip():
    with _env(SSO_REQUIRED="false"):
        gz = _client.get("/varsel/assets/main-abc123.js", headers=_GZIP)
        assert gz.headers["content-encoding"] == "gzip"
        assert gz.text == _BUNDLE  # httpx decodes it
        assert gz.headers["content-type"].startswith("text/javascript"), gz.headers["content-type"]
        assert gz.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert gz.headers["vary"] == "Accept-Encoding"
        plain = _client.get("/varsel/assets/main-abc123.js", headers=_IDENTITY)
        assert "content-encoding" not in plain.headers and plain.text == _BUNDLE
        assert plain.headers["vary"] == "Accept-Encoding"
        assert gz.headers["etag"] != plain.headers["etag"]
        refused = _client.get("/varsel/assets/main-abc123.js", headers={"Accept-Encoding": "gzip;q=0"})
        assert "content-encoding" not in refused.headers
        # A directory's index.html too, and its 304 carries no encoding.
        page = _client.get("/varsel/", headers=_GZIP)
        assert page.headers["content-encoding"] == "gzip" and page.headers["cache-control"] == "no-cache"
        again = _client.get("/varsel/", headers={**_GZIP, "If-None-Match": page.headers["etag"]})
        assert again.status_code == 304 and "content-encoding" not in again.headers
        # No .gz, no encoding: nothing is compressed per request.
        other = _client.get("/demo/assets/main-abc123.js", headers=_GZIP)
        assert "content-encoding" not in other.headers


def test_the_manifest_type():
    manifest = _client.get("/varsel/manifest.webmanifest")
    assert manifest.headers["content-type"].startswith("application/manifest+json")


def test_a_directory_redirects_to_its_slash_relatively():
    with _env(SSO_REQUIRED="false"):
        for path in ("/varsel", "/varsel/personvern"):
            response = _client.get(path + "?a=1")
            assert response.status_code == 301, (path, response.status_code)
            assert response.headers["location"] == f"{path}/?a=1", response.headers["location"]
        for path in ("/", "/etc", "/notification-api/v1/journey-alerts"):
            assert _client.get(path).status_code == 404, path


def test_a_dot_segment_is_404_before_the_gate_and_the_redirect():
    with _env(SSO_REQUIRED="true"):
        for path in (
            "/historikk/assets/../",
            "/historikk/assets/../index.html",
            "/demo/./",
            "/varsel/../historikk/",
            # Would be a directory, so a 301 would tell it exists.
            "/varsel/" + "../" * 12 + "etc",
        ):
            status, _ = _raw(path)
            assert status == 404, (path, status)


def test_a_request_with_no_path_is_404():
    status, _ = _raw("*", method="OPTIONS")
    assert status == 404


def test_the_gate_sends_a_signed_out_browser_to_login():
    with _env(SSO_REQUIRED="1"):
        for path in ("/historikk/", "/demo/?from=A&to=B", "/meldinger"):
            response = _client.get(path)
            assert response.status_code == 302, path
            assert response.headers["location"].startswith("/auth/login?next="), path
        location = _client.get("/demo/?from=A&to=B").headers["location"]
        assert location == "/auth/login?next=%2Fdemo%2F%3Ffrom%3DA%26to%3DB", location
        # From the raw path: an encoded `?` in it is not the query's.
        _, headers = _raw("/demo/a%3Fb")
        assert headers["location"] == "/auth/login?next=%2Fdemo%2Fa%253Fb", headers["location"]


def test_the_gate_reads_every_cookie_by_its_exact_name():
    with _env(SSO_REQUIRED="true"):
        for cookie, status in (
            ("smart_avvik_sso=present", 200),
            ("a=1; smart_avvik_sso=present; b=2", 200),
            ("smart_avvik_sso=", 302),
            ("xsmart_avvik_sso=1", 302),
            ("smart_avvik_ssox=1", 302),
        ):
            got = _client.get("/historikk/", headers={"Cookie": cookie}).status_code
            assert got == status, (cookie, got)
        # Two Cookie headers, as HTTP/2 may send them.
        status, _ = _raw("/historikk/", headers=[("cookie", "a=1"), ("cookie", "smart_avvik_sso=x")])
        assert status == 200


def test_the_gate_covers_exactly_the_sso_pages():
    with _env(SSO_REQUIRED="true"):
        gated = {p.lstrip("/") for p in web.sso.PROTECTED_PREFIXES if not p.endswith("-api")}
        for page in web.PAGES:
            status = _client.get(f"/{page}/").status_code
            assert status == (302 if page in gated else 200), (page, status)
            # The bundles need no session.
            assert _client.get(f"/{page}/assets/main-abc123.js").status_code == 200, page


def test_sso_required_off_serves_the_gated_pages():
    with _env(SSO_REQUIRED="false"):
        assert _client.get("/historikk/").status_code == 200
    with _env(SSO_REQUIRED=None):
        assert _client.get("/historikk/").status_code == 200


def test_dev_serves_its_icons_under_the_prd_names():
    with _env(SSO_REQUIRED="false", SMART_AVVIK_ENVIRONMENT="prd"):
        assert _client.get("/varsel/favicon.svg").text == "<svg>prd</svg>"
    with _env(SSO_REQUIRED="false", SMART_AVVIK_ENVIRONMENT="dev"):
        dev = _client.get("/varsel/favicon.svg")
        assert dev.text == "<svg>dev</svg>" and dev.headers["cache-control"] == "no-cache"


def _run():
    tests = sorted(
        (name, fn) for name, fn in globals().items() if name.startswith("test_") and callable(fn)
    )
    for name, fn in tests:
        fn()
        print(f"  ok  {name}")
    print(f"\n{len(tests)} web checks passed.")


if __name__ == "__main__":
    _run()
