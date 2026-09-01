# syntax=docker/dockerfile:1
#
# Single image for all deployments. See docker/compose.yml for a runnable
# example. Build from the repo root:
#   docker build -f docker/Dockerfile -t impostarr:latest .
#
# Transcription backend is a deployment choice (`workers.transcriber` in
# impostarr.yml). The image bundles `whispercpp` (pywhispercpp, a small
# CPU-only manylinux wheel) and `remote`; it deliberately does NOT bundle
# the `whisper` extra.
#
# faster-whisper costs 322 MB of a 614 MB venv on its own -- ctranslate2,
# PyAV (a second copy of ffmpeg, next to the apt one below), onnxruntime
# and tokenizers -- while whispercpp costs 14 MB for the same job. Measured
# on six real episodes from one season, scored with whisper-subs' own
# _match_ratio against their embedded subtitles: both backends picked the
# correct episode 6/6, and whisper-cpp's mean margin over the best wrong
# episode was slightly BETTER (0.267 vs 0.256). Identification quality is
# what this image exists to serve, and it does not pay 322 MB for it.
#
# The cost is real and is not hidden: whisper-cpp ran ~1.6x slower on the
# same audio, and CUDA is gone with ctranslate2. An operator who wants
# faster-whisper back does not need a fork -- add it to `extensions:` in
# impostarr.yml and the overlay venv puts it on sys.path before
# `load_transcriber` runs (main.py), or build an image with `--extra
# whisper`. Non-NVIDIA GPUs were never accelerated here anyway:
# `whisper-cpp`'s Vulkan path needs a source build, and `remote` remains
# the recommendation for a box whose GPU lives elsewhere. See README GPU
# section.

# ---- Stage 1: web build ---------------------------------------------------
FROM node:24-slim AS web

WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# ---- Stage 2: python dependency build -------------------------------------
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS python-builder

# Install into a project-local venv rather than uv's default (which would
# be relative to the source tree layout). This venv holds DEPENDENCIES ONLY
# -- the project itself is installed in the runtime stage, from a wheel, so
# that a source edit cannot invalidate the ~200 MB dependency layer.
ENV UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependency layer: only pyproject.toml/uv.lock invalidate this, so editing
# src/ doesn't force re-resolving/re-downloading dependencies on rebuild.
# The cache mount persists uv's wheel cache across builds (BuildKit-only).
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --extra whispercpp --extra postgres

# manylinux wheels ship their shared objects unstripped -- uvloop, tokenizers,
# numpy, scipy and pillow all carry debug symbols nothing at runtime reads.
# --strip-unneeded keeps the dynamic symbol table every import and dlopen
# needs.
#
# numpy.libs and scipy.libs are EXCLUDED and must stay excluded. auditwheel
# rewrites the vendored libraries it bundles there with patchelf, and GNU
# strip mishandles the segment alignment that leaves behind, producing an
# object that will not load at all:
#   ImportError: libgfortran-...so.5.0.0: ELF load command address/offset
#   not page-aligned
# which takes numpy, and so everything, down with it.
#
# binutils lands in the builder stage only, which is discarded.
RUN apt-get update && apt-get install -y --no-install-recommends binutils \
 && find /app/.venv \( -name '*.so' -o -name '*.so.*' \) \
      -not -path '*/numpy.libs/*' -not -path '*/scipy.libs/*' \
      -exec strip --strip-unneeded {} + \
 && rm -rf /var/lib/apt/lists/*

# The strip filter above is empirical, so prove it here rather than
# discovering a corrupt object at pod-start. Importing is the whole test:
# a mis-stripped shared object fails at load, not at call.
RUN /app/.venv/bin/python -c "\
import numpy, scipy.fftpack, imagehash, pywhispercpp, uvloop, \
       psycopg, PIL, rapidfuzz, xxhash; \
print('strip verified:', float(numpy.ones(3) @ numpy.ones(3)))"

# Project wheel, built OUTSIDE the venv deliberately. `uv sync
# --no-editable` here would rewrite site-packages, and the runtime's
# `COPY /app/.venv` is a single ~200 MB layer -- so every source-only edit
# re-pushed 200 MB of unchanged dependencies. Building a wheel keeps that
# layer byte-identical across source changes; the runtime stage installs
# the wheel as its own ~1 MB layer.
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /wheels

# ---- Stage 3: runtime -------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      mkvtoolnix \
      tesseract-ocr \
      curl \
      gosu \
    && rm -rf /var/lib/apt/lists/*

# `uv` binary is needed at boot: create_app() -> ensure_external_plugins()
# shells out to `uv venv` / `uv pip install` to build the pinned external
# identifier-plugin overlay under /config/plugins/venv.
COPY --from=python-builder /usr/local/bin/uv /usr/local/bin/uv

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin impostarr

WORKDIR /app
# Every COPY sets ownership inline. A trailing `chown -R impostarr:impostarr
# /app` would rewrite the mode of every file under /app and so duplicate the
# whole venv into a second ~200 MB layer -- which is exactly what it did.
COPY --from=python-builder --chown=impostarr:impostarr /app/.venv /app/.venv

# Install the project into the venv as its own small layer. Runs as
# `impostarr` via gosu so the files it writes match the --chown above
# without needing a recursive chown afterwards. The wheel is bind-mounted,
# not copied, so it never becomes a layer of its own.
RUN --mount=type=bind,from=python-builder,source=/wheels,target=/wheels \
    UV_NO_CACHE=1 gosu impostarr uv pip install --python /app/.venv --no-deps /wheels/*.whl

# Not on sys.path -- the wheel installs the package into site-packages, so
# this copy is not how the app loads its code. Kept as the reference copy of
# what the image shipped, which is worth having next to a dev-synced tree.
COPY --chown=impostarr:impostarr src ./src
# _resolve_web_dist() in main.py falls back to ./web/dist relative to cwd
# when it isn't anchored two parents above main.py (which isn't the case
# here: the wheel installs the package into site-packages, not src/).
COPY --from=web --chown=impostarr:impostarr /web/dist ./web/dist
COPY --chmod=755 docker/entrypoint.sh /entrypoint.sh

ENV PATH="/app/.venv/bin:${PATH}" \
    IMPOSTARR_CONFIG=/config/impostarr.yml \
    UV_NO_CACHE=1

VOLUME ["/config", "/assets", "/models", "/media", "/trash"]
EXPOSE 8484

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:8484/api/v1/healthz || exit 1

# Stays root: entrypoint.sh always drops to `impostarr` (optionally
# remapped to PUID/PGID first) via gosu before exec'ing the app — the app
# itself never runs as root. See docker/entrypoint.sh and README.
ENTRYPOINT ["/entrypoint.sh"]
