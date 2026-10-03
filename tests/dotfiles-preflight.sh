#!/usr/bin/env bash
set -euo pipefail
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
export KS_DOTFILES_PREFLIGHT_MANIFEST="$root/manifest.json"
mkdir -p "$root/bin" "$root/template/config"
cat > "$root/bin/runuser" <<'RUNUSER'
#!/bin/sh
# Represents a newly declared account, not yet created on the host.
exit 1
RUNUSER
chmod +x "$root/bin/runuser"
export PATH="$root/bin:$PATH"
jq -n --arg home "$root/home" --arg repo "$root/home/dotfiles" --arg template "$root/template" \
  '{users: [{name: "new-user", homeDirectory: $home, liveCheckout: $repo, check: "/absent", bootstrap: true, bootstrapTemplate: $template, packages: ["config"]}]}' > "$KS_DOTFILES_PREFLIGHT_MANIFEST"
check() { bash -euo pipefail modules/os/dotfiles-preflight.sh; }
check
[[ ! -e "$root/home" ]]
mv "$root/template/config" "$root/template/missing"
if check; then echo 'missing template package was accepted' >&2; exit 1; fi
mv "$root/template/missing" "$root/template/config"
jq '.users[0].bootstrap = false' "$KS_DOTFILES_PREFLIGHT_MANIFEST" > "$root/new.json"
mv "$root/new.json" "$KS_DOTFILES_PREFLIGHT_MANIFEST"
if check; then echo 'bootstrap disabled missing repo was accepted' >&2; exit 1; fi
jq '.users[0].bootstrap = true' "$KS_DOTFILES_PREFLIGHT_MANIFEST" > "$root/new.json"
mv "$root/new.json" "$KS_DOTFILES_PREFLIGHT_MANIFEST"
mkdir "$root/home"
if check; then echo 'existing home skipped user check' >&2; exit 1; fi
echo 'dotfiles bootstrap preflight: passed'
