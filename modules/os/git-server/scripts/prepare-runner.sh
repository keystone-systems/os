#!/usr/bin/env bash
set -euo pipefail
umask 077

mkdir -p -- "$RUNNER_INSTANCE_DIR"
cd -- "$RUNNER_INSTANCE_DIR"

verify_identity() {
  test ! -L .runner && test -s .runner
  jq -e '(.id | type == "number" and . > 0) and
    (.uuid | type == "string" and length > 0) and
    (.token | type == "string" and length > 0)' .runner >/dev/null
}

if test -e .runner || test -L .runner; then
  # Never discard an existing identity or turn malformed state into enrollment.
  verify_identity
else
  test -n "${TOKEN:-}"
  "$RUNNER_BINARY" register --no-interactive \
    --instance "$RUNNER_URL" --token "$TOKEN" --name "$RUNNER_NAME" \
    --labels "$RUNNER_LABELS" --config "$RUNNER_CONFIG"
  verify_identity
fi
