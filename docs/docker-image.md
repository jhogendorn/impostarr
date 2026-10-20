# The Docker image: why it is shaped this way

`docker/Dockerfile` is the product of a measured pass over every layer, made
2026-09-02/03. This document records the ideas behind its shape, the numbers
that justify them, and the alternatives that were tried and rejected, so a
later cleanup does not undo it. The Dockerfile's own comments carry the
rationale next to each step; `docker/structure-tests.yaml` guards every
empirical decision against the built image. Read all three before changing
the image.

Measurements are arm64 unless stated. Sizes from `docker images` are
uncompressed; "gzip" is per-layer gzip at level 6, which is what a registry
stores and a pull transfers. `docker/layer-sizes.py` reproduces the table.

## Shape

| Stage | Base | Emits |
|---|---|---|
| `gitsrc` | `debian:<release>-slim` | `/git`: the `git` binary, `git-remote-http`, templates, two symlinks. No perl. |
| `ffmpegsrc` | the runtime's python image | `/ffmpeg`: `ffmpeg`, `ffprobe`, and every library the loader resolves for them, minus files the base already has. |
| `web` | `node:<major>-slim` | `/web/dist`, ~380 KB. `node_modules` (244 MB) never leaves the stage. |
| `python-builder` | the runtime's python image, uv copied in from `ghcr.io/astral-sh/uv` | `/venv`: dependencies only, stripped and pruned. `/app`: the project under `pkg/` (a `--target` install), the UI under `web/dist`. |
| `runtime` | `python:<version>-slim-<release>` | the image |

Runtime layers, most stable first:

| Layer | Uncompressed | gzip | Changes when |
|---|---|---|---|
| debian + python base (upstream, 3 layers) | 155 MB | 45 MB | base tag moves |
| `COPY /git/ /` | 6 MB | 3 MB | base tag moves |
| `COPY /ffmpeg/ /` | 189 MB | 85 MB | base tag moves |
| `RUN` apt + `ldconfig` + `useradd` | 4 MB | 1 MB | base tag moves |
| `COPY /venv /venv` | 228 MB | 66 MB | `uv.lock` changes |
| `COPY /app /app` | 1.6 MB | 0.5 MB | any source or UI edit |
| `COPY entrypoint.sh` | 1 KB | | entrypoint edits |
| Total | 583 MB | 201 MB | |

A source edit therefore re-pushes 0.5 MB. Before this pass the same edit
re-pushed a 200 MB venv layer, and the image was 824 MB / 284 MB gzip.

The venv finds the project through one `.pth` file (`/venv/lib/python3.*/
site-packages/impostarr-app.pth`, containing `/app/pkg`), written before
`src` is copied so it lives in the dependency layer.

## The ideas

Each of these was arrived at by measurement. Reversing one should come with
a new measurement.

1. **Tests are not layers.** Every check that used to be a `RUN` (git's
   transport helper resolves, the ffmpeg closure performs `extract.py`'s four
   operations, strip and prune left every import loadable with the phash
   pinned, entry points resolve through the `.pth`) is in
   `docker/structure-tests.yaml`. A test adds no layer, and it runs against
   an image that already exists: a pulled tag, a candidate before push. CI
   builds once into the local daemon, runs the tests, then pushes from cache.
   New empirical decision, new structure test.

2. **A layer's digest depends on content, never on build time.** BuildKit
   records a parent directory's changed mtime in the layer that changed it.
   Measured: an unchanged `web/dist` copied into a pre-existing `/app` got a
   new digest on every rebuild. So every runtime `COPY` lands directly under
   `/`, trees are assembled in their builder stage, and `WORKDIR` comes
   after the copies. Proof: two builds differing only by a source edit share
   every layer except `/app`.

3. **Dependencies and the project are separate trees.** `/venv` is built with
   `uv sync --no-install-project` and nothing later touches it. The project
   is installed with `uv pip install --target /app/pkg`, never into the venv.
   Installing into the venv in the runtime (the previous design) or `uv
   sync` with the project both rewrite `site-packages`, and the 200 MB layer
   changes with every edit.

4. **`/app/pkg`, not `/app`.** uvicorn puts its cwd on `sys.path`. With the
   package directly in `/app`, its dist-info was reachable twice and the
   court loader refused to start: `court name 'default' is published by
   multiple distributions: ['impostarr']`. One level down also puts `main.py`
   at the repo's `src/impostarr/main.py` depth, so `_resolve_web_dist()`
   finds `/app/web/dist` by its anchored path. A structure test asserts the
   distribution is found exactly once with `/app` on `sys.path`.

5. **Copy a closure, not a package, when apt drags in a stack.** `apt-get
   install ffmpeg` cost 445 MB. The binaries load 189 MB. The difference is
   packages apt must install but nothing loads: 150 MB of Mesa DRI drivers,
   LLVM and z3 exist because `libavdevice` links SDL2, SDL2 links libGL, and
   Mesa `dlopen`s its drivers only when a GL context opens, which decoding to
   a file never does. `ffmpegsrc` installs the package, walks `ldd` for both
   binaries, follows every symlink chain, subtracts files the base image
   already has, and tars the rest. Debian still supplies versions and
   security fixes. What `ldd` cannot see (`dlopen`ed drivers and plugins,
   fontconfig data) is not on `extract.py`'s path, and the structure test
   runs that path. `gitsrc` is the same idea for git, whose Debian package
   hard-depends on perl (90 MB) for scripts pip never calls.

6. **The runtime carries no build tools and no helper packages.** No `uv`
   (49.7 MB; the boot-time plugin overlay uses stdlib `venv` + `pip`), no
   `gosu` (`entrypoint.sh` drops privileges with util-linux's `setpriv`,
   already in the base), no `curl` (the HEALTHCHECK probes with the
   interpreter's `urllib`). Structure tests assert each absence.

7. **Base image versions are `ARG`s at the top, and the builder is the
   runtime's own python image.** `PYTHON_VERSION`, `DEBIAN_VERSION`,
   `NODE_VERSION`, `UV_VERSION` float on the stable series for dev builds and
   accept locked values from CI. The builder copies `/uv` in from the uv
   release image rather than using the `uv:pythonX.Y-*` bundle, so the venv
   is built by the exact interpreter that runs it. `DEBIAN_VERSION` also
   ties `gitsrc` to the runtime, since the copied binaries link that
   release's libraries.

8. **History lines say what a layer is.** Every `RUN` opens with
   `echo "<area>: <intent>"`, because dive and `docker history` show a step's
   first line and BuildKit drops a `COPY`'s `--from` stage name. Assembled
   trees are named for their content (`/git`, `/ffmpeg`). The three upstream
   base layers cannot be renamed.

9. **Nothing writes into `/venv` or `/app` at runtime.** Both installs pass
   `--compile-bytecode`, so no `.pyc` is written into a container's layer at
   first import. The app's writable state is `/config`, `/assets`, `/models`,
   `/trash`.

10. **`VOLUME` stays commented out.** For every declared path a bare `docker
    run` did not mount, Docker creates an anonymous volume and orphans it on
    `docker rm`, and the directive protects nothing a `-v` mount does not.

11. **`mkvtoolnix` and `tesseract-ocr` stay commented out.** Nothing invokes
    them; the only external binaries the code runs are `ffmpeg` and
    `ffprobe`. They were for the PGS/VobSub OCR path the PoC cut. OCR, when
    it lands, wants pytesseract and OpenCV, whose apt dependencies bring the
    weight back, so it belongs in a separate worker image
    (`docs/ROADMAP.md`).

12. **`faster-whisper` is not bundled.** The Dockerfile header carries the
    measurement: 322 MB for identification quality no better than
    whisper-cpp's 14 MB.

## Rejected, with numbers

| Idea | Result | Why not |
|---|---|---|
| Static ffmpeg builds (BtbN n8.1 arm64; ffmpeg.org ships no binaries) | static: 113 MB per binary, 226 MB for the two used; shared: 154 MB | Larger than the 189 MB Debian closure once you count both binaries, no distro update path, build-time download to pin. Their only advantage is ffmpeg 8/9 over Debian's 5.1. |
| Custom minimal ffmpeg build | est. 10 to 20 MB | You own the demuxer, decoder and filter list. This tool probes whatever a user's library holds; every omission is a silent probe failure on someone's file. |
| `docker-squash` | 6.2 MB reclaimable (1 percent), 2.8 MB if only our layers | Layers already write to distinct paths. Squashing loses the 0.5 MB source-edit push and base-layer sharing. `docker build --squash` is legacy-builder only. |
| docker-slim | not run | Keeps only files opened during a probe run. Imports here are runtime decisions (entry points, court document, transcriber choice, the pip overlay), so the probe must reach every configuration or the shipped image fails per user. The explicit prune lists plus structure tests are the testable form of the same idea. |
| pnpm, or `npm ci --omit=dev` | no change / build fails | `node_modules` never reaches the image; the build tools are devDependencies. The one real gain, an npm cache mount, is in. |
| `PYTHONPATH=/app/pkg` instead of the `.pth` | works | Leaks into every child process, including the overlay's pip. The `.pth` is scoped to the venv. |
| Hand-copying `libcurl-gnutls.so` for git | worked by accident | Its dependencies happened to arrive via `curl`'s apt tree. `libcurl3-gnutls` from apt declares them; `ldd` in the structure test proves them. |
| Moving the ffmpeg self-test into HEALTHCHECK | not done | Image properties are fixed at build; a healthcheck repeats every 30 s in every replica for no new information. |

## Gotchas found on the way

- `du` on the paths `ldd` prints measures symlink lengths, not libraries.
  The first closure estimate was 40 MB for that reason; the real figure is
  189 MB. Follow the symlink chains, as `ffmpegsrc` does.
- `container-structure-test` expands `$VAR`, `${VAR}` and `$2` in command
  args before the shell sees them, silently. Write those commands without
  `$`.
- A BuildKit heredoc `RUN` shows only its first line in history. Put the
  echo first, `set -eu` second.
- Two `COPY --from=<stage> /out/ /` lines are indistinguishable in history.
  Name the source directory for what it holds.
- The `docker images` SIZE column is uncompressed. Registry transfer is
  roughly a third of it here (0.34 overall; the ffmpeg closure compresses
  worst at 0.45).

## Verifying a change

```sh
docker build -f docker/Dockerfile -t impostarr:latest .
container-structure-test test --image impostarr:latest --config docker/structure-tests.yaml
python3 docker/layer-sizes.py impostarr:latest        # per-layer uncompressed vs gzip
```

Layer stability, when touching anything that copies into the runtime: build
twice with a throwaway source edit between, then compare
`docker inspect --format '{{json .RootFS.Layers}}'`. Only the `/app` layer
may differ.

Privilege drop and PUID/PGID: `docker/smoke.sh` runs the image with
throwaway volumes; `grep -E '^(Uid|Gid|CapEff)' /proc/1/status` inside the
container shows the remapped ids and an empty capability set.

## Where the remaining bytes are

| | gzip | Lever |
|---|---|---|
| ffmpeg closure | 85 MB | Custom build only (rejected above). ICU data 31 MB, codec2 17 MB, flite voices 17 MB are all linked, not optional. |
| venv | 66 MB | Dependency choices; the prune list is already at the point where the next cut removes something imported. |
| Debian + python base | 45 MB | A shell-less base. `entrypoint.sh` needs `sh`, `setpriv`, `usermod`; the overlay needs `pip` and `git`. Not worth it. |

## Moved from CLAUDE.md (2026-10-20)

<!-- from ws/impostarr/CLAUDE.md lines 260-292 -->

## Working on the Docker image

`docker/Dockerfile` was measured layer by layer (`docs/docker-image.md`:
the ideas, the numbers, and the alternatives rejected with numbers). Read
that document before changing the image. The rules that a tidy-up most
often reverses:

- **Tests are not layers.** Checks against the image go in
  `docker/structure-tests.yaml`, never in a `RUN`. CI runs them before the
  push build.
- **A layer's digest must depend on content only.** Every runtime `COPY`
  lands directly under `/`; trees are assembled in their builder stage;
  `WORKDIR` comes after the copies. BuildKit records a parent directory's
  changed mtime, so copying into an existing directory gives a build-time
  digest.
- **`/venv` is dependencies only; the project is a `--target` install at
  `/app/pkg`.** Never install into the venv in the runtime, never `uv sync`
  the project. `/app/pkg` rather than `/app` because uvicorn puts its cwd
  on `sys.path` and a dist-info reachable twice breaks the court loader.
- **ffmpeg and git arrive as library closures from their own stages**, not
  apt packages in the runtime. The closure is proven by a structure test
  that runs `extract.py`'s four operations.
- **No uv, gosu or curl in the runtime**, and `VOLUME`, `mkvtoolnix`,
  `tesseract-ocr` stay commented out. Each has a reason in the Dockerfile
  and a structure test asserting its absence.
- **Every `RUN` opens with `echo "<area>: <intent>"`** and assembled trees
  are named for their content, so dive's history reads.
- Before claiming an image change is done: build, run the structure tests,
  and if a copy into the runtime changed, prove layer stability (two
  builds, only `/app` differs). Report sizes from `docker/layer-sizes.py`,
  which gives gzip as a registry stores it, not the uncompressed
  `docker images` column.

