#!/usr/bin/env bash
set -euo pipefail
ks_script="${1:-packages/ks/ks.py}"
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
mkdir -p "$root/closure/sw/bin" "$root/bin"
export TEST_ROOT="$root"
cat > "$root/closure/sw/bin/ks-dotfiles-preflight" <<'CHECK'
#!/bin/sh
printf 'check\n' >> "$TEST_ROOT/log"
exit "${CHECK_STATUS:-0}"
CHECK
cat > "$root/bin/nix" <<'NIX'
#!/bin/sh
printf 'build %s\n' "$*" >> "$TEST_ROOT/log"
printf '%s/closure\n' "$TEST_ROOT"
NIX
cat > "$root/bin/sudo" <<'SUDO'
#!/bin/sh
if [ "$1" = -n ]; then shift; fi
if [ "$1" = -v ]; then exit 0; fi
exec "$@"
SUDO
cat > "$root/bin/nixos-rebuild" <<'REBUILD'
#!/bin/sh
printf 'activate %s\n' "$*" >> "$TEST_ROOT/log"
REBUILD
chmod +x "$root/bin/"* "$root/closure/sw/bin/ks-dotfiles-preflight"
export PATH="$root/bin:$PATH"
for command in 'switch' 'switch --boot' 'update --dev'; do
  : > "$root/log"
  if CHECK_STATUS=1 python3 "$ks_script" --flake /fixture $command "$HOSTNAME"; then
    echo 'failed preflight permitted activation' >&2; exit 1
  fi
  grep -qx 'check' "$root/log"
  ! grep -q '^activate' "$root/log"
  : > "$root/log"
  python3 "$ks_script" --flake /fixture $command "$HOSTNAME"
  [[ $(grep -c '^build' "$root/log") == 1 ]]
  grep -q '^check$' "$root/log"
  grep -q "^activate .* --no-reexec --store-path $root/closure$" "$root/log"
done
echo 'ks dotfiles deployment preflight: passed'
