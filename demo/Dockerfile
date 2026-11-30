# Image for the front-ends (/demo, /varsel, /historikk, /meldinger, /rushvarsel, /rushhistorikk),
# served by nginx. The API image (root Dockerfile) serves the data behind them; the platform
# ingress routes each path prefix to one or the other on the same host, so the pages keep calling
# their APIs by relative path and the SSO cookie stays on one origin.
#
# Build context is demo/: every app builds from its own directory alone. Each vite.config.ts
# writes to ../../disruptions/api/<x>_static, which from /build/demo/<app> is
# /build/disruptions/api/<x>_static.
#
# The six app stages are the same as the root Dockerfile's (the API image still serves the bundles
# until that copy is removed); test_web_image.py fails if the two lists or node images differ.

# ---- Stage 1: build the Vite front-ends -----------------------------------
# Vite 8 needs Node >=20.19 / >=22.12; node:24-slim (the current LTS line) satisfies that.
FROM node:24-slim@sha256:873f586f3794f52281bd039bf02c048a0be08fde619338f9941bad1eb6b34530 AS frontends

RUN mkdir -p /build/disruptions/api

# Deps first (cache-friendly: only re-runs when a lockfile changes), then sources, then build.
WORKDIR /build/demo/reisedemo
COPY reisedemo/package.json reisedemo/package-lock.json ./
RUN npm ci --no-fund --no-audit
COPY reisedemo/ ./
RUN npm run build

WORKDIR /build/demo/avviksvarsel
COPY avviksvarsel/package.json avviksvarsel/package-lock.json ./
RUN npm ci --no-fund --no-audit
COPY avviksvarsel/ ./
RUN npm run build

WORKDIR /build/demo/varselhistorikk
COPY varselhistorikk/package.json varselhistorikk/package-lock.json ./
RUN npm ci --no-fund --no-audit
COPY varselhistorikk/ ./
RUN npm run build

WORKDIR /build/demo/meldinger
COPY meldinger/package.json meldinger/package-lock.json ./
RUN npm ci --no-fund --no-audit
COPY meldinger/ ./
RUN npm run build

WORKDIR /build/demo/togmelding
COPY togmelding/package.json togmelding/package-lock.json ./
RUN npm ci --no-fund --no-audit
COPY togmelding/ ./
RUN npm run build

WORKDIR /build/demo/rushhistorikk
COPY rushhistorikk/package.json rushhistorikk/package-lock.json ./
RUN npm ci --no-fund --no-audit
COPY rushhistorikk/ ./
RUN npm run build

# The commit, served at /varsel/version.txt (no-cache) so the deploy smoke can tell this build from
# the one before. After the builds, so a new commit busts no cached layer.
ARG GIT_SHA
RUN printf '%s\n' "${GIT_SHA}" > /build/disruptions/api/varsel_static/version.txt

# ---- Stage 2: nginx --------------------------------------------------------
# Unprivileged variant: listens on 8080 and runs as uid 101. Its entrypoint renders
# /etc/nginx/templates/*.template into conf.d with envsubst, which is how the environment picks
# its icon set (nginx/default.conf.template).
#
# alpine-slim: no curl, njs, xslt or image-filter modules, none of which this uses. Measured on
# 2026-11-30, the plain alpine image scanned 42 critical and 168 high, this one 7 and 63.
FROM nginxinc/nginx-unprivileged:1.29-alpine-slim@sha256:59678856b05324b7f6371f26eb1520be7fcd8bdc8ab380fc4913db8503e5a842

COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY nginx/swaps-dev.conf nginx/sso-true.conf /etc/nginx/smart-avvik/
# Before 20-envsubst-on-templates.sh; the entrypoint sources only executable *.envsh files.
COPY --chmod=0755 nginx/sso-required.envsh /docker-entrypoint.d/05-sso-required.envsh

# Each bundle at the path its Vite `base` names. /rushvarsel is togmelding's bundle.
COPY --from=frontends /build/disruptions/api/demo_static /srv/smart-avvik/demo
COPY --from=frontends /build/disruptions/api/varsel_static /srv/smart-avvik/varsel
COPY --from=frontends /build/disruptions/api/historikk_static /srv/smart-avvik/historikk
COPY --from=frontends /build/disruptions/api/meldinger_static /srv/smart-avvik/meldinger
COPY --from=frontends /build/disruptions/api/togmelding_static /srv/smart-avvik/rushvarsel
COPY --from=frontends /build/disruptions/api/rushhistorikk_static /srv/smart-avvik/rushhistorikk

# Unset reads as production, as in disruptions/api/deployment.py. The dev release sets "dev".
ENV SMART_AVVIK_ENVIRONMENT=prd
# Gates the SSO pages (nginx/sso-true.conf). Defaults closed; the release sets it from the same
# value as the API's SSO_REQUIRED, so turning SSO off is one flag in both releases.
ENV SSO_REQUIRED=true

EXPOSE 8080
