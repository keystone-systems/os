#!/usr/bin/env bash
set -euo pipefail

ORIG_ARGS=("$@")
START_MS="$(date +%s%3N)"

CONFIG_DIR="${KS_HOME_CONFIG_DIR:-/etc/keystone/home}"
USERS_JSON="${CONFIG_DIR}/users.json"
DEFAULTS_JSON="${CONFIG_DIR}/defaults.json"
EVAL_PRODUCT_NIX="${CONFIG_DIR}/eval-product.nix"
TRUST_DIR="${CONFIG_DIR}/trust"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

CACHE_TMP=""
cleanup() {
  if [ -n "${CACHE_TMP:-}" ]; then
    rm -rf "$CACHE_TMP"
  fi
}
trap cleanup EXIT

BUILD_ONLY=0
FORCE=0
LOCAL_BUILD=0
OFFLINE_OVERRIDE=""
FLAKE_OVERRIDE=""
TARGET_USER=""

usage() {
  cat >&2 <<'EOF'
Usage: ks-home-apply [--build] [--force] [--offline] [--local-build|--dev] [--flake <ref>] [username]

Reconciles a user's out-of-band Home Manager environment using the flake
declared in /etc/keystone/home/users.json (or the upstream product default
in /etc/keystone/home/defaults.json for imperative/new users).
EOF
}

run_verify_manifest() {
  if [ -n "${KS_HOME_VERIFY_MANIFEST:-}" ]; then
    "$KS_HOME_VERIFY_MANIFEST" "$@"
  elif command -v ks-home-verify-manifest >/dev/null 2>&1; then
    ks-home-verify-manifest "$@"
  elif [ -f "${SCRIPT_DIR}/ks-home-verify-manifest.py" ]; then
    python3 "${SCRIPT_DIR}/ks-home-verify-manifest.py" "$@"
  else
    echo "ks-home-apply: missing ks-home-verify-manifest verifier" >&2
    return 1
  fi
}

detect_system() {
  local sys
  sys="$(jq -r '.system // ""' "$DEFAULTS_JSON")"
  if [ -n "$sys" ]; then
    printf '%s\n' "$sys"
    return 0
  fi
  local arch kernel
  arch="$(uname -m)"
  kernel="$(uname -s | tr '[:upper:]' '[:lower:]')"
  case "$arch" in
    arm64) arch="aarch64" ;;
  esac
  printf '%s-%s\n' "$arch" "$kernel"
}

# Fetch a channel file into $2, setting globals FETCH_RC and FETCH_HTTP.
# Disables ambient curlrc (-q) and URL globbing (-g), bounds download size to
# 1 MiB, and restricts redirects to HTTPS when fetching from an HTTPS URL.
FETCH_RC=0
FETCH_HTTP="000"
fetch_channel_file() {
  local url="$1"
  local out="$2"
  local proto_args=()
  if [[ "$url" == https://* ]]; then
    proto_args=(--proto "=https" --proto-redir "=https")
  fi
  FETCH_RC=0
  FETCH_HTTP="$(
    curl -q -sS -g -L --max-redirs 3 \
      "${proto_args[@]}" \
      --max-filesize 1048576 \
      --connect-timeout 10 \
      --max-time 30 \
      -o "$out" \
      -w '%{http_code}' \
      "$url" 2>/dev/null
  )" || FETCH_RC=$?
  if [ -z "$FETCH_HTTP" ]; then
    FETCH_HTTP="000"
  fi
}

# Resolve an exact remote ref via `git ls-remote` without suffix-match ambiguity
# or option injection. Returns 0 and prints the 40-hex commit SHA on stdout, or
# returns 1 if unresolved/ambiguous.
resolve_remote_ref() {
  local remote_url="$1"
  local ref="$2"

  # Reject option-like or whitespace-containing refs/URLs.
  if [[ -z "$remote_url" || "$remote_url" == -* || "$remote_url" =~ [[:space:]] ]]; then
    return 1
  fi
  if [[ -z "$ref" || "$ref" == -* || "$ref" =~ [[:space:]] ]]; then
    return 1
  fi

  local query_refs=()
  if [ "$ref" = "HEAD" ]; then
    query_refs=(HEAD)
  elif [[ "$ref" == refs/* ]]; then
    query_refs=("$ref" "${ref}^{}")
  else
    query_refs=("refs/heads/${ref}" "refs/tags/${ref}^{}" "refs/tags/${ref}")
  fi

  local out=""
  out="$(
    GIT_TERMINAL_PROMPT=0 \
    GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=10}" \
    timeout 15 git ls-remote -- "$remote_url" "${query_refs[@]}" 2>/dev/null
  )" || return 1

  local sha rname
  local head_sha="" tag_peeled_sha="" tag_sha="" exact_sha=""
  while IFS=$'\t ' read -r sha rname _; do
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || continue
    if [ "$ref" = "HEAD" ] && [ "$rname" = "HEAD" ]; then
      exact_sha="$sha"
    elif [ "$rname" = "refs/heads/${ref}" ]; then
      head_sha="$sha"
    elif [ "$rname" = "refs/tags/${ref}^{}" ]; then
      tag_peeled_sha="$sha"
    elif [ "$rname" = "refs/tags/${ref}" ]; then
      tag_sha="$sha"
    elif [ "$rname" = "${ref}^{}" ]; then
      tag_peeled_sha="$sha"
    elif [ "$rname" = "$ref" ]; then
      exact_sha="$sha"
    fi
  done <<< "$out"

  # Prefer peeled commit SHA for annotated tags, then exact/branch/lightweight tag.
  local resolved=""
  if [ -n "$exact_sha" ] && [ -z "$tag_peeled_sha" ]; then
    resolved="$exact_sha"
  elif [ -n "$head_sha" ] && [ -z "$tag_peeled_sha" ] && [ -z "$tag_sha" ]; then
    resolved="$head_sha"
  elif [ -n "$tag_peeled_sha" ] && [ -z "$head_sha" ]; then
    resolved="$tag_peeled_sha"
  elif [ -n "$tag_sha" ] && [ -z "$head_sha" ]; then
    resolved="$tag_sha"
  fi

  if [[ "$resolved" =~ ^[0-9a-f]{40}$ ]]; then
    printf '%s\n' "$resolved"
    return 0
  fi
  return 1
}

resolve_flake_rev() {
  local base_ref="$1"
  local query=""
  local clean_ref="$base_ref"

  if [[ "$base_ref" == *"?"* ]]; then
    clean_ref="${base_ref%%\?*}"
    query="${base_ref#*\?}"
  fi

  # Parse query parameters explicitly; fall back on unsupported modifiers (such
  # as ?dir=, ?host=, ?submodules=) whose source semantics cannot be represented
  # by a bare commit rev alone.
  local q_rev="" q_ref=""
  if [ -n "$query" ]; then
    local pair key val
    local IFS='&'
    for pair in $query; do
      [ -n "$pair" ] || continue
      if [[ "$pair" != *"="* ]]; then
        return 1
      fi
      key="${pair%%=*}"
      val="${pair#*=}"
      case "$key" in
        rev) q_rev="$val" ;;
        ref) q_ref="$val" ;;
        *) return 1 ;;
      esac
    done
  fi

  # 1. `path:` refs copy gitignored/untracked files directly, so commit HEAD or
  #    query `?rev=` cannot reliably identify the evaluated tree. Fall back.
  case "$clean_ref" in
    path:*)
      return 1
      ;;
  esac

  # 2. Local git directory or `git+file://` checkout: always validate the local
  #    checkout and cleanliness before accepting any revision.
  case "$clean_ref" in
    /*|./*|../*|git+file://*)
      local is_git_file=false
      local local_path="$clean_ref"
      if [[ "$clean_ref" == git+file://* ]]; then
        is_git_file=true
        local_path="${clean_ref#git+file://}"
      fi
      # Plain local paths evaluate the working tree directly; reject ?rev=/?ref=.
      if [ "$is_git_file" = "false" ] && { [ -n "$q_rev" ] || [ -n "$q_ref" ]; }; then
        return 1
      fi
      # If git+file:// specifies ?ref= without ?rev=, fall back to local Nix.
      if [ -n "$q_ref" ] && [ -z "$q_rev" ]; then
        return 1
      fi
      if [ -d "$local_path" ] && git -C "$local_path" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        # Subdirectory flakes inside a larger Git repo share the repo's HEAD
        # commit but evaluate a different directory; fall back unless at root.
        local repo_prefix=""
        if ! repo_prefix="$(git -C "$local_path" rev-parse --show-prefix 2>/dev/null)"; then
          return 1
        fi
        if [ -n "$repo_prefix" ]; then
          echo "ks-home-apply: local flake ${local_path} is a repository subdirectory (${repo_prefix}); falling back to local build" >&2
          return 1
        fi
        local status_out=""
        if ! status_out="$(git -C "$local_path" status --porcelain 2>/dev/null)"; then
          echo "ks-home-apply: failed to inspect git status for ${local_path}; falling back to local build" >&2
          return 1
        fi
        if [ -n "$status_out" ]; then
          echo "ks-home-apply: local checkout ${local_path} is dirty; skipping signed cache and falling back to local build" >&2
          return 1
        fi
        if [ -n "$q_rev" ]; then
          if [[ "$q_rev" =~ ^[0-9a-f]{40}$ ]] && git -C "$local_path" cat-file -e "${q_rev}^{commit}" 2>/dev/null; then
            printf '%s\n' "$q_rev"
            return 0
          fi
          return 1
        fi
        local candidate=""
        candidate="$(git -C "$local_path" rev-parse HEAD 2>/dev/null || true)"
        if [[ "$candidate" =~ ^[0-9a-f]{40}$ ]]; then
          printf '%s\n' "$candidate"
          return 0
        fi
      fi
      return 1
      ;;
  esac

  # 3. Remote git/forge refs with an explicit ?rev=<40-hex> unambiguously
  #    identify the exact commit Nix will fetch.
  if [ -n "$q_rev" ]; then
    case "$clean_ref" in
      github:*|gitlab:*|git+https://*|git+http://*|git+ssh://*|git://*)
        if [[ "$q_rev" =~ ^[0-9a-f]{40}$ ]]; then
          printf '%s\n' "$q_rev"
          return 0
        fi
        ;;
    esac
    return 1
  fi

  # 4. github:/gitlab: refs (supporting /<rev>, /<ref>, or ?ref=<ref>)
  if [[ "$clean_ref" =~ ^(github|gitlab):([^/?#]+/[^/?#]+)(/([^?#]+))?$ ]]; then
    local forge="${BASH_REMATCH[1]}"
    local repo="${BASH_REMATCH[2]}"
    local path_ref="${BASH_REMATCH[4]:-}"
    if [ -n "$path_ref" ] && [ -n "$q_ref" ]; then
      return 1
    fi
    local target_ref="${path_ref:-${q_ref:-HEAD}}"
    if [[ "$target_ref" =~ ^[0-9a-f]{40}$ ]]; then
      printf '%s\n' "$target_ref"
      return 0
    fi
    local host="github.com"
    if [ "$forge" = "gitlab" ]; then
      host="gitlab.com"
    fi
    resolve_remote_ref "https://${host}/${repo}.git" "$target_ref"
    return $?
  fi

  # 5. git+https:// or git+ssh:// remote ref
  if [[ "$clean_ref" == git+https://* || "$clean_ref" == git+ssh://* ]]; then
    local remote_url="${clean_ref#git+}"
    local target_ref="${q_ref:-HEAD}"
    resolve_remote_ref "$remote_url" "$target_ref"
    return $?
  fi

  return 1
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
    --local-build|--dev)
      LOCAL_BUILD=1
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

# Serialize mutating reconciliation per target user across direct CLI calls and
# ks-home-apply@<user>.service BEFORE reading users.json/defaults.json so a
# queued invocation always evaluates the latest declaration after acquiring
# the lock and cannot clobber a newer reconciliation.
# Read-only `--build` does NOT acquire or block on `$LOCK_FILE` so pre-fetch
# and build checks can run in parallel.
if [ "$BUILD_ONLY" -ne 1 ]; then
  mkdir -p "$STATE_DIR"
  exec 9>"$LOCK_FILE"
  flock 9
fi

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
SIGNED_CACHE_ENABLE="$(jq -r '.signedCache.enable // false' "$DEFAULTS_JSON")"
SIGNED_CACHE_CHANNEL_URL="$(jq -r '.signedCache.channelUrl // ""' "$DEFAULTS_JSON")"
SIGNED_CACHE_SUBSTITUTER="$(jq -r '.signedCache.substituter // ""' "$DEFAULTS_JSON")"
SIGNED_CACHE_HAS_ROOT_CA="$(jq -r '.signedCache.hasRootCa // false' "$DEFAULTS_JSON")"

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
RECONCILE_SOURCE="local-eval"
RESOLVED_REV=""

if [ "$FORCE" -ne 1 ] && [ "$IS_BUILTIN_PRODUCT" -eq 1 ] && [ -f "$STAMP_FILE" ]; then
  CURRENT_KEY="$(jq -c 'del(.activationPackage, .source, .rev, .durationMs)' "$STAMP_FILE" 2>/dev/null || true)"
  CACHED_PKG="$(jq -r '.activationPackage // ""' "$STAMP_FILE" 2>/dev/null || true)"
  if [ "$CURRENT_KEY" = "$INPUT_KEY" ] && [ -n "$CACHED_PKG" ] && [ -x "${CACHED_PKG}/activate" ]; then
    ACTIVATION_PKG="$CACHED_PKG"
    RECONCILE_SOURCE="local-stamp"
  fi
fi

BASE_REF=""
ATTR_NAME=""
if [ "$IS_BUILTIN_PRODUCT" -eq 0 ]; then
  if [[ "$FLAKE_REF" == *"#"* ]]; then
    BASE_REF="${FLAKE_REF%%#*}"
    ATTR_NAME="${FLAKE_REF#*#}"
  else
    BASE_REF="$FLAKE_REF"
    HOST_NAME="$(hostname -s 2>/dev/null || hostname)"
    ATTR_NAME="${TARGET_USER}@${HOST_NAME}"
  fi
fi

# Cache-first, zero-eval resolution for non-builtin flake refs when signedCache
# is enabled (bypassed by --offline or --local-build/--dev).
if [ -z "$ACTIVATION_PKG" ] \
  && [ "$IS_BUILTIN_PRODUCT" -eq 0 ] \
  && [ "$SIGNED_CACHE_ENABLE" = "true" ] \
  && [ "$OFFLINE" != "true" ] \
  && [ "$LOCAL_BUILD" -ne 1 ]; then

  if [ -z "$SIGNED_CACHE_CHANNEL_URL" ] || [ -z "$SIGNED_CACHE_SUBSTITUTER" ]; then
    echo "ks-home-apply: signedCache is enabled but channelUrl or substituter is missing; failing closed" >&2
    exit 1
  fi

  if [[ ! "$ATTR_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._@+-]*$ ]] || [[ "$ATTR_NAME" == *".."* ]]; then
    echo "ks-home-apply: unsafe homeConfigurations attribute name '${ATTR_NAME}' for signed cache lookup; failing closed" >&2
    exit 1
  fi

  TARGET_SYSTEM="$(detect_system)"
  if [[ ! "$TARGET_SYSTEM" =~ ^[a-z0-9_]+-[a-z0-9_]+$ ]]; then
    echo "ks-home-apply: invalid system string '${TARGET_SYSTEM}'; failing closed" >&2
    exit 1
  fi

  TARGET_REV="$(resolve_flake_rev "$BASE_REF" || true)"
  if [ -n "$TARGET_REV" ]; then
    CACHE_TMP="$(mktemp -d)"
    URL_BASE="${SIGNED_CACHE_CHANNEL_URL%/}/${TARGET_SYSTEM}/${ATTR_NAME}/${TARGET_REV}"
    fetch_channel_file "${URL_BASE}/manifest.json" "${CACHE_TMP}/manifest.json"

    if [ "$FETCH_RC" -eq 0 ] && [ "$FETCH_HTTP" = "200" ]; then
      # Manifest is present on the channel: from this point on, ANY verification
      # or signature failure MUST fail closed (never silently fall back).
      fetch_channel_file "${URL_BASE}/manifest.json.sig" "${CACHE_TMP}/manifest.json.sig"
      if [ "$FETCH_RC" -ne 0 ] || [ "$FETCH_HTTP" != "200" ]; then
        echo "ks-home-apply: signed cache manifest present without signature (HTTP ${FETCH_HTTP}, curl rc=${FETCH_RC}); failing closed" >&2
        exit 1
      fi

      VERIFY_ARGS=(
        --manifest "${CACHE_TMP}/manifest.json"
        --signature "${CACHE_TMP}/manifest.json.sig"
        --trust-dir "$TRUST_DIR"
        --rev "$TARGET_REV"
        --attr "$ATTR_NAME"
        --system "$TARGET_SYSTEM"
        --defaults-json "$DEFAULTS_JSON"
      )

      if [ "$SIGNED_CACHE_HAS_ROOT_CA" = "true" ] || [ -f "${TRUST_DIR}/root-ca.pem" ]; then
        fetch_channel_file "${URL_BASE}/manifest.json.cert" "${CACHE_TMP}/manifest.json.cert"
        if [ "$FETCH_RC" -eq 0 ] && [ "$FETCH_HTTP" = "200" ]; then
          VERIFY_ARGS+=(--cert "${CACHE_TMP}/manifest.json.cert")
          fetch_channel_file "${URL_BASE}/manifest.json.chain" "${CACHE_TMP}/manifest.json.chain"
          if [ "$FETCH_RC" -eq 0 ] && [ "$FETCH_HTTP" = "200" ]; then
            VERIFY_ARGS+=(--chain "${CACHE_TMP}/manifest.json.chain")
          elif [ "$FETCH_RC" -ne 0 ] || [ "$FETCH_HTTP" != "404" ]; then
            echo "ks-home-apply: unexpected error fetching manifest.json.chain (HTTP ${FETCH_HTTP}, curl rc=${FETCH_RC}); failing closed" >&2
            exit 1
          fi
        elif [ "$FETCH_RC" -ne 0 ] || [ "$FETCH_HTTP" != "404" ]; then
          echo "ks-home-apply: unexpected error fetching manifest.json.cert (HTTP ${FETCH_HTTP}, curl rc=${FETCH_RC}); failing closed" >&2
          exit 1
        fi
      fi

      VERIFIED_JSON="$(run_verify_manifest "${VERIFY_ARGS[@]}")"

      STORE_PATH="$(printf '%s\n' "$VERIFIED_JSON" | jq -r '.storePath')"
      COPY_PATHS=()
      if [ ! -x "${STORE_PATH}/activate" ]; then
        COPY_PATHS+=("$STORE_PATH")
      fi
      while IFS= read -r extra_path; do
        if [ -n "$extra_path" ] && [ ! -e "$extra_path" ]; then
          COPY_PATHS+=("$extra_path")
        fi
      done < <(printf '%s\n' "$VERIFIED_JSON" | jq -r '.outputs // {} | to_entries[] | .value')

      if [ "${#COPY_PATHS[@]}" -gt 0 ]; then
        nix copy --option require-sigs true --from "$SIGNED_CACHE_SUBSTITUTER" -- "${COPY_PATHS[@]}"
      fi

      ACTIVATION_PKG="$STORE_PATH"
      RECONCILE_SOURCE="signed-cache"
      RESOLVED_REV="$TARGET_REV"
    elif { [ "$FETCH_RC" -eq 0 ] && [ "$FETCH_HTTP" = "404" ]; } \
      || { [ "$FETCH_RC" -ne 0 ] && [ "$FETCH_HTTP" = "000" ]; }; then
      echo "ks-home-apply: signed cache miss for ${ATTR_NAME}@${TARGET_REV} (HTTP ${FETCH_HTTP}, curl rc=${FETCH_RC}); falling back to local build" >&2
    else
      echo "ks-home-apply: signed cache transfer error for ${ATTR_NAME}@${TARGET_REV} (HTTP ${FETCH_HTTP}, curl rc=${FETCH_RC}); failing closed" >&2
      exit 1
    fi
  else
    echo "ks-home-apply: could not resolve clean commit rev for ${BASE_REF}; falling back to local build" >&2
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

# Close lock FD 9 in the activation child so any long-lived background process
# spawned during Home Manager activation cannot inherit and hold home-apply.lock.
RUN_BACKUP_EXT="${BACKUP_EXT}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
HOME="$HOME_DIR" \
USER="$TARGET_USER" \
HOME_MANAGER_BACKUP_EXT="$RUN_BACKUP_EXT" \
  "${ACTIVATION_PKG}/activate" 9>&-

DURATION_MS="$(( $(date +%s%3N) - START_MS ))"
DESIRED_STAMP="$(jq -nc \
  --argjson base "$INPUT_KEY" \
  --arg pkg "$ACTIVATION_PKG" \
  --arg source "$RECONCILE_SOURCE" \
  --arg rev "$RESOLVED_REV" \
  --argjson durationMs "$DURATION_MS" \
  '$base + {activationPackage: $pkg, source: $source, rev: $rev, durationMs: $durationMs}')"

mkdir -p "$STATE_DIR"
printf '%s\n' "$DESIRED_STAMP" > "${STAMP_FILE}.tmp"
mv "${STAMP_FILE}.tmp" "$STAMP_FILE"
echo "ks-home-apply: reconciled ${TARGET_USER} from ${FLAKE_REF} (source=${RECONCILE_SOURCE}, ${DURATION_MS}ms)"
