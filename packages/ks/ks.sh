# shellcheck shell=bash
#
# ks — Keystone CLI.
#
# A thin front end over the tools that do the real work: nixos-rebuild for
# the local host, ks-fleet for every other host, keystone-approve-exec for
# privileged execution, and ykman/ssh-keygen for hardware-key enrollment.
#
# Scope rule: a subcommand belongs here only when a Keystone module, a
# desktop menu, or the documented contributor workflow invokes it. Anything
# else belongs in its own script under bin/.

usage() {
  cat <<'EOF'
usage: ks <command> [flags] [HOSTS]

commands:
  build [HOSTS]              build the system closure for each host
  switch [--boot] [HOSTS]    build and activate the current local state
  update [--dry-run] [--dev] [--lock] [--boot] [HOSTS]
                             pull, build, and deploy all fleet hosts (or HOSTS)
                             and print read-only Flux status (--lock relocks
                             inputs; --dev skips pull; --dry-run plans only)
  activate <STORE_PATH>      activate a pre-built system closure
  approve --reason R -- CMD [ARG ...]
                             run an allowlisted privileged command
  secrets edit FILE          open a sops-encrypted file
  secrets sync               regenerate .sops.yaml from hosts.nix and
                             secrets/recipients.nix
  secrets rekey              sync, then re-encrypt every file under secrets/
                             for the new recipient set (needs an admin key)
  menu update entries|dispatch
                             Walker update provider (inert: emits no entries)
  hardware-key doctor [--host H] [--strict] [--json]
                             audit committed hardware-key state against a host
  hardware-key register NAME [--serial S] [--owner U] [--repo DIR]
                             enroll a connected token and print its registration

global flags:
  --flake PATH               consumer flake (default: the path recorded at
                             /run/current-system/keystone-system-flake)
  -h, --help                 show this help

HOSTS is a comma-separated list. When omitted, build/switch use the current host; update targets all deployable fleet hosts.
EOF
}

die() {
  printf 'ks: %s\n' "$*" >&2
  exit 1
}

note() {
  printf 'ks: %s\n' "$*" >&2
}

FLAKE=
SYSTEM_FLAKE_FILE=/run/current-system/keystone-system-flake

# modules/shared/system-flake.nix declares the runtime pointer the single
# source of truth, with `--flake` as the only accepted override. Resolve once.
resolve_flake() {
  if [ -z "$FLAKE" ]; then
    [ -r "$SYSTEM_FLAKE_FILE" ] ||
      die "no consumer flake found. Pass --flake PATH."
    read -r FLAKE <"$SYSTEM_FLAKE_FILE"
  fi
  printf '%s\n' "$FLAKE"
}

# Split a comma-separated host list into HOSTS, defaulting to this host.
# Rejects empty segments (e.g. "a,,b" or ",a") so malformed lists never
# silently expand to localhost.
read_hosts() {
  local raw="${1:-}" h
  if [ -z "$raw" ]; then
    HOSTS=("$HOSTNAME")
    return
  fi
  case "$raw" in
  ,* | *, | *,,*) die "malformed host list: $raw" ;;
  esac
  IFS=, read -r -a HOSTS <<<"$raw"
  for h in "${HOSTS[@]}"; do
    [ -n "$h" ] || die "malformed host list: $raw"
  done
}

# ks-fleet owns every host that is not this one. Keep one deploy path.
deploy_remote() {
  local host="$1" flake="$2"
  command -v ks-fleet >/dev/null 2>&1 ||
    die "ks-fleet is not on PATH; it deploys hosts other than $HOSTNAME."
  note "delegating $host to ks-fleet deploy"
  ks-fleet deploy "$host" --flake "$flake" --durable
}

cmd_build() {
  local flake host
  local -a HOSTS installables=()
  read_hosts "${1:-}"
  flake=$(resolve_flake)
  for host in "${HOSTS[@]}"; do
    installables+=("${flake}#nixosConfigurations.${host}.config.system.build.toplevel")
  done
  note "building ${HOSTS[*]}"
  # One invocation: nix evaluates the shared flake once and schedules the
  # builds together, instead of a cold eval per host.
  nix build --print-out-paths "${installables[@]}"
}

# Enumerate deployable hosts declared in the flake when HOSTS is omitted on `ks update`.
# Fails closed on discovery errors instead of silently targeting localhost.
read_fleet_hosts() {
  local flake="$1" explicit="${2:-}" names
  if [ -n "$explicit" ]; then
    read_hosts "$explicit"
    return
  fi
  if [ -f "${flake}/hosts.nix" ]; then
    # shellcheck disable=SC2016
    names=$(nix eval --no-write-lock-file --json -f "${flake}/hosts.nix" \
      --apply 'h: builtins.filter (k: (h.${k}.deploy or true) != false) (builtins.attrNames h)' |
      jq -r '.[]') || die "failed to enumerate deployable hosts from ${flake}/hosts.nix"
  else
    names=$(nix eval --no-write-lock-file --json "${flake}#nixosConfigurations" \
      --apply builtins.attrNames | jq -r '.[]') ||
      die "failed to enumerate hosts from ${flake}#nixosConfigurations"
  fi
  [ -n "$names" ] || die "no deployable hosts found in $flake"
  mapfile -t HOSTS <<<"$names"
}

# Print read-only Flux cluster status if `flux` is installed.
# Bounded by timeout; never mutates cluster state and never fails an OS update.
print_flux_status() {
  local oci ks
  command -v flux >/dev/null 2>&1 || return 0
  printf '\nCluster · Flux Read-Only Status\n'
  if oci=$(timeout 10s flux get sources oci -A --no-header 2>/dev/null) &&
    ks=$(timeout 10s flux get kustomizations -A --no-header 2>/dev/null); then
    [ -n "$oci" ] && printf '%s\n' "$oci"
    [ -n "$ks" ] && printf '%s\n' "$ks"
  else
    printf '  (flux status unavailable)\n'
  fi
}

# Build and activate a single host; returns non-zero on failure so callers can
# aggregate multi-host fleet failures without aborting remaining hosts.
switch_one_host() {
  local flake="$1" action="$2" dry_run="$3" host="$4"
  local closure current target_profile rebuild_bin
  if [ "$host" != "$HOSTNAME" ]; then
    if [ "$action" != switch ]; then
      printf 'ks: ks-fleet deploy has no --boot mode; %s cannot take --boot.\n' "$host" >&2
      return 1
    fi
    if [ "$dry_run" -eq 1 ]; then
      note "$host: would deploy remote via ks-fleet (switch)"
      return 0
    fi
    if ! command -v ks-fleet >/dev/null 2>&1; then
      printf 'ks: ks-fleet is not on PATH; cannot deploy remote host %s.\n' "$host" >&2
      return 1
    fi
    note "delegating $host to ks-fleet deploy"
    ks-fleet deploy "$host" --flake "$flake" --durable
    return $?
  fi

  note "building $host"
  if ! closure=$(nix build --no-write-lock-file --no-link --print-out-paths \
    "${flake}#nixosConfigurations.${host}.config.system.build.toplevel"); then
    printf 'ks: build failed for %s\n' "$host" >&2
    return 1
  fi
  if [ "$action" = boot ]; then
    target_profile=/nix/var/nix/profiles/system
  else
    target_profile=/run/current-system
  fi
  current=$(readlink -f "$target_profile" 2>/dev/null || true)
  if [ -n "$current" ] && [ "$current" = "$closure" ]; then
    note "$host: up to date ($closure)"
    return 0
  fi
  if [ "$dry_run" -eq 1 ]; then
    note "$host: would $action ($closure)"
    return 0
  fi
  if [ ! -x "$closure/sw/bin/ks-dotfiles-preflight" ]; then
    printf 'ks: built system has no dotfiles preflight: %s\n' "$closure" >&2
    return 1
  fi
  if ! sudo "$closure/sw/bin/ks-dotfiles-preflight"; then
    printf 'ks: dotfiles preflight failed; system not installed on %s\n' "$host" >&2
    return 1
  fi
  note "installing $action generation on $host"
  rebuild_bin=$(command -v nixos-rebuild)
  if command -v systemd-run >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    if ! sudo systemd-run --wait --collect --setenv="PATH=$PATH" \
      --unit="ks-${action}-${host}-$(date +%s)" \
      "$rebuild_bin" "$action" --no-reexec --store-path "$closure"; then
      printf 'ks: %s installation failed on %s\n' "$action" "$host" >&2
      return 1
    fi
  else
    if ! sudo "$rebuild_bin" "$action" --no-reexec --store-path "$closure"; then
      printf 'ks: %s installation failed on %s\n' "$action" "$host" >&2
      return 1
    fi
  fi
  note "$action installation completed on $host"
}

cmd_switch() {
  local action=switch flake host dry_run=0
  local -a HOSTS
  while [ "$#" -gt 0 ]; do
    case "$1" in
    --boot)
      action=boot
      shift
      ;;
    --dry-run)
      dry_run=1
      shift
      ;;
    --)
      shift
      break
      ;;
    -*) die "unknown flag for switch: $1" ;;
    *) break ;;
    esac
  done
  [ "$#" -le 1 ] || die "unexpected extra arguments for switch: ${*:2}"
  flake=$(resolve_flake)
  read_hosts "${1:-}"
  for host in "${HOSTS[@]}"; do
    switch_one_host "$flake" "$action" "$dry_run" "$host" || die "switch failed for $host"
  done
}

cmd_update() {
  if [ "${EUID:-$(id -u)}" -eq 0 ]; then
    die "do not run 'ks update' with sudo. Run 'ks update${*:+ $*}' as your normal user; it prompts for approval automatically."
  fi
  local flake="$FLAKE"
  if [ -z "$flake" ] && [ -r "$SYSTEM_FLAKE_FILE" ]; then
    read -r flake <"$SYSTEM_FLAKE_FILE"
  fi
  if [ -n "$flake" ] && [ -x "$flake/bin/ks-update" ]; then
    exec "$flake/bin/ks-update" --flake "$flake" "$@"
  fi
  local mode=pull action=switch dry_run=0 hosts='' host failures=0
  local -a HOSTS
  while [ "$#" -gt 0 ]; do
    case "$1" in
    -h | --help)
      usage
      return 0
      ;;
    --dev)
      mode=dev
      shift
      ;;
    --lock)
      mode=lock
      shift
      ;;
    --boot)
      action=boot
      shift
      ;;
    --dry-run)
      dry_run=1
      shift
      ;;
    --)
      shift
      break
      ;;
    -*) die "unknown flag for update: $1" ;;
    *)
      [ -z "$hosts" ] || die "unexpected extra argument for update: $1"
      hosts="$1"
      shift
      ;;
    esac
  done
  if [ "$#" -gt 0 ]; then
    [ -z "$hosts" ] || die "unexpected extra arguments for update: $*"
    [ "$#" -eq 1 ] || die "unexpected extra arguments for update: ${*:2}"
    hosts="$1"
  fi

  flake=$(resolve_flake)
  if [ "$mode" != dev ] && [ "$dry_run" -eq 0 ]; then
    note "pulling $flake"
    git -C "$flake" pull --ff-only
  fi
  if [ "$mode" = lock ] && [ "$dry_run" -eq 0 ]; then
    note "relocking flake inputs"
    nix flake update --flake "$flake"
    if ! git -C "$flake" diff --quiet -- flake.lock; then
      git -C "$flake" commit -m "chore(flake): relock inputs" -- flake.lock
    fi
  fi

  read_fleet_hosts "$flake" "$hosts"
  for host in "${HOSTS[@]}"; do
    if ! switch_one_host "$flake" "$action" "$dry_run" "$host"; then
      note "warning: update failed for $host (continuing fleet)"
      failures=$((failures + 1))
    fi
  done

  print_flux_status
  [ "$failures" -eq 0 ] || die "$failures host(s) failed during fleet update"

  if [ "$mode" = lock ] && [ "$dry_run" -eq 0 ] && [ -n "$(git -C "$flake" log '@{u}..' --oneline 2>/dev/null || true)" ]; then
    note "pushing $flake"
    git -C "$flake" push
  fi
}

cmd_activate() {
  local closure="${1:-}" resolved
  [ -n "$closure" ] || die "activate needs a store path"
  # Canonicalize first: a plain prefix test accepts /nix/store/../tmp/evil,
  # and this runs as root inside the pkexec child, so an attacker who can
  # write under /tmp could otherwise land a fake switch-to-configuration.
  resolved=$(realpath -e -- "$closure" 2>/dev/null) ||
    die "no such path: $closure"
  case "$resolved" in
  /nix/store/*) ;;
  *) die "refusing to activate a path outside /nix/store: $resolved" ;;
  esac
  [ -x "${resolved}/bin/switch-to-configuration" ] ||
    die "not a system closure: $resolved"
  [ -x "$resolved/sw/bin/ks-dotfiles-preflight" ] ||
    die "system has no dotfiles preflight: $resolved"
  "$resolved/sw/bin/ks-dotfiles-preflight" || die "dotfiles preflight failed; system not installed"
  # Register the generation in the system profile before switching, so the
  # boot menu and `nix-env --list-generations` agree with what is running.
  nix-env --profile /nix/var/nix/profiles/system --set "$resolved"
  "${resolved}/bin/switch-to-configuration" switch
}

cmd_approve() {
  local reason='' helper
  while [ "$#" -gt 0 ]; do
    case "$1" in
    --reason)
      reason="${2:-}"
      shift 2
      ;;
    --)
      shift
      break
      ;;
    *) die "unknown flag for approve: $1" ;;
    esac
  done
  [ -n "$reason" ] || die "--reason is required"
  [ "$#" -gt 0 ] || die "missing command after --"

  helper=$(command -v keystone-approve-exec || true)
  if [ -z "$helper" ] && [ -x /run/current-system/sw/bin/keystone-approve-exec ]; then
    helper=/run/current-system/sw/bin/keystone-approve-exec
  fi
  [ -n "$helper" ] ||
    die "keystone-approve-exec is not available. Enable keystone.security.privilegedApproval on this host first."

  # The helper owns allowlist matching. Ask it first so a rejected request
  # never raises an authentication prompt.
  "$helper" --validate --reason "$reason" -- "$@" >/dev/null ||
    die "approval request rejected by policy"

  if [ "$(id -u)" = 0 ] || [ -n "${KS_APPROVE_EXECUTING:-}" ]; then
    exec "$helper" --reason "$reason" -- "$@"
  fi
  if [ -n "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ] && command -v pkexec >/dev/null 2>&1; then
    exec pkexec "$helper" --reason "$reason" -- "$@"
  fi
  exec sudo "$helper" --reason "$reason" -- "$@"
}

# The Walker update provider calls `ks menu update entries` on every menu
# open and `ks menu update dispatch <token>` on activation. Its backend was
# the Rust update-menu; nothing replaced it. Emit no entries rather than
# leaving the provider to parse an error, so the rest of the menu still
# works. Deploy from a terminal with `ks update`.
cmd_menu() {
  [ "${1:-}" = update ] || die "usage: ks menu update {entries|dispatch TOKEN}"
  case "${2:-}" in
  entries) printf '[]\n' ;;
  dispatch)
    note "the update menu is not available; run 'ks update' from a terminal"
    ;;
  *) die "usage: ks menu update {entries|dispatch TOKEN}" ;;
  esac
}

# .sops.yaml is derived, never authored. Its inputs are hosts.nix (each host's
# hostPublicKey) and secrets/recipients.nix (admin identities, plus which hosts
# may read the shared and per-service files). ssh-ed25519 keys become age
# recipients via ssh-to-age; age1... values pass through untouched.
#
# Rule order is part of the contract, because a regenerated file must be
# byte-identical when the inputs have not changed: per-host files first,
# alphabetically, then secrets/services/*, then everything else -- each group
# sorted by pattern, and every rule carrying all admin recipients.
SOPS_YAML_HEADER="# GENERATED by 'ks secrets sync' — do not edit by hand."

# Prefer the YubiKey age identity when the caller has not chosen one, so the
# two commands that decrypt — `rekey` and `edit` — cannot drift apart on which
# key they use. `sync` only rewrites .sops.yaml and never calls this.
#
# The identity file lists EVERY registered key. age tries each stub in turn, so
# handing sops the whole file makes it ask for a key that is not plugged in and
# wait for the operator to skip it. Offer only the keys ykman reports as
# connected. Both comment formats are accepted: `# serial:NNN` as written by
# the age-yubikey module, and `# Serial: NNN, Slot: N` as printed by
# `age-plugin-yubikey --list`.
SOPS_IDENTITY_TMPDIR=""
sops_identity_cleanup() {
  [ -n "$SOPS_IDENTITY_TMPDIR" ] || return 0
  rm -rf "$SOPS_IDENTITY_TMPDIR"
  SOPS_IDENTITY_TMPDIR=""
}

sops_age_identity() {
  local identity="${SOPS_AGE_KEY_FILE:-$HOME/.age/yubikey-identity.txt}"
  [ -f "$identity" ] || return 0
  export SOPS_AGE_KEY_FILE="$identity"

  # A file with no plugin stub needs no device; keep software identities and
  # do not make ykman a dependency of every secrets command.
  grep -q '^AGE-PLUGIN-YUBIKEY-' "$identity" || return 0
  command -v ykman >/dev/null || {
    note "ykman is not installed; offering every registered YubiKey identity"
    return 0
  }

  local present
  present="$(ykman list --serials 2>/dev/null | grep -E '^[0-9]+$' || true)"
  if [ -z "$present" ]; then
    note "no YubiKey is connected; insert the key that holds an age identity"
    return 0
  fi

  local runtime_dir="${XDG_RUNTIME_DIR:-/dev/shm}"
  [ -d "$runtime_dir" ] && [ -w "$runtime_dir" ] || runtime_dir="$(dirname "$identity")"
  SOPS_IDENTITY_TMPDIR="$(umask 077 && mktemp -d --tmpdir="$runtime_dir" ks-age-identity.XXXXXX)" || return 0
  trap sops_identity_cleanup EXIT INT TERM

  local filtered="$SOPS_IDENTITY_TMPDIR/identities.txt"
  if ! (umask 077 && awk -v serials="$present" '
    BEGIN {
      n = split(serials, list, "\n")
      for (i = 1; i <= n; i++) connected[list[i]] = 1
      keep = 0
      have_serial = 0
    }
    /^#[[:space:]]*[Ss]erial:/ {
      serial = $0
      sub(/^#[[:space:]]*[Ss]erial:[[:space:]]*/, "", serial)
      sub(/[^0-9].*$/, "", serial)
      keep = (serial in connected)
      have_serial = 1
      if (keep) print
      next
    }
    /^AGE-PLUGIN-YUBIKEY-/ {
      # A stub with no serial comment of its own cannot be attributed to a
      # key; without this it inherits the decision made for the stub above.
      # bin/sops-with-present-yubikey in ks-config makes the same check. Keep
      # the two in step until the filter lives in one place.
      if (!have_serial) exit 2
      if (keep) print
      keep = 0
      have_serial = 0
      next
    }
    { print }
  ' "$identity" >"$filtered"); then
    note "each YubiKey identity in $identity must have its own Serial comment"
    return 0
  fi

  grep -q '^AGE-PLUGIN-YUBIKEY-' "$filtered" || {
    note "no connected YubiKey matches an identity in $identity"
    return 0
  }

  export SOPS_AGE_KEY_FILE="$filtered"

  # Say what is about to be asked for. The three PINs on one key are easy to
  # confuse, and each has its own retry counter and its own recovery path.
  local serial_list
  serial_list="$(printf '%s' "$present" | tr '\n' ' ')"
  note "decrypting with the PIV applet on YubiKey ${serial_list% }(age-plugin-yubikey)"
  note "PIV PIN, 6-8 characters — not the FIDO2 PIN used by ssh and LUKS; 3 wrong tries need the PUK"
}

age_recipient() {
  local value="$1"
  case "$value" in
  age1*) printf '%s\n' "$value" ;;
  ssh-ed25519\ *)
    printf '%s\n' "$value" | ssh-to-age 2>/dev/null ||
      die "ssh-to-age failed for: $value"
    ;;
  *) die "unsupported recipient (want age1... or ssh-ed25519 ...): $value" ;;
  esac
}

secrets_repo_root() {
  local root
  root="$(resolve_flake)"
  [ -f "$root/hosts.nix" ] || die "no hosts.nix at $root"
  [ -f "$root/secrets/recipients.nix" ] || die "no secrets/recipients.nix at $root"
  printf '%s\n' "$root"
}

secrets_sync() {
  local root admins hosts rules host regex age
  root="$(secrets_repo_root)"

  # Admin recipients, ordered by admin name so the output is stable.
  admins=""
  while read -r _name value; do
    [ -n "$_name" ] || continue
    admins="${admins}$(age_recipient "$value"),"
  done < <(nix eval --json --file "$root/secrets/recipients.nix" |
    jq -r '.admins | to_entries | sort_by(.key)[] | "\(.key) \(.value)"')
  [ -n "$admins" ] || die "secrets/recipients.nix declares no admins"

  # Every host with a hostPublicKey, alphabetically, each reading its own file.
  hosts="$(nix eval --json --file "$root/hosts.nix" |
    jq -r 'to_entries | map(select(.value.hostPublicKey)) | sort_by(.key)[] |
           "\(.key)\t\(.value.hostPublicKey)"')"

  rules=""
  while IFS=$'\t' read -r host key; do
    [ -n "$host" ] || continue
    rules="${rules}  - path_regex: secrets/${host}\\.yaml"$'\n'
    rules="${rules}    age: ${admins}$(age_recipient "$key")"$'\n'
  done <<<"$hosts"

  # Shared and per-service files: services first, then the rest, each group
  # sorted by pattern. jq's sort_by keeps that ordering explicit.
  while IFS=$'\t' read -r regex hostlist; do
    [ -n "$regex" ] || continue
    age="$admins"
    for host in $hostlist; do
      key="$(jq -r --arg h "$host" '.[$h].hostPublicKey // empty' <<<"$(nix eval --json --file "$root/hosts.nix")")"
      [ -n "$key" ] ||
        die "host '$host' in secrets/recipients.nix has no hostPublicKey in hosts.nix"
      age="${age}$(age_recipient "$key"),"
    done
    rules="${rules}  - path_regex: ${regex}"$'\n'
    rules="${rules}    age: ${age%,}"$'\n'
  done < <(nix eval --json --file "$root/secrets/recipients.nix" |
    jq -r '.files | to_entries
           | map(. + {g: (if (.key | startswith("secrets/services/")) then 0 else 1 end)})
           | sort_by(.g, .key)[]
           | "\(.key)\t\(.value.hosts | join(" "))"')

  {
    printf '%s\n' "$SOPS_YAML_HEADER"
    printf 'creation_rules:\n'
    printf '%s' "$rules"
  } >"$root/.sops.yaml"
  echo "wrote $root/.sops.yaml"
}

# Regenerate .sops.yaml, then re-encrypt every sops file under secrets/ for the
# new recipient set. This decrypts each file, so it needs an admin identity --
# a YubiKey (PIN + touch) or the ssh key. It cannot run unattended.
secrets_rekey() {
  local root file failed=0
  secrets_sync
  root="$(secrets_repo_root)"
  sops_age_identity
  while IFS= read -r file; do
    # A sops file carries its own metadata; cheaper than parsing every format.
    grep -qE '^\s*(mac|"mac"):' "$file" 2>/dev/null || continue
    echo "==> sops updatekeys $file"
    (cd "$root" && sops updatekeys --yes "$file") || failed=$((failed + 1))
  done < <(find "$root/secrets" -type f | sort)
  [ "$failed" -eq 0 ] || die "$failed file(s) failed to re-encrypt"
}

cmd_secrets() {
  local subcommand="${1:-}"
  shift || true
  case "$subcommand" in
  edit)
    [ "$#" -gt 0 ] || die "usage: ks secrets edit FILE"
    sops_age_identity
    # Not exec: the EXIT trap must run to remove the filtered identity file.
    sops "$@"
    exit $?
    ;;
  sync) secrets_sync ;;
  rekey) secrets_rekey ;;
  *) die "usage: ks secrets edit FILE | ks secrets sync | ks secrets rekey" ;;
  esac
}

cmd_hardware_key() {
  local subcommand="${1:-}"
  shift || true
  case "$subcommand" in
  doctor)
    command -v ks-hardware-key-audit >/dev/null 2>&1 ||
      die "ks-hardware-key-audit is not on PATH"
    # The audit script defaults --flake to $PWD and requires --host. Feed it
    # what ks already resolved unless the caller named them.
    case " $* " in
    *" --flake "*) ;;
    *) set -- --flake "$(resolve_flake)" "$@" ;;
    esac
    case " $* " in
    *" --host "*) ;;
    *) set -- --host "$HOSTNAME" "$@" ;;
    esac
    exec ks-hardware-key-audit "$@"
    ;;
  register) hardware_key_register "$@" ;;
  *) die "usage: ks hardware-key {doctor|register}" ;;
  esac
}

# Enroll a physically connected token and print the blocks a consumer
# flake needs. Reads the token; never writes to the flake. Paste the output,
# review it, and commit it — enrollment is a fact about hardware, so a human
# confirms it lands in git.
hardware_key_register() {
  local name='' serial='' owner="${USER:-}" repo='' handle handle_source age_recipient pam_fragment
  local pubkey keytype keydata
  name="${1:-}"
  [ -n "$name" ] || die "usage: ks hardware-key register NAME [--serial S] [--owner U] [--repo DIR]"
  shift
  while [ "$#" -gt 0 ]; do
    case "$1" in
    --serial)
      serial="${2:-}"
      shift 2
      ;;
    --owner)
      owner="${2:-}"
      shift 2
      ;;
    --repo)
      repo="${2:-}"
      shift 2
      ;;
    *) die "unknown flag for register: $1" ;;
    esac
  done
  [ -n "$owner" ] || die "--owner is required when \$USER is unset"
  [ -n "$repo" ] || repo=$(resolve_flake)

  if [ -z "$serial" ]; then
    # One enumeration: ykman is a Python process talking to the token.
    local -a serials
    mapfile -t serials < <(ykman list --serials)
    [ "${#serials[@]}" -gt 0 ] || die "no hardware key detected. Insert one, or pass --serial."
    [ "${#serials[@]}" -eq 1 ] ||
      die "more than one hardware key is connected. Pass --serial to choose one."
    serial="${serials[0]}"
  fi
  note "using token serial ${serial}"

  handle="${repo}/hardware-keys/${name}"
  handle_source="./hardware-keys/${name}"
  if [ -f "${repo}/modules/keys.nix" ]; then
    handle_source="../hardware-keys/${name}"
  fi
  mkdir -p "${repo}/hardware-keys"
  if [ -e "$handle" ]; then
    note "reusing the existing key handle at ${handle}"
  else
    note "touch the token to create a resident credential"
    ssh-keygen -t ed25519-sk -O resident -O application="ssh:${name}" \
      -C "${owner}-${name}" -N '' -f "$handle"
  fi
  read -r keytype keydata _ <"${handle}.pub"
  pubkey="$keytype $keydata"

  age_recipient=$(age-plugin-yubikey --list |
    grep -A1 "Serial: ${serial}" | grep -m1 -o 'age1yubikey1[a-z0-9]*' || true)
  [ -n "$age_recipient" ] ||
    note "no age recipient found for ${serial}; run 'age-plugin-yubikey' to generate one"

  note "touch the token again to create the PAM/U2F registration"
  pam_fragment=$(pamu2fcfg -o "pam://$HOSTNAME" -i "pam://$HOSTNAME" |
    sed "s/^${owner}://" || true)

  cat <<EOF

# Add to keystone.hardwareKeys — presence enables the key fleet-wide.
keystone.hardwareKeys.${name} = "${serial}";

# Add to keystone.hardwareKeyRegistrations.
keystone.hardwareKeyRegistrations.${name} = {
  owner = "${owner}";
  sshPublicKeys = [ "${pubkey}" ];
  pamU2f = [ "${pam_fragment}" ];
  ageRecipients = [ "${age_recipient}" ];
};

# Add to the keystone.keys module. handleSource is relative to that file.
keystone.keys.${owner}.hardwareKeys.${name} = {
  publicKey = "${pubkey}";
  handleSource = ${handle_source};
};

# Key handle written to ${handle}{,.pub}. Commit both.
EOF
}

main() {
  local command
  while [ "$#" -gt 0 ]; do
    case "$1" in
    --flake)
      FLAKE="${2:-}"
      shift 2
      ;;
    -h | --help | help)
      usage
      exit 0
      ;;
    *) break ;;
    esac
  done

  command="${1:-}"
  [ -n "$command" ] || {
    usage
    exit 1
  }
  shift

  case "$command" in
  build) cmd_build "$@" ;;
  switch) cmd_switch "$@" ;;
  update) cmd_update "$@" ;;
  activate) cmd_activate "$@" ;;
  approve) cmd_approve "$@" ;;
  hardware-key) cmd_hardware_key "$@" ;;
  menu) cmd_menu "$@" ;;
  secrets) cmd_secrets "$@" ;;
  *) die "unknown command: ${command}. Run 'ks --help'." ;;
  esac
}

main "$@"
