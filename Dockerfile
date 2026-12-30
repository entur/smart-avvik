# Image for the /disruptions API.
#
# The front-ends (/demo, /varsel, /historikk, /rushhistorikk, /meldinger, /rushvarsel) are not in
# this image: demo/Dockerfile builds them into their own image (web.py), and the ingress routes their
# prefixes there. The one static surface left here is /eval, whose marimo snapshots run BigQuery
# under a developer's ADC, so they are rendered offline and committed under
# disruptions/api/eval_static/ (see export_eval.sh).
#
# Build context is the repo root; .dockerignore keeps everything but disruptions/api out of it.
#
# Runtime base is distroless (Entur Golden Path for Python; see entur/ai
# guides/reference/docker.md). It ships only glibc + the CPython 3.13 runtime —
# no shell, apt, perl, tar, coreutils or util-linux — which removes the bulk of
# the base-image CVEs that a full Debian userland (python:3.13-slim) drags in,
# and it runs as non-root by default. Python deps are therefore installed into a
# venv in a slim builder stage and copied in; the distroless interpreter runs
# them via PYTHONPATH. Reference: entur/epimetheus uses the same pattern.

# ---- Stage 1: install the Python deps into a venv -------------------------
# Built on python:3.13-slim (Debian trixie, same CPython 3.13 ABI as the
# distroless runtime below) so the wheels copied across are binary-compatible.
# The venv is self-contained under /opt/venv; the runtime stage puts its
# site-packages on PYTHONPATH rather than using the venv's own interpreter.
FROM python:3.13-slim AS pybuild

# uv for fast installs (project convention; see CLAUDE.md). only-system pins uv to
# the image's CPython so the venv is 3.13 (never a uv-downloaded interpreter).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
ENV UV_LINK_MODE=copy \
    UV_PYTHON_PREFERENCE=only-system \
    UV_PROJECT_ENVIRONMENT=/opt/venv

# The `api` dependency group at the versions in uv.lock, which are the versions CI tests and
# Dependabot updates. --only-group leaves out the notebook stack in [project.dependencies], and
# --no-install-project the project itself. --locked fails the build when uv.lock is out of date
# with pyproject.toml; --frozen would ship an image without a newly declared package.
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --only-group api --no-install-project --no-cache

# ---- Stage 2: the distroless runtime image --------------------------------
# main.py loads its sibling *.sql files (and eval_static/) via Path(__file__).parent,
# so they must sit next to main.py in the image (WORKDIR /app below).
FROM gcr.io/distroless/python3-debian13:nonroot@sha256:ea9e345788506e3b546f48ac256f461ab4c98bd08360878ae27fb1ec500304f0

# Run the copied venv's packages on the image's own CPython 3.13. /app is on the
# path too so `uvicorn main:app` can import main.py.
ENV PYTHONPATH=/opt/venv/lib/python3.13/site-packages:/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Python deps (installed in stage 1).
COPY --from=pybuild /opt/venv /opt/venv

# App code + *.sql + the committed eval_static/ snapshots.
COPY disruptions/api/ .

# The commit this image was built from (ci.yml passes `GIT_SHA=${{ github.sha }}`). /ready reports
# it as `version`, which is how the deploy smoke tells the new pod from the old one under
# RollingUpdate. After every COPY, so a new commit busts no cached layer. A build without the arg (local) gets
# an empty value, which /ready reports as null.
ARG GIT_SHA
ENV GIT_SHA=${GIT_SHA}

# The Helm chart routes traffic to 8080. Single worker on purpose: the app keeps
# an in-process cache and one background poller thread, so multiple workers would
# mean duplicate pollers and unshared caches.
#
# Exec form (distroless has no shell): the image's ENTRYPOINT is the CPython
# interpreter, so this runs `python -m uvicorn ...`. The port is fixed to 8080
# rather than expanding $PORT (no shell to expand it); nothing in the deploy
# overrides it.
EXPOSE 8080
CMD ["-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
