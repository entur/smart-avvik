# Image for the front-ends (/demo, /varsel, /historikk, /meldinger, /rushvarsel, /rushhistorikk),
# served by nginx. The API image (root Dockerfile) serves the data behind them; the platform
# ingress routes each path prefix to one or the other on the same host, so the pages keep calling
# their APIs by relative path and the SSO cookie stays on one origin.
#
# Build context is demo/, a pnpm workspace: one lockfile for the six apps, each built into its own
# dist/.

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
WORKDIR /build/demo
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY reisedemo/package.json reisedemo/
COPY avviksvarsel/package.json avviksvarsel/
COPY varselhistorikk/package.json varselhistorikk/
COPY meldinger/package.json meldinger/
COPY togmelding/package.json togmelding/
COPY rushhistorikk/package.json rushhistorikk/
RUN pnpm install --frozen-lockfile
COPY . ./
RUN pnpm --filter reisedemo build \
 && pnpm --filter avviksvarsel build \
 && pnpm --filter varselhistorikk build \
 && pnpm --filter meldinger build \
 && pnpm --filter togmelding build \
 && pnpm --filter rushhistorikk build

# The commit, served at /varsel/version.txt (no-cache) so the deploy smoke can tell this build from
# the one before. After the builds, so a new commit busts no cached layer.
ARG GIT_SHA
RUN printf '%s\n' "${GIT_SHA}" > /build/demo/avviksvarsel/dist/version.txt

# ---- Stage 2: nginx --------------------------------------------------------
# Unprivileged variant: listens on 8080 and runs as uid 101. Its entrypoint renders
# /etc/nginx/templates/*.template into conf.d with envsubst, which is how the environment picks
# its icon set (nginx/default.conf.template).
#
# alpine-slim: no curl, njs, xslt or image-filter modules, none of which this uses. Measured on
# 2026-11-30, the plain alpine image scanned 42 critical and 168 high, this one 7 and 63.
FROM nginxinc/nginx-unprivileged:1.31-alpine-slim@sha256:a8cb0f33d51fa107c96fd2bd3a71aaf564ec131e9d2bdf8700944f0ed8b170d7

COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY nginx/swaps-dev.conf nginx/sso-true.conf /etc/nginx/smart-avvik/
# Before 20-envsubst-on-templates.sh; the entrypoint sources only executable *.envsh files.
COPY --chmod=0755 nginx/sso-required.envsh /docker-entrypoint.d/05-sso-required.envsh

# Each bundle at the path its Vite `base` names. /rushvarsel is togmelding's bundle.
COPY --from=frontends /build/demo/reisedemo/dist /srv/smart-avvik/demo
COPY --from=frontends /build/demo/avviksvarsel/dist /srv/smart-avvik/varsel
COPY --from=frontends /build/demo/varselhistorikk/dist /srv/smart-avvik/historikk
COPY --from=frontends /build/demo/meldinger/dist /srv/smart-avvik/meldinger
COPY --from=frontends /build/demo/togmelding/dist /srv/smart-avvik/rushvarsel
COPY --from=frontends /build/demo/rushhistorikk/dist /srv/smart-avvik/rushhistorikk

# Unset reads as production, as in disruptions/api/deployment.py. The dev release sets "dev".
ENV SMART_AVVIK_ENVIRONMENT=prd
# Gates the SSO pages (nginx/sso-true.conf). Defaults closed; the release sets it from the same
# value as the API's SSO_REQUIRED, so turning SSO off is one flag in both releases.
ENV SSO_REQUIRED=true

EXPOSE 8080
