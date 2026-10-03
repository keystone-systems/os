#!/usr/bin/env bash
set -euo pipefail

action="${1:-}"
manifest="${KS_DOTFILES_GUARD_MANIFEST:?KS_DOTFILES_GUARD_MANIFEST is required}"
state_dir="${KS_DOTFILES_GUARD_STATE_DIR:-/var/lib/ks-dev-dotfiles-test-guard}"
snapshot="${KS_DOTFILES_GUARD_SNAPSHOT:-${state_dir}/links.tsv}"
unit="${KS_DOTFILES_GUARD_UNIT:-/run/systemd/system/ks-dev-dotfiles-test-guard.service}"
systemctl_cmd="${KS_DOTFILES_GUARD_SYSTEMCTL:-systemctl}"
guard_executable="${KS_DOTFILES_GUARD_EXECUTABLE:-$(readlink -f "$0")}"
pending_tmp=""

cleanup_pending_tmp() {
  if [[ -n "$pending_tmp" ]]; then
    rm -f -- "$pending_tmp"
  fi
}
trap cleanup_pending_tmp EXIT

fail() {
  echo "dotfiles test guard: $*" >&2
  return 1
}

validate_fixture_paths() {
  [[ -n "$state_dir" && "$state_dir" != / ]] || fail "unsafe state directory: ${state_dir:-<empty>}"
  [[ -n "$snapshot" && "$snapshot" != / ]] || fail "unsafe snapshot path: ${snapshot:-<empty>}"
  [[ -n "$unit" && "$unit" != / ]] || fail "unsafe unit path: ${unit:-<empty>}"
}

validate_target_parents() {
  local home="$1"
  local target="$2"
  local relative parent current component

  [[ "$target" == "$home/"* ]] || fail "target is outside its home directory: $target"
  relative="${target#"$home/"}"
  parent="${relative%/*}"
  [[ "$parent" != "$relative" ]] || return 0

  current="$home"
  IFS=/ read -r -a components <<<"$parent"
  for component in "${components[@]}"; do
    [[ -n "$component" && "$component" != . && "$component" != .. ]] ||
      fail "unsafe target component below $home: $target"
    current="$current/$component"
    if [[ -L "$current" ]]; then
      fail "refusing symlinked target parent: $current"
    fi
    if [[ -e "$current" && ! -d "$current" ]]; then
      fail "refusing non-directory target parent: $current"
    fi
  done
}

validate_current_target() {
  local target="$1"
  if [[ -L "$target" || ! -e "$target" ]]; then
    return 0
  fi
  fail "refusing non-symlink target: $target"
}

cleanup_state() {
  rm -f -- "$snapshot"
  rmdir -- "$state_dir" 2>/dev/null || true
}

restore_links() {
  local home target kind value temporary

  [[ -f "$snapshot" ]] || return 0

  # Validate the complete restoration before changing any target.
  while IFS=$'\t' read -r home target kind value; do
    validate_target_parents "$home" "$target"
    validate_current_target "$target"
    case "$kind" in
      link | absent) ;;
      *) fail "invalid snapshot entry for $target: $kind" ;;
    esac
  done <"$snapshot"

  while IFS=$'\t' read -r home target kind value; do
    mkdir -p -- "$(dirname "$target")"
    case "$kind" in
      link)
        temporary="${target}.ks-dev-restore.$$"
        [[ ! -e "$temporary" && ! -L "$temporary" ]] ||
          fail "temporary restoration path already exists: $temporary"
        ln -s -- "$value" "$temporary"
        mv -Tf -- "$temporary" "$target"
        ;;
      absent)
        if [[ -L "$target" ]]; then
          rm -f -- "$target"
        elif [[ -e "$target" ]]; then
          fail "refusing to remove non-symlink target: $target"
        fi
        ;;
    esac
  done <"$snapshot"
  cleanup_state
}

arm_guard() {
  local entry live home package source relative target kind value
  local snapshot_tmp unit_tmp
  declare -A seen_targets=()

  [[ ! -e "$snapshot" && ! -L "$snapshot" ]] ||
    fail "guard is already armed: $snapshot"
  mkdir -p -- "$state_dir"
  snapshot_tmp="$(mktemp "${state_dir}/links.tsv.XXXXXX")"
  pending_tmp="$snapshot_tmp"

  while IFS= read -r entry; do
    live="$(jq -r .liveCheckout <<<"$entry")"
    home="$(jq -r .homeDirectory <<<"$entry")"
    while IFS= read -r package; do
      [[ -d "$live/packages/$package" ]] ||
        fail "package is missing; cannot snapshot links: $live/packages/$package"
      while IFS= read -r source; do
        relative="${source#"$live/packages/$package/"}"
        target="$home/$relative"
        validate_target_parents "$home" "$target"
        if [[ -n "${seen_targets[$target]:-}" ]]; then
          rm -f -- "$snapshot_tmp"
          fail "duplicate target in manifest: $target"
        fi
        seen_targets["$target"]=1
        if [[ -L "$target" ]]; then
          kind="link"
          value="$(readlink "$target")"
        elif [[ ! -e "$target" ]]; then
          kind="absent"
          value="-"
        else
          rm -f -- "$snapshot_tmp"
          fail "refusing to snapshot non-symlink target: $target"
        fi
        printf '%s\t%s\t%s\t%s\n' "$home" "$target" "$kind" "$value" >>"$snapshot_tmp"
      done < <(find "$live/packages/$package" \( -type f -o -type l \) -print)
    done < <(jq -r '.packages[]' <<<"$entry")
  done < <(jq -c '.users[]' "$manifest")

  mv -Tf -- "$snapshot_tmp" "$snapshot"
  pending_tmp=""
  mkdir -p -- "$(dirname "$unit")"
  unit_tmp="$(mktemp "${unit}.XXXXXX")"
  pending_tmp="$unit_tmp"
  cat >"$unit_tmp" <<EOF
[Unit]
Description=Restore dotfiles after ks-dev test activation
DefaultDependencies=no
Conflicts=shutdown.target
Before=shutdown.target umount.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$guard_executable hold
ExecStop=$guard_executable restore

[Install]
WantedBy=multi-user.target
EOF
  mv -Tf -- "$unit_tmp" "$unit"
  pending_tmp=""
  "$systemctl_cmd" daemon-reload
  "$systemctl_cmd" start ks-dev-dotfiles-test-guard.service
}

validate_fixture_paths
case "$action" in
  arm) arm_guard ;;
  hold) ;;
  restore)
    restore_links
    rm -f -- "$unit"
    "$systemctl_cmd" daemon-reload || true
    ;;
  disarm)
    cleanup_state
    rm -f -- "$unit"
    "$systemctl_cmd" daemon-reload
    ;;
  *)
    echo "usage: ks-dotfiles-test-guard {arm|restore|disarm}" >&2
    exit 2
    ;;
esac
