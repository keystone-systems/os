# Experimental NAS and weekly updater

Opt-in source used by `tests/weekly-release/flake.nix`. Not imported by the
standard OS role and not exported as a stable product API. The test flake
builds real closures from these exact files. No host auto-updates by adding
this directory. See the test harness README and dated change record for
validation and production gaps. Do not enable dataDevice on physical hosts.
