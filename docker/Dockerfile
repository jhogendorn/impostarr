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

# ---- Base image versions --------------------------------------------------
# Defaults float on the stable series so a dev build tracks upstream; CI
# passes --build-arg to lock each one (e.g. PYTHON_VERSION=3.12.11,
# NODE_VERSION=24.7.0, UV_VERSION=0.8.4). Two of these tie stages to each
# other, which is why they live here rather than inline in each FROM:
#   PYTHON_VERSION -- python-builder and runtime are the SAME python image.
#     The venv built in one is copied into the other, which is only sound
#     when /usr/local/bin/python3.x is the same interpreter on both sides.
#   DEBIAN_VERSION -- gitsrc and the python images share a release. The git
#     binaries copied out of gitsrc link against that release's libraries.
ARG PYTHON_VERSION=3.12
ARG DEBIAN_VERSION=bookworm
ARG NODE_VERSION=24
ARG UV_VERSION=latest

# ---- Stage 0: git, for the parts of it we actually need -------------------
# Debian's `git` hard-depends on perl, because git-send-email, git-svn and
# interactive-add are perl scripts. Installing it costs ~90 MB: git 43.8 MB
# plus libperl5.36 28.2 and perl-modules-5.36 17.4. pip needs none of that
# -- it clones over https, and clone/fetch/checkout are C builtins in the
# single `git` binary, with `git-remote-http` as the transport helper. This
# stage assembles just those under /out, laid out exactly as they land in
# the runtime (symlinks included -- COPY preserves them), so the runtime
# brings them across in one COPY, ~7 MB. `git-remote-https` is how git
# names the helper it dispatches an https:// URL to; Debian ships it as
# this same symlink.
FROM debian:${DEBIAN_VERSION}-slim AS gitsrc
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /out/usr/bin /out/usr/lib/git-core /out/usr/share/git-core \
 && cp /usr/lib/git-core/git /usr/lib/git-core/git-remote-http /out/usr/lib/git-core/ \
 && cp -r /usr/share/git-core/templates /out/usr/share/git-core/ \
 && ln -s /usr/lib/git-core/git /out/usr/bin/git \
 && ln -s git-remote-http /out/usr/lib/git-core/git-remote-https

# ---- Stage 1: web build ---------------------------------------------------
FROM node:${NODE_VERSION}-slim AS web

WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# ---- Stage 2: python dependency build -------------------------------------
# uv comes from its own release image, not the uv:pythonX.Y-* bundle, so
# this stage is built on the very same python image as the runtime (see
# PYTHON_VERSION above). It lands at /usr/local/bin/uv, where the runtime's
# wheel-install step bind-mounts it from.
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uvsrc
FROM python:${PYTHON_VERSION}-slim-${DEBIAN_VERSION} AS python-builder
COPY --from=uvsrc /uv /usr/local/bin/uv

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
    uv sync --frozen --no-dev --no-install-project --compile-bytecode \
        --extra whispercpp --extra postgres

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

# Python cannot be tree-shaken statically -- imports are dynamic, and this
# codebase leans on that (entry points, the plugin loader) -- so this is the
# safe approximation: delete subtrees nothing imports, then prove it below
# by running the real code path.
#
# tests/: no library imports its own test suite at runtime. 50 dirs, 32 MB.
#
# scipy: imagehash.phash is the ONLY scipy caller here, and it needs just
# scipy.fftpack (imagehash/__init__.py's `import scipy.fftpack`). The
# subpackages below are unreachable from it. This cannot change a hash
# value -- the DCT code is untouched, only unrelated files are removed --
# so the failure mode is a loud ImportError, never silent phash-corpus
# drift. If a future dependency does need one of these, delete it from the
# list rather than working around the import error.
RUN find /app/.venv -type d -name tests -prune -exec rm -rf {} + \
 && cd /app/.venv/lib/python3.*/site-packages/scipy \
 && rm -rf stats sparse optimize spatial io signal interpolate ndimage \
       integrate cluster odr constants datasets misc

# The strip filter and the prune list above are both empirical, so prove
# them here rather than discovering the breakage at pod-start. Importing
# catches a mis-stripped shared object (those fail at load, not at call);
# computing a phash catches an over-eager prune, and pins the exact value
# the stored phash corpus is built from.
RUN /app/.venv/bin/python -c "\
import numpy, scipy.fftpack, imagehash, pywhispercpp, uvloop, \
       psycopg, PIL, rapidfuzz, xxhash; \
from PIL import Image; \
h = str(imagehash.phash(Image.fromarray(numpy.arange(64*64, dtype=numpy.uint8).reshape(64, 64)))); \
assert h == 'aa00000000000000', 'phash changed: ' + h; \
print('strip + prune verified; phash', h)"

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
FROM python:${PYTHON_VERSION}-slim-${DEBIAN_VERSION} AS runtime

# `uv` is deliberately NOT copied into this stage. It is a build-time tool
# only -- `uv sync`/`uv build` in the builder, and the wheel install below,
# which bind-mounts it so it costs no layer. The boot-time plugin overlay
# uses stdlib venv + pip instead: pip comes free with the base image's
# `ensurepip`, where uv would cost a 49.7 MB static binary (~29 MB
# compressed) to be a faster resolver for a job that runs once per spec
# change. See plugins/loader.py.
#
# libcurl3-gnutls is for git-remote-http (copied in below), which links
# libcurl-gnutls.so.4 -- not libcurl4, the OpenSSL build. Installed through
# apt so its own dependencies are declared rather than hand-copied. No
# `curl` binary: the HEALTHCHECK probes with the interpreter's urllib.
#
# Docs and the package cache are stripped in the same layer -- a later RUN
# could not reclaim them, since layers only add. `! -name copyright` keeps
# the Debian licence files, which a redistributed image should carry.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      mkvtoolnix \
      tesseract-ocr \
      gosu \
      libcurl3-gnutls \
    && find /usr/share/doc -type f ! -name copyright -delete \
    && find /usr/share/man /usr/share/info -type f -delete \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/* /var/cache/debconf/*

# git for ensure_external_plugins: extensions.sources advertises
# `git+https://...@tag#subdirectory=...` specs and pip shells out to git for
# those, so without this the documented capability fails at runtime. Only
# the C binaries come across -- see the gitsrc stage for why.
#
# `ldd` proves every NEEDED entry of both binaries resolves against this
# image's libraries. `git --version` alone does not: it never loads the
# transport helper, and that is the one with the libcurl dependency.
COPY --from=gitsrc /out/ /
RUN ldd /usr/lib/git-core/git /usr/lib/git-core/git-remote-http | { ! grep 'not found'; } \
 && git --version

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin impostarr

WORKDIR /app
# Every COPY sets ownership inline. A trailing `chown -R impostarr:impostarr
# /app` would rewrite the mode of every file under /app and so duplicate the
# whole venv into a second ~200 MB layer -- which is exactly what it did.
COPY --from=python-builder --chown=impostarr:impostarr /app/.venv /app/.venv

# Install the project into the venv as its own small layer. Runs as
# `impostarr` via gosu so the files it writes match the --chown above
# without needing a recursive chown afterwards. The wheel is bind-mounted,
# not copied, so it never becomes a layer of its own. --compile-bytecode
# matches the dependency sync above: without it the project's own .pyc
# files get written at first import, into every container's writable layer.
RUN --mount=type=bind,from=python-builder,source=/wheels,target=/wheels \
    --mount=type=bind,from=python-builder,source=/usr/local/bin/uv,target=/usr/local/bin/uv \
    UV_NO_CACHE=1 gosu impostarr uv pip install --python /app/.venv --no-deps \
        --compile-bytecode /wheels/*.whl

# _resolve_web_dist() in main.py falls back to ./web/dist relative to cwd
# when it isn't anchored two parents above main.py (which isn't the case
# here: the wheel installs the package into site-packages, not src/).
COPY --from=web --chown=impostarr:impostarr /web/dist ./web/dist
COPY --chmod=755 docker/entrypoint.sh /entrypoint.sh

ENV PATH="/app/.venv/bin:${PATH}" \
    IMPOSTARR_CONFIG=/config/impostarr.yml

VOLUME ["/config", "/assets", "/models", "/media", "/trash"]
EXPOSE 8484

# urlopen raises on any non-2xx or on connection refused, so a failed probe
# is a non-zero exit with no shell involved.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8484/api/v1/healthz', timeout=4)"]

# Stays root: entrypoint.sh always drops to `impostarr` (optionally
# remapped to PUID/PGID first) via gosu before exec'ing the app — the app
# itself never runs as root. See docker/entrypoint.sh and README.
ENTRYPOINT ["/entrypoint.sh"]
