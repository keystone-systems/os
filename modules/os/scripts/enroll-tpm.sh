#!/usr/bin/env bash
# Compatibility shim — delegates to `keystone-onboard`.
set -euo pipefail

auto=false
args=()
while (($#)); do
  case "$1" in
  --auto) auto=true ;;
  --pin | --allow-pin-downgrade | --re-enroll) args+=("$1") ;;
  --wipe-slot=tpm2) args+=(--re-enroll) ;;
  --pcrs | --device)
    flag="$1"
    shift
    args+=("$flag" "${1:?$flag requires a value}")
    ;;
  --pcrs=* | --device=*) args+=("$1") ;;
  -h | --help)
    echo "Deprecated alias for \`sudo keystone-onboard\` (pass --auto to execute)."
    exec keystone-onboard --help
    ;;
  *)
    echo "[ERROR] Unknown option: $1" >&2
    exit 2
    ;;
  esac
  shift
done

if [[ "$auto" == false ]]; then
  echo "Use \`sudo keystone-onboard\` (or pass --auto). Current status:"
  exec keystone-onboard --status
fi
exec keystone-onboard "${args[@]}"
