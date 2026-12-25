#!/usr/bin/env bash
# The age identity file lists every registered YubiKey. Offering all of them to
# sops makes it ask for a key that is not plugged in, which the operator then
# has to skip. Prove that only the connected key is offered, in both identity
# file formats.
set -euo pipefail

ks_pkg_dir="${1:-packages/ks}"
[[ -d "$ks_pkg_dir/ks_cli" ]] || {
  echo "ks-age-identity: cannot read $ks_pkg_dir/ks_cli" >&2
  exit 1
}

test_root="$(mktemp -d)"
trap 'rm -rf "$test_root"' EXIT
mkdir -p "$test_root/bin" "$test_root/run"

# As written by modules/terminal/age-yubikey.nix.
cat >"$test_root/keystone-format.txt" <<'EOF'
# serial:11111111
AGE-PLUGIN-YUBIKEY-BLACKSTUB
# serial:22222222
AGE-PLUGIN-YUBIKEY-GREENSTUB
EOF

# As printed by `age-plugin-yubikey --list`.
cat >"$test_root/plugin-format.txt" <<'EOF'
#       Serial: 11111111, Slot: 1
#    Recipient: age1yubikey1black
AGE-PLUGIN-YUBIKEY-BLACKSTUB

#       Serial: 22222222, Slot: 2
#    Recipient: age1yubikey1green
AGE-PLUGIN-YUBIKEY-GREENSTUB
EOF

cat >"$test_root/bin/ykman" <<'EOF'
#!/bin/sh
printf '%s\n' ${FAKE_SERIALS:-}
EOF
chmod +x "$test_root/bin/ykman"

select_for() {
  local serials="$1" identity="$2"
  PATH="$test_root/bin:$PATH" \
    FAKE_SERIALS="$serials" \
    XDG_RUNTIME_DIR="$test_root/run" \
    SOPS_AGE_KEY_FILE="$identity" \
    PYTHONPATH="$ks_pkg_dir" \
    python3 -c '
import pathlib, re
from ks_cli.secrets import sops_age_identity_env
with sops_age_identity_env() as env:
    text = pathlib.Path(env["SOPS_AGE_KEY_FILE"]).read_text(encoding="utf-8")
    stubs = [ln for ln in text.splitlines() if ln.startswith("AGE-PLUGIN-YUBIKEY-")]
    print(len(stubs))
    print(" ".join(re.findall(r"AGE-PLUGIN-YUBIKEY-[A-Z]*", text)))
'
}

expect() {
  local label="$1" want="$2" got="$3"
  if [[ "$got" != *"$want"* ]]; then
    echo "FAIL: $label: wanted '$want', got '$got'" >&2
    exit 1
  fi
  echo "ok: $label"
}

for identity in keystone-format plugin-format; do
  file="$test_root/${identity}.txt"
  expect "$identity: only the connected black key" \
    "AGE-PLUGIN-YUBIKEY-BLACKSTUB" "$(select_for 11111111 "$file")"
  got="$(select_for 11111111 "$file")"
  [[ "$got" != *GREENSTUB* ]] || {
    echo "FAIL: $identity: offered the absent green key" >&2
    exit 1
  }
  expect "$identity: only the connected green key" \
    "AGE-PLUGIN-YUBIKEY-GREENSTUB" "$(select_for 22222222 "$file")"
  expect "$identity: both when both are connected" \
    "2" "$(select_for '11111111
22222222' "$file")"
done

got="$(select_for '' "$test_root/keystone-format.txt")"
expect "no key connected keeps every identity" "2" "$got"

echo "ks-age-identity tests passed"
