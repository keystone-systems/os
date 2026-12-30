#!/bin/bash
# Root-only transient service. systemd removes just this table in ExecStopPost.
set -eu
[[ $1 =~ ^ks_root_[a-f0-9]{24}$ ]] || exit 2
@nft@ -f - <<RULES
create table inet $1
add chain inet $1 input { type filter hook input priority -310; policy drop; }
add rule inet $1 input iifname "lo" accept
add chain inet $1 output { type filter hook output priority -310; policy drop; }
add rule inet $1 output oifname "lo" accept
add chain inet $1 forward { type filter hook forward priority -310; policy drop; }
RULES
baseline=$(@nft@ -s list table inet "$1")
echo isolated
# EOF on normal completion or loss of the unprivileged controller.
while read -r request; do
    [[ $request == check ]] || exit 2
    current=$(@nft@ -s list table inet "$1")
    [[ $current == "$baseline" ]] || exit 3
    echo isolated
done
