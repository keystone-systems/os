#!/usr/bin/env bash
# All keys here are disposable, public test fixtures in the Nix store.
set -euo pipefail
cd "$(dirname "$0")"
keys=$(mktemp -d)
trap 'rm -rf "$keys"' EXIT
ssh-keygen -q -t ed25519 -N '' -C '' -f "$keys/ca"
openssl genpkey -algorithm ED25519 -out "$keys/ticket"
openssl pkey -in "$keys/ticket" -pubout -out "$keys/ticket.pub"
nix key generate-secret --key-name disposable-1 > "$keys/cache"
nix key convert-secret-to-public < "$keys/cache" > "$keys/cache.pub"
nix key generate-secret --key-name fleet-test-1 > "$keys/fleet"
nix key convert-secret-to-public < "$keys/fleet" > "$keys/fleet.pub"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost -addext subjectAltName=DNS:localhost -keyout "$keys/tls.key" -out "$keys/tls.crt" 2>/dev/null
nix-build integration/fleet-activation.nix --arg keys "$keys" --no-out-link "$@"
