# Image for the front-ends (/demo, /varsel, /historikk, /meldinger, /rushvarsel, /rushhistorikk),
# served by disruptions/api/web.py on the API's distroless Python base. The API image (root
# Dockerfile) serves the data behind them; the platform ingress routes each path prefix to one or
# the other on the same host, so the pages keep calling their APIs by relative path and the SSO
# cookie stays on one origin.
#
# Build context is the repo root (web.py and its two sibling modules are in disruptions/api), cut
# down by demo/Dockerfile.dockerignore. demo/ is a pnpm workspace: one lockfile for the six apps,
# each built into its own dist/.

# ---- Stage 1: build the Vite front-ends -----------------------------------
# Vite 8 needs Node >=20.19 / >=22.12; node:26-slim (the current LTS line) satisfies that.
FROM node:26-slim@sha256:0266f6c9d930c7e62881a56f737231ea23fc02b0e96703da0784a09032f71389 AS frontends

# pnpm at the version demo/package.json's packageManager pins, through corepack. Node 25+ no
# longer ships corepack, so it comes from npm, pinned.
ENV COREPACK_ENABLE_DOWNLOAD_PROMPT=0
RUN npm install -g corepack@0.36.0 --no-fund --no-audit \
 && corepack enable

# Deps first (cache-friendly: only re-runs when a manifest or the lockfile changes), then sources,
# then one build per app. One RUN, not six: gha-docker's hadolint fails on info-level DL3059.
# The text files are gzipped here, once: web.py serves the .gz beside a file to a browser that
# takes gzip, and compresses nothing per request.
WORKDIR /build/demo
COPY demo/package.json demo/pnpm-lock.yaml demo/pnpm-workspace.yaml ./
COPY demo/reisedemo/package.json reisedemo/
COPY demo/avviksvarsel/package.json avviksvarsel/
COPY demo/varselhistorikk/package.json varselhistorikk/
COPY demo/meldinger/package.json meldinger/
COPY demo/togmelding/package.json togmelding/
COPY demo/rushhistorikk/package.json rushhistorikk/
RUN pnpm install --frozen-lockfile
COPY demo/ ./
RUN pnpm --filter reisedemo build \
 && pnpm --filter avviksvarsel build \
 && pnpm --filter varselhistorikk build \
 && pnpm --filter meldinger build \
 && pnpm --filter togmelding build \
 && pnpm --filter rushhistorikk build \
 && find ./*/dist -type f -size +1k \( -name '*.js' -o -name '*.css' -o -name '*.html' -o -name '*.svg' \
      -o -name '*.json' -o -name '*.webmanifest' \) -exec gzip -9 -k -n {} +

# The commit, served at /varsel/version.txt (no-cache) so the deploy smoke can tell this build from
# the one before. After the builds, so a new commit busts no cached layer.
ARG GIT_SHA
RUN printf '%s\n' "${GIT_SHA}" > /build/demo/avviksvarsel/dist/version.txt

# ---- Stage 2: the web group's Python deps, in a venv -------------------------
# As in the root Dockerfile: python:3.13-slim has the same CPython 3.13 ABI as the distroless
# runtime, and the runtime puts the venv's site-packages on PYTHONPATH.
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS pybuild

COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /bin/
# Bytecode compiled here: the runtime writes none (PYTHONDONTWRITEBYTECODE), so without it every
# start compiles FastAPI and pydantic from source, 30 s at the chart's 0.05 CPU.
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_PREFERENCE=only-system \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --only-group web --no-install-project --no-cache

# ---- Stage 3: the distroless runtime image -----------------------------------
# The API image's base and digest: no shell, runs as non-root (the chart sets uid 101).
FROM gcr.io/distroless/python3-debian13:nonroot@sha256:ea9e345788506e3b546f48ac256f461ab4c98bd08360878ae27fb1ec500304f0

ENV PYTHONPATH=/opt/venv/lib/python3.13/site-packages:/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SMART_AVVIK_WEB_ROOT=/srv/smart-avvik

WORKDIR /app
COPY --from=pybuild /opt/venv /opt/venv
COPY disruptions/api/web.py disruptions/api/sso.py disruptions/api/static_files.py disruptions/api/logging_setup.py ./
# The stdlib and the modules above, compiled once at build time, as the venv is. Root only for
# this step: distroless keeps the stdlib root-owned.
USER 0
RUN ["/usr/bin/python3", "-m", "compileall", "-q", "/usr/lib/python3.13", "/app"]
USER 65532

# Each bundle at the path its Vite `base` names (web.PAGES). /rushvarsel is togmelding's bundle.
COPY --from=frontends /build/demo/reisedemo/dist /srv/smart-avvik/demo
COPY --from=frontends /build/demo/avviksvarsel/dist /srv/smart-avvik/varsel
COPY --from=frontends /build/demo/varselhistorikk/dist /srv/smart-avvik/historikk
COPY --from=frontends /build/demo/meldinger/dist /srv/smart-avvik/meldinger
COPY --from=frontends /build/demo/togmelding/dist /srv/smart-avvik/rushvarsel
COPY --from=frontends /build/demo/rushhistorikk/dist /srv/smart-avvik/rushhistorikk

# Unset reads as production, as in disruptions/api/deployment.py. The dev release sets "dev".
ENV SMART_AVVIK_ENVIRONMENT=prd
# Gates the SSO pages. Defaults closed; the release sets it from the same value as the API's
# SSO_REQUIRED, so turning SSO off is one flag in both releases.
ENV SSO_REQUIRED=true

# Exec form (no shell): the image's ENTRYPOINT is the CPython interpreter.
EXPOSE 8080
CMD ["-m", "uvicorn", "web:app", "--host", "0.0.0.0", "--port", "8080", "--no-server-header"]
