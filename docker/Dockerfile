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
# PyAV (a second copy of ffmpeg, next to the one copied in below), onnxruntime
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

# ---- Stage 0b: ffmpeg, as the closure of what its two binaries load -------
# `apt-get install ffmpeg` costs ~445 MB in the runtime. Measured on the
# result: the shared-library closure of ffmpeg + ffprobe -- every file the
# loader resolves for them, transitively -- is 213 files, 40 MB. The rest
# is dependencies apt must install but the binaries never load: 150 MB of
# Mesa DRI drivers + LLVM + z3 exist only because libavdevice links SDL2,
# SDL2 links libGL, and Mesa dlopens its drivers when something opens a GL
# context, which decoding to a file never does. Docs, locales, fonts and
# dpkg metadata make up most of the remainder.
#
# This stage is FROM the runtime's own python image so "already in the
# base" means the same bytes on both sides; those files are subtracted so
# libc, libstdc++ and friends are not copied over themselves. What ldd
# cannot see is anything loaded by dlopen at run time: Mesa and VA-API
# drivers, frei0r/LADSPA filter plugins, fontconfig data for subtitle
# burn-in. None is on this code's path (assets/extract.py: probe, audio
# decode, subtitle stream extract, frame decode), and the runtime proves
# that path below rather than trusting this comment.
#
# Package versions and security fixes still come from Debian: a base
# rebuild re-runs the install here exactly as it did in the runtime.
FROM python:${PYTHON_VERSION}-slim-${DEBIAN_VERSION} AS ffmpegsrc
RUN <<'EOF'
set -eu
find /usr -xdev \( -type f -o -type l \) | sort > /tmp/base-files
apt-get update
apt-get install -y --no-install-recommends ffmpeg
# ldd is transitive. Paths are normalised to /usr/lib so nothing lands on
# the runtime's /lib -> /usr/lib symlink, and every symlink chain
# (libfoo.so.1 -> libfoo.so.1.2.3) is followed so both ends come across.
{
  for b in /usr/bin/ffmpeg /usr/bin/ffprobe; do
    echo "$b"
    ldd "$b" | awk '/=>/ {print $3}'
  done
} | while read -r p; do
  p=$(printf '%s' "$p" | sed 's#^/lib/#/usr/lib/#')
  while [ -L "$p" ]; do
    echo "$p"
    t=$(readlink "$p")
    case "$t" in /*) p="$t" ;; *) p="$(dirname "$p")/$t" ;; esac
    p=$(printf '%s' "$p" | sed 's#^/lib/#/usr/lib/#')
  done
  echo "$p"
done | sort -u > /tmp/closure
comm -23 /tmp/closure /tmp/base-files > /tmp/copy-list
mkdir /out
tar -cf - -T /tmp/copy-list 2>/dev/null | tar -xf - -C /out
echo "ffmpeg closure: $(wc -l < /tmp/closure) paths, $(wc -l < /tmp/copy-list) not in base, $(du -sh /out | cut -f1)"
EOF

# ---- Stage 1: web build ---------------------------------------------------
FROM node:${NODE_VERSION}-slim AS web

WORKDIR /web
# The cache mount keeps npm's download cache across builds, the same as
# uv's below, so a lockfile change re-downloads only what changed.
COPY web/package.json web/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci
COPY web/ ./
RUN npm run build

# ---- Stage 2: python build ------------------------------------------------
# uv comes from its own release image, not the uv:pythonX.Y-* bundle, so
# this stage is built on the very same python image as the runtime (see
# PYTHON_VERSION above). uv never reaches the runtime.
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uvsrc
FROM python:${PYTHON_VERSION}-slim-${DEBIAN_VERSION} AS python-builder
COPY --from=uvsrc /uv /usr/local/bin/uv

# Two trees come out of this stage, and the runtime copies each as its own
# layer:
#   /venv  DEPENDENCIES ONLY, ~200 MB, changes only when uv.lock does.
#   /app   the project itself, ~1 MB, changes on every source edit.
# Nothing after the dependency steps touches /venv, so a source edit leaves
# the runtime's /venv layer byte-identical and re-pushes only /app.
ENV UV_PROJECT_ENVIRONMENT=/venv

WORKDIR /src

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
 && find /venv \( -name '*.so' -o -name '*.so.*' \) \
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
RUN find /venv -type d -name tests -prune -exec rm -rf {} + \
 && cd /venv/lib/python3.*/site-packages/scipy \
 && rm -rf stats sparse optimize spatial io signal interpolate ndimage \
       integrate cluster odr constants datasets misc

# The strip filter and the prune list above are both empirical, so prove
# them here rather than discovering the breakage at pod-start. Importing
# catches a mis-stripped shared object (those fail at load, not at call);
# computing a phash catches an over-eager prune, and pins the exact value
# the stored phash corpus is built from.
RUN /venv/bin/python -c "\
import numpy, scipy.fftpack, imagehash, pywhispercpp, uvloop, \
       psycopg, PIL, rapidfuzz, xxhash; \
from PIL import Image; \
h = str(imagehash.phash(Image.fromarray(numpy.arange(64*64, dtype=numpy.uint8).reshape(64, 64)))); \
assert h == 'aa00000000000000', 'phash changed: ' + h; \
print('strip + prune verified; phash', h)"

# The project is installed to /app/pkg with --target: a flat tree of the
# packages plus their dist-info (so entry points resolve through
# importlib.metadata) that is separate from /venv rather than a rewrite of
# its site-packages. The .pth file is all the venv knows about it, and it
# is written BEFORE src is copied so it lives in the stable dependency
# layer. The import check runs from / so cwd cannot supply the package.
#
# /app/pkg, not /app: uvicorn puts its cwd (/app, the runtime WORKDIR) on
# sys.path, and a dist-info reachable twice makes the court loader refuse
# the "multiple distributions" ambiguity. One level down also puts main.py
# at the repo's src/impostarr/main.py depth, so _resolve_web_dist() finds
# /app/web/dist by its anchored path.
RUN /venv/bin/python -c "\
import pathlib, sysconfig; \
pathlib.Path(sysconfig.get_path('purelib'), 'impostarr-app.pth').write_text('/app/pkg')"

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /venv --no-deps --compile-bytecode --link-mode=copy \
        --target /app/pkg . \
 && cd / && /venv/bin/python -c "\
import impostarr, importlib.metadata as m; \
eps = m.entry_points(group='impostarr.experts'); \
assert eps, 'no impostarr.experts entry points visible through the .pth'; \
print('app layout verified;', len(eps), 'experts')"

# The UI joins the same tree here rather than in the runtime, so /app
# crosses to the runtime as ONE copy. _resolve_web_dist() in main.py
# anchors at parents[2] of main.py, which for /app/pkg/impostarr/main.py is
# /app -- the repo's own geometry, where src/impostarr/main.py sits two
# below web/dist -- so this resolves without the cwd fallback.
COPY --from=web /web/dist /app/web/dist

# ---- Stage 3: runtime -------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-${DEBIAN_VERSION} AS runtime

# `uv` is deliberately NOT in this stage. It is a build-time tool only. The
# boot-time plugin overlay uses stdlib venv + pip instead: pip comes free
# with the base image's `ensurepip`, where uv would cost a 49.7 MB static
# binary (~29 MB compressed) to be a faster resolver for a job that runs
# once per spec change. See plugins/loader.py.
#
# libcurl3-gnutls is for git-remote-http (copied in below), which links
# libcurl-gnutls.so.4 -- not libcurl4, the OpenSSL build. Installed through
# apt so its own dependencies are declared rather than hand-copied. No
# `curl` binary: the HEALTHCHECK probes with the interpreter's urllib. No
# `gosu`: entrypoint.sh drops privileges with util-linux's setpriv, which
# the base image already carries. No `ffmpeg`: it arrives from the
# ffmpegsrc stage below as the closure of what its binaries load.
#
# mkvtoolnix and tesseract-ocr are commented out, not deleted. Nothing
# invokes them today -- the only external binaries the code runs are
# ffmpeg and ffprobe (assets/extract.py) -- and they were here for the
# PGS/VobSub OCR path the PoC cut (the subs-llm expert abstains on image
# subs). When OCR lands it will want pytesseract and OpenCV, whose own apt
# dependencies bring most of this weight back, so that work belongs in a
# separate worker image rather than here. Until then these two lines cost
# ~65 MB uncompressed for nothing.
#
# Docs and the package cache are stripped in the same layer -- a later RUN
# could not reclaim them, since layers only add. `! -name copyright` keeps
# the Debian licence files, which a redistributed image should carry.
RUN apt-get update && apt-get install -y --no-install-recommends \
      # mkvtoolnix \
      # tesseract-ocr \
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

# ffmpeg + ffprobe and their library closure -- see the ffmpegsrc stage.
# The check below runs the four operations assets/extract.py performs,
# with its argument lists, on a file synthesised from lavfi sources, so a
# library the closure missed fails the build here rather than the first
# job. ldconfig first: the copied libraries are not in the loader cache.
COPY --from=ffmpegsrc /out/ /
RUN <<'EOF'
set -eu
ldconfig
ldd /usr/bin/ffmpeg /usr/bin/ffprobe | { ! grep 'not found'; }
cd /tmp
printf '1\n00:00:00,000 --> 00:00:01,000\nclosure check\n' > t.srt
ffmpeg -v error -y -f lavfi -i testsrc=size=96x64:rate=5 \
    -f lavfi -i sine=frequency=440:sample_rate=48000 -i t.srt -t 1 \
    -c:v libx264 -preset ultrafast -c:a aac -c:s srt t.mkv
ffprobe -v quiet -print_format json -show_format -show_streams t.mkv | grep -c '"codec_name"' | grep -qx 3
ffmpeg -v error -y -ss 0 -t 1 -i t.mkv -vn -ac 1 -ar 16000 t.wav
ffmpeg -v error -y -i t.mkv -map 0:s:0 -c:s srt o.srt
ffmpeg -v error -y -ss 0.2 -i t.mkv -frames:v 1 \
    -vf scale=w=480:h=-2:force_original_aspect_ratio=decrease -q:v 3 t.jpg
grep -q 'closure check' o.srt
rm -f t.srt t.mkv t.wav o.srt t.jpg
echo "ffmpeg closure verified: $(ffmpeg -version | head -1)"
EOF

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin impostarr

# Every COPY sets ownership inline. A trailing `chown -R` would rewrite the
# mode of every file it touched and so duplicate the whole venv into a
# second ~200 MB layer -- which is exactly what it did.
#
# Two layers from the builder, most stable first: /venv changes only with
# uv.lock; /app (the project under pkg/, the UI under web/dist) is ~1.5 MB
# and changes with any source or UI edit. Nothing in the runtime writes
# into either.
#
# Every destination sits directly under /, and WORKDIR comes after, so no
# layer adds an entry to a directory another layer created. BuildKit
# records a parent directory's changed mtime in the layer that changed it,
# which makes such a layer's digest depend on build time, not content --
# measured: an unchanged web/dist copied into a pre-existing /app got a new
# digest on every rebuild.
COPY --from=python-builder --chown=impostarr:impostarr /venv /venv
COPY --from=python-builder --chown=impostarr:impostarr /app /app
COPY --chmod=755 docker/entrypoint.sh /entrypoint.sh

WORKDIR /app

ENV PATH="/venv/bin:${PATH}" \
    IMPOSTARR_CONFIG=/config/impostarr.yml

# No VOLUME directive. For every declared path a `docker run` did not
# mount, Docker creates an anonymous volume and orphans it on `docker rm`,
# and it protects nothing that a `-v` mount does not. The mount points are
# documented in docker/compose.yml and README.
# VOLUME ["/config", "/assets", "/models", "/media", "/trash"]
EXPOSE 8484

# urlopen raises on any non-2xx or on connection refused, so a failed probe
# is a non-zero exit with no shell involved.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8484/api/v1/healthz', timeout=4)"]

# Stays root: entrypoint.sh always drops to `impostarr` (optionally
# remapped to PUID/PGID first) via setpriv before exec'ing the app — the
# app itself never runs as root. See docker/entrypoint.sh and README.
ENTRYPOINT ["/entrypoint.sh"]
