#!/usr/bin/env bash
# Only inside a disposable test VM. Never inherit a real OpenBao endpoint.
set -euo pipefail
export BAO_ADDR=http://127.0.0.1:18200 BAO_TOKEN=fixture
bao secrets enable -path=ssh-fleet ssh
bao write ssh-fleet/config/ca private_key=@/tmp/keys/ca public_key=@/tmp/keys/ca.pub generate_signing_key=false
bao write ssh-fleet/roles/ks-deploy-machine key_type=ca allow_user_certificates=true \
  allowed_users=ks-deploy-machine default_user=ks-deploy-machine ttl=5m max_ttl=10m
bao policy write deploy - <<'POLICY'
path "ssh-fleet/sign/ks-deploy-machine" { capabilities = ["update"] }
POLICY
export BAO_TOKEN
BAO_TOKEN=$(bao token create -field=token -policy=deploy -no-default-policy -use-limit=1 -ttl=2m)
sign_host() {
  bao write -field=signed_key ssh-fleet/sign/ks-deploy-machine \
    public_key=@/tmp/client.pub valid_principals=ks-deploy-machine
}
sign_host > /tmp/client-cert.pub
if sign_host >/dev/null 2>&1; then exit 1; fi
