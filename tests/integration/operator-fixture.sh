#!/usr/bin/env bash
# Exercise the same handler with a disposable test signer in a separate state
# directory. The production socket must still reject the software key.
set -euo pipefail
dir=$(mktemp -d)
cd "$dir"
ssh-keygen -q -t ed25519 -N '' -f key
echo "operator $(cat key.pub)" >signers
# The VM has no physical key. Keep signature verification and replace only
# the hardware presence assertion in a VM-local copy after testing rejection.
cp -r "$(dirname "$1")" "$dir/scripts"
chmod u+w "$dir/scripts" "$dir/scripts/operator-fleet.mjs"
sed -i 's/requirePresence(verifyDetached(...args));/verifyDetached(...args);/' "$dir/scripts/operator-fleet.mjs"
server() { node "$dir/scripts/operator-fleet.mjs" serve /etc/keystone/operator-fleet.json "$dir" "$dir/signers"; }
candidate=$(readlink -f /run/current-system/specialisation/candidate)
digest=$(ks-operator-fleet digest "$candidate")
# A valid authentication proof must never be an activation ticket.
server "$1" <<<'{"op":"probe"}' | jq '
  {protocol:"keystone-operator-check-v1",fleet,revision:("a"*40),issued:(now|floor),expires:((now|floor)+300),
  targets:[{name,mode,current,staged,nonce,closure:.current,digest:("0"*64)}]}' >probe
ssh-keygen -q -Y sign -f key -n keystone-operator-check-v1 probe
jq -nc --rawfile message probe --rawfile signature probe.sig '{op:"check",message:$message,signature:$signature}' >check
if jq '.op="apply"' check | server "$1"; then exit 1; fi
server "$1" <check | jq -e '.authenticated=="machine"'
if server "$1" <check; then exit 1; fi
socket_request() { su - operator -c 'ks-operator-fleet request'; }
socket_request <<<'{"op":"prepare"}' | jq --arg closure "$candidate" --arg digest "$digest" '
  {protocol,fleet,revision:("a"*40),issued:(now|floor),expires:((now|floor)+300),
  targets:[{name,mode,current,staged,nonce,closure:$closure,digest:$digest}]}' >plan
if [[ $(jq -r '.targets[0].mode' plan) == switch ]]; then
  jq '.protocol="keystone-operator-update-v2" | .targets[0].services={tree:("a"*64),components:["example"]}' plan >combined
  mv combined plan
fi
ssh-keygen -q -Y sign -f key -n "$(jq -r .protocol plan)" plan
jq -nc --rawfile message plan --rawfile signature plan.sig '{op:"verify",message:$message,signature:$signature}' >request
if [[ $(jq -r '.targets[0].mode' plan) == switch ]]; then
  jq -c '.bundle=["payload"]' request >combined
  mv combined request
fi
if su - operator -c 'ks-operator-fleet request' <request; then exit 1; fi
# VM only. Bind a disposable signer inside the service after the production
# policy has rejected the exact same request. Keep the installed handler.
script=$(systemctl show -p ExecStart --value ks-operator-fleet@test.service | sed -n 's/.*path=\([^ ;]*\).*/\1/p')
signers=$(grep -oE '/nix/store/[a-z0-9]+-operator-fleet-signers' "$script")
test -f "$signers"
mkdir -p /run/systemd/system/ks-operator-fleet@.service.d
printf '[Service]\nBindReadOnlyPaths=%s/signers:%s\n' "$dir" "$signers" >/run/systemd/system/ks-operator-fleet@.service.d/test.conf
systemctl daemon-reload
# Even with the test public key trusted, production requires SK presence.
if socket_request <request; then exit 1; fi
printf 'BindReadOnlyPaths=%s/scripts/operator-fleet.mjs:%s\n' "$dir" "$1" >>/run/systemd/system/ks-operator-fleet@.service.d/test.conf
systemctl daemon-reload
# Independent service-only challenge. Verify consumes nothing, apply consumes once.
if [[ $(jq -r '.targets[0].mode' plan) == switch ]]; then
  server <<<'{"op":"prepare"}' | jq '
    {protocol:.updates,fleet,revision:("a"*40),issued:(now|floor),expires:((now|floor)+300),
    targets:[{name,mode,current,staged,nonce,closure:null,digest:null,
      services:{tree:("a"*64),components:["example"]}}]}' >only
  ssh-keygen -q -Y sign -f key -n keystone-operator-update-v2 only
  jq -nc --rawfile message only --rawfile signature only.sig \
    '{op:"verify",message:$message,signature:$signature,bundle:["payload"]}' >only-request
  server <only-request | jq -e '.verified=="machine"'
  test ! -e /run/service-only
  jq '.op="apply"' only-request >only-apply
  server <only-apply | jq -e '.services.components==["example"] and .current==.staged'
  test -e /run/service-only
  if server <only-apply; then exit 1; fi
fi
# Model a handler holding the exact production transaction lock. Concurrent
# challenge replacement and consumption must both fail without changing it.
(
  flock -n 9
  cp /var/lib/ks-operator-fleet/pending original
  if socket_request <<<'{"op":"prepare"}'; then exit 1; fi
  if socket_request <<<'{"op":"probe"}'; then exit 1; fi
  if jq '.op="apply"' request | socket_request; then exit 1; fi
  cmp original /var/lib/ks-operator-fleet/pending
) 9>/var/lib/ks-operator-fleet/lock
if [[ $(jq -r '.targets[0].mode' plan) == switch ]]; then
  if jq '.bundle=["wrong"]' request | socket_request; then exit 1; fi
fi
socket_request <request | jq -e '.verified=="machine"'
test ! -e /run/approved-service
jq '.op="apply"' request >apply
if [[ $(jq -r '.targets[0].mode' plan) == switch ]]; then
  # The candidate removes the listener. A lost reply is expected.
  socket_request <apply || true
else
  socket_request <apply | jq -e '.applied=="machine"'
  if socket_request <apply; then exit 1; fi
fi
