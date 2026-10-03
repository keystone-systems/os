#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
guard="${repo_root}/modules/os/dotfiles-test-guard.sh"
test_root="$(mktemp -d)"
trap 'rm -rf "$test_root"' EXIT

fixture_id=0
fixture() {
  fixture_id=$((fixture_id + 1))
  root="${test_root}/${fixture_id}"
  live="${root}/dotfiles"
  home="${root}/home"
  state_dir="${root}/state"
  snapshot="${state_dir}/links.tsv"
  unit="${root}/ks-dev-dotfiles-test-guard.service"
  systemctl_log="${root}/systemctl.log"
  manifest="${root}/manifest.json"
  fake_systemctl="${root}/systemctl"

  mkdir -p "$live/packages/config/.config/example" "$home/.config/example"
  printf '%s\n' 'tracked source' >"$live/packages/config/.config/example/config"
  printf '%s\n' 'old source' >"${root}/old-source"
  printf '%s\n' 'new source' >"${root}/new-source"
  ln -s "${root}/old-source" "$home/.config/example/config"
  jq -n \
    --arg live "$live" \
    --arg home "$home" \
    '{users: [{liveCheckout: $live, homeDirectory: $home, packages: ["config"]}]}' \
    >"$manifest"
  printf '%s\n' \
    "#!$(command -v bash)" \
    'printf "%s\\n" "$*" >>"$KS_DOTFILES_GUARD_SYSTEMCTL_LOG"' \
    >"$fake_systemctl"
  chmod +x "$fake_systemctl"
}

run_guard() {
  env \
    KS_DOTFILES_GUARD_MANIFEST="$manifest" \
    KS_DOTFILES_GUARD_STATE_DIR="$state_dir" \
    KS_DOTFILES_GUARD_SNAPSHOT="$snapshot" \
    KS_DOTFILES_GUARD_UNIT="$unit" \
    KS_DOTFILES_GUARD_SYSTEMCTL="$fake_systemctl" \
    KS_DOTFILES_GUARD_SYSTEMCTL_LOG="$systemctl_log" \
    KS_DOTFILES_GUARD_EXECUTABLE=/run/current-system/sw/bin/ks-dotfiles-test-guard \
    "$guard" "$@"
}

fixture
source_before="$(sha256sum "$live/packages/config/.config/example/config")"
run_guard arm
grep -Fqx 'Conflicts=shutdown.target' "$unit"
grep -Fqx 'Before=shutdown.target umount.target' "$unit"
grep -Fqx 'start ks-dev-dotfiles-test-guard.service' "$systemctl_log"
ln -sfn "${root}/new-source" "$home/.config/example/config"
printf '%s\n' 'new tracked source' >"$live/packages/config/.config/example/second"
ln -s "${root}/new-source" "$home/.config/example/second"
printf '%s\n' \
  "$home" \
  "$home/.config/example/second" \
  absent \
  - | paste -sd $'\t' >>"$snapshot"
run_guard restore
[[ "$(readlink "$home/.config/example/config")" == "${root}/old-source" ]]
[[ ! -e "$home/.config/example/second" && ! -L "$home/.config/example/second" ]]
[[ "$(sha256sum "$live/packages/config/.config/example/config")" == "$source_before" ]]

fixture
rm "$home/.config/example/config"
printf '%s\n' collision >"$home/.config/example/config"
if run_guard arm >/dev/null 2>&1; then
  echo "Expected a regular target to fail guard arming." >&2
  exit 1
fi
[[ ! -e "$snapshot" ]]

fixture
rm "$home/.config/example/config"
mkdir "$home/.config/example/config"
if run_guard arm >/dev/null 2>&1; then
  echo "Expected a directory target to fail guard arming." >&2
  exit 1
fi
[[ ! -e "$snapshot" ]]

fixture
rm -rf "$home/.config"
mkdir "${root}/foreign-config"
ln -s "${root}/foreign-config" "$home/.config"
if run_guard arm >/dev/null 2>&1; then
  echo "Expected a symlinked target parent to fail guard arming." >&2
  exit 1
fi
[[ ! -e "$snapshot" ]]

fixture
run_guard arm
ln -sfn "${root}/new-source" "$home/.config/example/config"
printf '%s\n' collision >"${root}/regular-target"
mv -Tf "${root}/regular-target" "$home/.config/example/config"
if run_guard restore >/dev/null 2>&1; then
  echo "Expected restoration over a regular file to fail." >&2
  exit 1
fi
[[ -f "$home/.config/example/config" && ! -L "$home/.config/example/config" ]]
[[ -e "$snapshot" ]]

fixture
jq '.users[0].packages = ["config", "config"]' "$manifest" >"${manifest}.new"
mv "${manifest}.new" "$manifest"
if run_guard arm >/dev/null 2>&1; then
  echo "Expected duplicate targets to fail guard arming." >&2
  exit 1
fi
[[ ! -e "$snapshot" ]]

fixture
printf '{"users": []}\n' > "$manifest"
run_guard arm
[[ ! -s "$snapshot" ]]
run_guard restore
[[ ! -e "$snapshot" ]]

echo "dotfiles test guard tests passed"
