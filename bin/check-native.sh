#!/usr/bin/env bash
# Run the OS tests that need only userspace tools and checked-out sources.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
export OVMF_REAL_BASELINE="$PWD/tests/fixtures/ovmf/edk2-202408-setup-eventlog.bin"
export VIRTUAL_MACHINE_SCRIPT="$PWD/bin/virtual-machine"
python3 -m unittest discover -s tests/unit
for test in tests/module/test-*.py; do
  module=${test##*/test-}
  # Enrollment and remote administration share an implementation.
  python3 "$test" "modules/os/scripts/${module/device-enrollment/remote-admin}"
done
python3 scripts/test-onboarding-manifest.py scripts/publish-onboarding-manifest.py
for test in tests/*.sh; do
  HOSTNAME=fixture bash "$test"
done
