#!/usr/bin/env bash
#
# Build the image and put it on the cluster in one command, with no CI and
# no config-management run.
#
#   IMAGE=<registry>/<owner>/impostarr scripts/dev-deploy.sh
#
# Use this when a source sync is not enough -- dependency changes
# (pyproject.toml/uv.lock), Dockerfile changes, or anything meant to keep
# running. For source-only edits use scripts/dev-sync.sh, which is ~20s
# against ~2min here.
#
# The deployment is patched imperatively, so whatever manages it normally
# is untouched and the next real converge/deploy takes the image back to
# whatever it pins. The tag is per-commit and the deployment is set by
# DIGEST, so a mutable tag can never go stale against pullPolicy:
# IfNotPresent.
#
# Environment:
#   IMAGE        required, e.g. registry.example/org/impostarr (no tag)
#   NAMESPACE    default: arr
#   DEPLOY       default: impostarr
#   CONTAINER    default: app
#   PULL_SECRET  optional; name of an EXISTING dockerconfigjson secret in
#                NAMESPACE, attached to the pod for a private registry.
#                Create it once with `kubectl create secret docker-registry`;
#                this script never handles credentials.
#
# You must be logged in to the registry already (`docker login`); buildx
# pushes with your stored credentials.
#
# Deploying also clears dev mode (scripts/dev-sync.sh), so you cannot end up
# running a new image while a stale synced tree still shadows it.
set -euo pipefail

: "${IMAGE:?set IMAGE to the image repository, e.g. registry.example/org/impostarr}"
NAMESPACE="${NAMESPACE:-arr}"
DEPLOY="${DEPLOY:-impostarr}"
CONTAINER="${CONTAINER:-app}"
PULL_SECRET="${PULL_SECRET:-}"

cd "$(dirname "$0")/.."
k() { kubectl -n "$NAMESPACE" "$@"; }

tag="dev-$(git rev-parse --short HEAD)"
git diff --quiet || tag="$tag-dirty"

# --push, never --load-then-docker-push: the daemon recompresses layers and
# gzip is not byte-stable, so that route re-uploads every layer instead of
# just the ones that changed.
echo "==> Building $IMAGE:$tag (linux/amd64)"
docker buildx build --platform linux/amd64 --push \
  -t "$IMAGE:$tag" -f docker/Dockerfile .

digest=$(docker buildx imagetools inspect "$IMAGE:$tag" --format '{{.Manifest.Digest}}')
echo "==> Pushed $digest"

patch="{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"$CONTAINER\",\"image\":\"$IMAGE@$digest\"}]"
[ -n "$PULL_SECRET" ] && patch="$patch,\"imagePullSecrets\":[{\"name\":\"$PULL_SECRET\"}]"
patch="$patch}}}}"

echo "==> Deploying to $NAMESPACE/$DEPLOY"
k set env "deploy/$DEPLOY" PYTHONPATH- >/dev/null
k patch deploy "$DEPLOY" -p "$patch"
k rollout status "deploy/$DEPLOY" --timeout=300s
