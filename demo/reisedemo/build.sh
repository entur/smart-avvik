#!/usr/bin/env bash
#
# Build the journey-prediction demo UI into dist/ (gitignored), for a local look at the production
# bundle. demo/Dockerfile does the same build for deploys. For development, `npm run dev` serves the
# page with its API proxied to the app on :8000. Requires node >= 20.
set -euo pipefail
cd "$(dirname "$0")"

npm install --no-fund --no-audit
npm run build
