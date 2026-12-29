#!/usr/bin/env bash
set -euo pipefail

ORIG_ARGS=("$@")

CONFIG_DIR="${KS_HOME_CONFIG_DIR:-/etc/keystone/home}"
USERS_JSON="${CONFIG_DIR}/users.json"
DEFAULTS_JSON="${CONFIG_DIR}/defaults.json"
EVAL_PRODUCT_NIX="${CONFIG_DIR}/eval-product.nix"

BUILD_ONLY=0
FORCE=0
OFFLINE_OVERRIDE=""
FLAKE_OVERRIDE=""
TARGET_USER=""

usage() {
  cat >&2 <<'EOF'
Usage: ks-home-apply [--build] [--force] [--offline] [--flake <ref>] [username]

Reconciles a user's out-of-band Home Manager environment using the flake
declared in /etc/keystone/home/users.json (or the upstream product default
in /etc/keystone/home/defaults.json for imperative/new users).
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --build)
      BUILD_ONLY=1
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --offline)
      OFFLINE_OVERRIDE="true"
      shift
      ;;
    --flake)
      if [ "$#" -lt 2 ]; then
        echo "ks-home-apply: --flake requires an argument" >&2
        exit 2
      fi
      FLAKE_OVERRIDE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "ks-home-apply: unknown option: $1" >&2
      usage
      exit 2
      ;;
    *)
      if [ -n "$TARGET_USER" ]; then
        echo "ks-home-apply: unexpected extra argument: $1" >&2
        usage
        exit 2
      fi
      TARGET_USER="$1"
      shift
      ;;
  esac
done

if [ -z "$TARGET_USER" ]; then
  TARGET_USER="${USER:-$(id -un)}"
fi

# Always execute evaluation and Home Manager activation under TARGET_USER's
# real credentials (UID + primary/supplementary GIDs) so root invocations such
# as `sudo ks-home-apply alice` never leave root-owned files in a user's home.
CURRENT_USER="$(id -un)"
if [ "$CURRENT_USER" != "$TARGET_USER" ]; then
  if [ "$(id -u)" -eq 0 ]; then
    exec runuser -u "$TARGET_USER" -- "$0" "${ORIG_ARGS[@]}"
  else
    echo "ks-home-apply: must run as ${TARGET_USER} or root (currently ${CURRENT_USER})" >&2
    exit 1
  fi
fi

passwd_entry="$(getent passwd "$TARGET_USER" 2>/dev/null || true)"
if [ -n "$passwd_entry" ]; then
  HOME_DIR="${KS_HOME_DIR_OVERRIDE:-$(printf '%s\n' "$passwd_entry" | cut -d: -f6)}"
  GECOS_NAME="$(printf '%s\n' "$passwd_entry" | cut -d: -f5 | cut -d, -f1)"
else
  HOME_DIR="${KS_HOME_DIR_OVERRIDE:-${HOME:-/home/${TARGET_USER}}}"
  GECOS_NAME=""
fi

STATE_DIR="${HOME_DIR}/.local/state/keystone"
STAMP_FILE="${STATE_DIR}/home-applied.json"
LOCK_FILE="${STATE_DIR}/home-apply.lock"

# Serialize reconciliation per target user across direct CLI calls and
# ks-home-apply@<user>.service BEFORE reading users.json/defaults.json so a
# queued invocation always evaluates the latest declaration after acquiring
# the lock and cannot clobber a newer reconciliation.
mkdir -p "$STATE_DIR"
exec 9>"$LOCK_FILE"
flock 9

if [ ! -f "$DEFAULTS_JSON" ]; then
  echo "ks-home-apply: missing ${DEFAULTS_JSON}" >&2
  exit 1
fi

if [ -f "$USERS_JSON" ] && jq -e --arg u "$TARGET_USER" 'has($u)' "$USERS_JSON" >/dev/null; then
  USER_ENABLED="$(jq -r --arg u "$TARGET_USER" '.[$u].enable' "$USERS_JSON")"
  if [ "$USER_ENABLED" != "true" ] && [ -z "$FLAKE_OVERRIDE" ] && [ "$FORCE" -ne 1 ]; then
    echo "ks-home-apply: out-of-band home management disabled for ${TARGET_USER}; skipping"
    exit 0
  fi
  FLAKE_REF="$(jq -r --arg u "$TARGET_USER" '.[$u].flake // ""' "$USERS_JSON")"
  OFFLINE="$(jq -r --arg u "$TARGET_USER" '.[$u].offline' "$USERS_JSON")"
  STATE_VERSION="$(jq -r --arg u "$TARGET_USER" '.[$u].stateVersion' "$USERS_JSON")"
  BACKUP_EXT="$(jq -r --arg u "$TARGET_USER" '.[$u].backupFileExtension' "$USERS_JSON")"
  FULL_NAME="$(jq -r --arg u "$TARGET_USER" '.[$u].fullName // ""' "$USERS_JSON")"
  EMAIL="$(jq -r --arg u "$TARGET_USER" '.[$u].email // ""' "$USERS_JSON")"
  TERMINAL_ENABLE="$(jq -r --arg u "$TARGET_USER" 'if (.[$u] | has("terminalEnable")) then .[$u].terminalEnable else true end' "$USERS_JSON")"
  SSH_AUTO_LOAD="$(jq -r --arg u "$TARGET_USER" '.[$u].sshAutoLoad // false' "$USERS_JSON")"
  SSH_PUBLIC_KEYS_JSON="$(jq -c --arg u "$TARGET_USER" '.[$u].sshPublicKeys // []' "$USERS_JSON")"
else
  FLAKE_REF="$(jq -r '.defaultFlake // ""' "$DEFAULTS_JSON")"
  OFFLINE="$(jq -r '.offline // false' "$DEFAULTS_JSON")"
  STATE_VERSION="$(jq -r '.stateVersion // "25.05"' "$DEFAULTS_JSON")"
  BACKUP_EXT="$(jq -r '.backupFileExtension // "hm-backup"' "$DEFAULTS_JSON")"
  FULL_NAME="$GECOS_NAME"
  EMAIL=""
  TERMINAL_ENABLE="true"
  SSH_AUTO_LOAD="false"
  SSH_PUBLIC_KEYS_JSON="[]"
fi

DESKTOP_ENV="$(jq -r '.desktopEnvironment // "hyprland"' "$DEFAULTS_JSON")"
UPDATE_CHANNEL="$(jq -r '.updateChannel // "stable"' "$DEFAULTS_JSON")"
EVAL_HASH="$(jq -r '.evalProduct // ""' "$DEFAULTS_JSON")"

if [ -n "$FLAKE_OVERRIDE" ]; then
  FLAKE_REF="$FLAKE_OVERRIDE"
fi
if [ -n "$OFFLINE_OVERRIDE" ]; then
  OFFLINE="$OFFLINE_OVERRIDE"
fi

if [ -z "$FLAKE_REF" ] || [ "$FLAKE_REF" = "null" ]; then
  echo "ks-home-apply: no home flake configured for ${TARGET_USER}; skipping"
  exit 0
fi

IS_BUILTIN_PRODUCT=0
case "$FLAKE_REF" in
  ks-desktop|ks-terminal)
    IS_BUILTIN_PRODUCT=1
    ;;
esac

# For immutable store-pinned product flakes (`ks-desktop` / `ks-terminal`), all
# evaluation inputs are captured in INPUT_KEY, so a matching stamp can reuse the
# cached activationPackage store path without re-evaluating Nix. Always run the
# idempotent Home Manager activate script afterwards so drifted/deleted managed
# files or manually switched generations are restored to the declared state.
INPUT_KEY="$(jq -nc \
  --arg user "$TARGET_USER" \
  --arg home "$HOME_DIR" \
  --arg flake "$FLAKE_REF" \
  --arg evalHash "$EVAL_HASH" \
  --arg stateVersion "$STATE_VERSION" \
  --arg desktopEnv "$DESKTOP_ENV" \
  --arg updateChannel "$UPDATE_CHANNEL" \
  --arg fullName "$FULL_NAME" \
  --arg email "$EMAIL" \
  --arg terminalEnable "$TERMINAL_ENABLE" \
  --arg sshAutoLoad "$SSH_AUTO_LOAD" \
  --argjson sshPublicKeys "$SSH_PUBLIC_KEYS_JSON" \
  '{user: $user, home: $home, flake: $flake, evalHash: $evalHash, stateVersion: $stateVersion, desktopEnvironment: $desktopEnv, updateChannel: $updateChannel, fullName: $fullName, email: $email, terminalEnable: $terminalEnable, sshAutoLoad: $sshAutoLoad, sshPublicKeys: $sshPublicKeys}')"

ACTIVATION_PKG=""
if [ "$FORCE" -ne 1 ] && [ "$IS_BUILTIN_PRODUCT" -eq 1 ] && [ -f "$STAMP_FILE" ]; then
  CURRENT_KEY="$(jq -c 'del(.activationPackage)' "$STAMP_FILE" 2>/dev/null || true)"
  CACHED_PKG="$(jq -r '.activationPackage // ""' "$STAMP_FILE" 2>/dev/null || true)"
  if [ "$CURRENT_KEY" = "$INPUT_KEY" ] && [ -n "$CACHED_PKG" ] && [ -x "${CACHED_PKG}/activate" ]; then
    ACTIVATION_PKG="$CACHED_PKG"
  fi
fi

if [ -z "$ACTIVATION_PKG" ]; then
  NIX_FLAGS=(--no-link --print-out-paths)
  if [ "$OFFLINE" = "true" ]; then
    NIX_FLAGS+=(--offline)
  fi

  if [ "$IS_BUILTIN_PRODUCT" -eq 1 ]; then
    if [ ! -f "$EVAL_PRODUCT_NIX" ]; then
      echo "ks-home-apply: missing product evaluator ${EVAL_PRODUCT_NIX}" >&2
      exit 1
    fi
    ACTIVATION_PKG="$(
      nix build "${NIX_FLAGS[@]}" --impure \
        --file "$EVAL_PRODUCT_NIX" \
        --argstr product "$FLAKE_REF" \
        --argstr username "$TARGET_USER" \
        --argstr homeDirectory "$HOME_DIR" \
        --argstr stateVersion "$STATE_VERSION" \
        --argstr fullName "$FULL_NAME" \
        --argstr email "$EMAIL" \
        --argstr desktopEnvironment "$DESKTOP_ENV" \
        --argstr updateChannel "$UPDATE_CHANNEL" \
        --arg terminalEnable "$TERMINAL_ENABLE" \
        --arg sshAutoLoad "$SSH_AUTO_LOAD" \
        --argstr sshPublicKeysJson "$SSH_PUBLIC_KEYS_JSON" \
        activationPackage
    )"
  else
    if [[ "$FLAKE_REF" == *"#"* ]]; then
      BASE_REF="${FLAKE_REF%%#*}"
      ATTR_NAME="${FLAKE_REF#*#}"
    else
      BASE_REF="$FLAKE_REF"
      HOST_NAME="$(hostname -s 2>/dev/null || hostname)"
      ATTR_NAME="${TARGET_USER}@${HOST_NAME}"
    fi
    ACTIVATION_PKG="$(
      nix build "${NIX_FLAGS[@]}" --no-write-lock-file \
        "${BASE_REF}#homeConfigurations.\"${ATTR_NAME}\".activationPackage"
    )"
  fi
fi

if [ -z "$ACTIVATION_PKG" ] || [ ! -x "${ACTIVATION_PKG}/activate" ]; then
  echo "ks-home-apply: failed to build Home Manager activation package for ${TARGET_USER} (${FLAKE_REF})" >&2
  exit 1
fi

if [ "$BUILD_ONLY" -eq 1 ]; then
  printf '%s\n' "$ACTIVATION_PKG"
  exit 0
fi

DESIRED_STAMP="$(jq -nc --argjson base "$INPUT_KEY" --arg pkg "$ACTIVATION_PKG" '$base + {activationPackage: $pkg}')"

RUN_BACKUP_EXT="${BACKUP_EXT}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
HOME="$HOME_DIR" \
USER="$TARGET_USER" \
HOME_MANAGER_BACKUP_EXT="$RUN_BACKUP_EXT" \
  "${ACTIVATION_PKG}/activate"

mkdir -p "$STATE_DIR"
printf '%s\n' "$DESIRED_STAMP" > "${STAMP_FILE}.tmp"
mv "${STAMP_FILE}.tmp" "$STAMP_FILE"
echo "ks-home-apply: reconciled ${TARGET_USER} from ${FLAKE_REF}"
