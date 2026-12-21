# 2026-12-21T082300Z — Read-only status query in `fleet-activate.mjs`

## Summary
- Added `readStatus()` and `isStatusRequest()` to `modules/os/scripts/fleet-activate.mjs` so an authenticated `ks-deploy@<host>` SSH certificate session can send `{"op":"status"}` on stdin and receive `{ "name", "mode", "current", "staged" }` JSON without invoking `nix`, `nixos-rebuild`, or mutating state.
- Added unit tests in `tests/fleet-activation.test.mjs`.

## Validation
- `node --test tests/fleet-activation.test.mjs`
