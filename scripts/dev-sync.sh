#!/usr/bin/env bash
#
# Push working-tree source straight into a running Impostarr pod, skipping
# the build/push/deploy round trip.
#
# Impostarr is interpreted Python plus a prebuilt Vite bundle, and the pod
# already holds the dependency venv, so a source-only change needs no image
# at all. This copies src/ (and optionally web/dist) into the pod and
# restarts it against the real library and the real Sonarr.
#
#   scripts/dev-sync.sh on      # point the deployment at the synced tree
#   scripts/dev-sync.sh         # sync src/ and restart
#   scripts/dev-sync.sh --web   # also `npm run build` and sync web/dist
#   scripts/dev-sync.sh off     # back to the image's own code
#
# The tree lands on the /config PVC, NOT in the container's writable layer,
# because the writable layer is discarded on every container restart -- and
# a restart is exactly how the app picks the new code up. `on` points
# PYTHONPATH at $DEVSRC/src, which puts it ahead of the wheel-installed
# copy in site-packages. That env var is set with `kubectl set env` rather
# than in the deployment manifest, so the next real deploy clears dev mode
# without anyone having to remember to.
#
# $DEVSRC mirrors the REPO layout ($DEVSRC/src, $DEVSRC/web/dist), not the
# image's /app layout. main.py therefore sits two parents below $DEVSRC,
# which is exactly where _resolve_web_dist() anchors -- so the synced
# bundle is found without pointing anything at it.
#
# The restart is a rollout, not `kill 1`: killing the process in place is
# faster but each kill counts toward the kubelet's CrashLoopBackOff, so
# repeated syncs would get progressively slower. uvicorn --reload is worse
# still -- it drops the listener for longer than the liveness probe allows,
# so the kubelet kills the container mid-reload.
#
# Files deleted locally are not deleted in the pod (the copy overwrites, it
# does not mirror). Run `off` then `on` for a clean tree.
set -euo pipefail

NAMESPACE="${NAMESPACE:-arr}"
DEPLOY="${DEPLOY:-impostarr}"
DEVSRC="${DEVSRC:-/config/devsrc}"

cd "$(dirname "$0")/.."
k() { kubectl -n "$NAMESPACE" "$@"; }

# Derive the pod from the deployment's own selector rather than assuming a
# label scheme.
pod() {
  local sel
  # shellcheck disable=SC2016  # {{...}} is a Go template, not shell expansion
  sel=$(k get deploy "$DEPLOY" \
    -o go-template='{{range $k, $v := .spec.selector.matchLabels}}{{$k}}={{$v}},{{end}}')
  k get pod --selector="${sel%,}" --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].metadata.name}'
}

case "${1:-sync}" in
on)
  k set env "deploy/$DEPLOY" PYTHONPATH="$DEVSRC/src"
  k rollout status "deploy/$DEPLOY" --timeout=300s
  echo "dev mode on -- now run: $0"
  exit 0
  ;;
off)
  p=$(pod)
  [ -n "$p" ] && k exec "$p" -- rm -rf "$DEVSRC" || true
  k set env "deploy/$DEPLOY" PYTHONPATH-
  k rollout status "deploy/$DEPLOY" --timeout=300s
  echo "dev mode off -- pod is serving the image's own code again"
  exit 0
  ;;
sync | --web) ;;
*)
  echo "usage: $0 [on|off|sync|--web]" >&2
  exit 2
  ;;
esac

p=$(pod)
[ -n "$p" ] || { echo "no running pod for deploy/$DEPLOY in $NAMESPACE" >&2; exit 1; }

if ! k exec "$p" -- printenv PYTHONPATH 2>/dev/null | grep -qx "$DEVSRC/src"; then
  echo "pod is not in dev mode -- run '$0 on' first" >&2
  exit 1
fi

paths=(src)
if [ "${1:-}" = "--web" ]; then
  (cd web && npm run build >/dev/null)
  paths+=(web/dist)
fi

# COPYFILE_DISABLE keeps macOS from emitting ._ AppleDouble members;
# --no-xattrs keeps it from emitting the extended headers GNU tar warns on.
COPYFILE_DISABLE=1 tar --no-xattrs -cf - \
  --exclude='__pycache__' --exclude='*.pyc' "${paths[@]}" \
  | k exec -i "$p" -- sh -c "mkdir -p '$DEVSRC' && tar -C '$DEVSRC' --no-same-owner -xf -"

k rollout restart "deploy/$DEPLOY"
k rollout status "deploy/$DEPLOY" --timeout=300s
