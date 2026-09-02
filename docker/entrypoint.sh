#!/bin/sh
# The image intentionally stays root until here (no USER directive in the
# Dockerfile) so PUID/PGID remapping is possible; this always drops
# privileges before exec'ing the app — the app itself never runs as root,
# even in the default (PUID/PGID unset) case. setpriv is util-linux, already
# in the base image, so the drop costs no extra package (gosu did).
# --init-groups loads the user's supplementary groups from /etc/group, the
# same as gosu's initgroups(); the exec into a non-root uid clears every
# capability by itself.
#
# *arr-style PUID/PGID support: when set, the built-in `impostarr` user
# (uid/gid 1000) is remapped to match before dropping privileges, so it can
# write to bind-mounted volumes owned by an arbitrary host uid/gid. See
# README for the matching host-side setup.
#
# Otherwise deliberately dumb: create_app() (src/impostarr/main.py) already
# runs ensure_external_plugins()/activate_plugin_overlay() at startup, so
# there is nothing else to do here but launch the app.
set -eu

if [ -n "${PUID:-}" ] || [ -n "${PGID:-}" ]; then
    groupmod -o -g "${PGID:-1000}" impostarr
    usermod -o -u "${PUID:-1000}" impostarr
fi

exec setpriv --reuid=impostarr --regid=impostarr --init-groups \
    uvicorn --factory impostarr.main:app --host 0.0.0.0 --port 8484
