"""How long a browser may keep a static file: the class every static mount uses.

Its own module so the web image (web.py) imports it without main, which pulls in every client
library.
"""

from pathlib import Path

from starlette.staticfiles import StaticFiles

# --- How long a browser may keep a static file ----------------------------------------------
#
# The API mounts /eval with it, and the web image (web.py, demo/Dockerfile) every front-end.
#
# Starlette's StaticFiles sends ETag and Last-Modified but no Cache-Control, and a response with
# neither Cache-Control nor Expires is *heuristically* cacheable: the browser is free to invent a
# freshness lifetime (commonly a tenth of the age since Last-Modified) and skip revalidating
# entirely. For a content-hashed asset that is harmless — a new build has a new filename. For
# index.html it is the whole deployment: the file keeps its name and its <script src> is the only
# thing that names the current bundle, so a stale copy pins the browser to the OLD bundle and the
# deploy never reaches that user.
#
# Not hypothetical. Measured on prd 2026-08-11, minutes after a deploy: the server was serving
# index-BA3KKIi9.js while a browser whose index.html was 40 minutes old was still running
# index-N5X3j20f.js — the pre-fix bundle, with the very bug the deploy had just fixed. It reads
# exactly like a failed deploy, which is the expensive part.
#
# So the two kinds of file get opposite treatment, and the split is the filename, not the type:
#   assets/  — Vite writes ONLY content-hashed names here, so the bytes behind a URL never change.
#              A year, `immutable`, never revalidated. This is where the payload is.
#   anything else — index.html, the PWA's manifest, service worker and icons, /eval's notebooks.
#              `no-cache` does not mean "do not store": it means "ask first". The ETag is already
#              there, so the usual answer is a 304 with no body.
_IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
_REVALIDATE_CACHE_CONTROL = "no-cache"


class _VersionedStaticFiles(StaticFiles):
    """StaticFiles that says how long each file may be kept.

    Use this for every static mount rather than StaticFiles itself; a mount added with the plain
    class silently reverts to heuristic caching, which fails in the one direction nobody checks —
    the page keeps working, it is just the wrong version of it.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Resolved once, and it has to be resolved at all: StaticFiles hands file_response the
        # REALPATH of the file (it resolves symlinks before serving, so a client cannot escape the
        # mount) while `directory` stays exactly as it was passed in. Compare the two unresolved
        # and nothing ever matches — every file, assets included, quietly takes the cautious
        # branch below and the immutable half of this simply never happens. That is precisely how
        # it failed when first written: caught by the tests on macOS, where a temp dir under
        # /var/... resolves to /private/var/..., and it would NOT have shown up in the container.
        self._root = Path(self.directory).resolve()

    def file_response(self, full_path, stat_result, scope, status_code=200):
        # Set on the RESPONSE, deliberately, rather than before the super() call. The base method
        # decides on the spot whether this is a 304 and, if so, returns a NotModifiedResponse built
        # from the headers it had at that moment — so a header added earlier would have to survive
        # that copy (it would: cache-control is in NOT_MODIFIED_HEADERS), while one added here lands
        # on either kind of response. A revalidation that answered without Cache-Control would
        # re-enter heuristic caching on every 304 and quietly undo all of this.
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["cache-control"] = self._cache_control(full_path)
        return response

    def _cache_control(self, full_path) -> str:
        """`immutable` only for a file whose name can never mean different bytes."""
        try:
            relative = Path(full_path).resolve().relative_to(self._root)
        except ValueError:
            # Not under the mount root at all (a symlink out, an odd path). Unknown provenance is
            # not a reason to promise a year of immutability.
            return _REVALIDATE_CACHE_CONTROL
        if relative.parts[:1] == ("assets",):
            return _IMMUTABLE_CACHE_CONTROL
        return _REVALIDATE_CACHE_CONTROL
