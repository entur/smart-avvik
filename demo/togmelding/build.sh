#!/usr/bin/env bash
#
# Build the Togmeldingen page into disruptions/api/togmelding_static/ (gitignored — the image
# builds it in the node stages of demo/Dockerfile and the root Dockerfile; this is for
# local dev).
set -euo pipefail
cd "$(dirname "$0")"

npm install --no-fund --no-audit
npm run build
