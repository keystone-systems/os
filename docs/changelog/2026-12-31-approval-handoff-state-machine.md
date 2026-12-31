# Approval Handoff State Machine, Faster Auth Handoff, and `swtpm` Screenshot Verification

## Summary

- **Pure Approval Handoff FSM & Transparent PTY Proxy (`packages/ks/ks_cli/approval_handoff.py`)**:
  - Replaced ad-hoc signing prompts and retry handling with an explicit, deterministic state machine (`IDLE → PREPARING → HANDOFF_READY → AWAITING_PIN → AWAITING_TOUCH → SIGNED → VERIFYING → APPROVED`, plus `RETRY_PROMPT`, `CANCELLED`, `FAILED`, `EXPIRED`) and pure `transition(snapshot, event) -> (next_snapshot, effects)` reducer.
  - Wrapped `ks-operator-fleet sign` in a transparent PTY proxy (`sign_plan_with_pty_handoff`, active only when both stdin and stderr are TTYs) that disables PTY slave `ECHO` before spawn, preserves `OPOST`/`ONLCR`, never buffers or logs PIN bytes, resets debounce on multi-prompt passphrase+PIN keys, and transitions `AWAITING_PIN → AWAITING_TOUCH` on OpenSSH's `Confirm user presence for key ...` message or after PIN Enter + debounce, printing `>>> PIN submitted — touch your blinking YubiKey now to approve...`.
  - Added non-blocking operator notifications on `HANDOFF_READY` and `AWAITING_TOUCH` via terminal BEL (`\a`), OSC 9 (`\x1b]9;...\x07`), and best-effort `notify-send` (`Popen`) when a desktop session is present.
- **Lower Time-to-Auth-Handoff (`packages/ks/ks_cli/update.py`, `packages/ks/ks_cli/operator_plan.py`)**:
  - Parallelized `_compute_plans()` host generation reads via `operator_plan.run_parallel` (with pre-initialized inventory and SSH control socket directory).
  - Moved `_capture_fleet_heartbeats()` off the pre-auth critical path to run best-effort on `on_approval_verified` (strictly after YubiKey verification, strictly before `apply`, with zero thread-fork hazard during PTY signing).
  - Added `initial_statuses` deduplication and recorded `approvalReadyMs`, `authHandoffMs`, `approvalSignMs`, and `approvalVerifiedMs` milestones in `timings.jsonl` and the `ks: timing —` footer.
- **Unified Flow Measurement & Fail-Early Dry-Run Preflight (`packages/ks/ks_cli/flow_metrics.py`, `packages/ks/ks_cli/preflight.py`, `packages/ks/ks_cli/signed_cache.py`, `tests/unit/test_flow_and_dry_run.py`)**:
  - Added `FlowTracker` recording monotonic per-phase spans (`resolve`, `plan`, `preflight`, `ci_wait`, `signed_plan`, `op.status`, `op.eval`, `op.prepare`, `op.sign`, `op.verify`, `op.build+copy`, `op.apply`, `local_services`, `heartbeat_before`, `heartbeat_after`) and milestones even on failure (`finally`), rendered as a compact waterfall on `stderr` and emitted in `timings.jsonl` and `--dry-run --json`.
  - Upgraded `ks update --dry-run` (and added `ks update --dry-run --json`) to run strictly read-only, bounded-timeout preflight checks catching checkout drift (`DIRTY_CHECKOUT`, `WRONG_BRANCH`, `HEAD_NOT_ORIGIN_MAIN`, `ORIGIN_MAIN_ADVANCED`), lock contention (`CHECKOUT_LOCKED`), missing client (`OPERATOR_CLIENT_MISSING`), key readiness (`OPERATOR_KEY_READY` / `NO_OPERATOR_KEY` / `MULTIPLE_OPERATOR_KEYS`), parallel host `status` health (`HOST_UNREACHABLE`, `PENDING_GENERATION`, `DEFERRED_DISABLED`, `SERVICES_UNSUPPORTED`), read-only signed cache verification (`realize=False`, `CACHE_VERIFY_FAILED`, `CACHE_HIT`), and `ENROLLMENT_MISMATCH` / `CANDIDATE_POLICY_INVALID` ahead of time with non-zero exit code on errors and zero state mutation.
- **Portable Signer Temp Handling (`modules/os/scripts/operator-fleet.mjs`)**:
  - Used `os.tmpdir()` instead of hardcoded `/tmp` for `ks-operator-sign-*` while keeping `/dev/tty` fail-closed.
- **`swtpm` + Playwright 7-Step Screenshot Verification (`tests/cli-preview/approval_handoff_swtpm.py`, `tests/cli-preview/render.cjs`, `bin/ks-approval-handoff-verify`, `tests/unit/test_approval_handoff.py`)**:
  - Generalized `tests/cli-preview/render.cjs` to accept an optional JSON expectation/forbidden-secret spec with exact frame-count assertions.
  - Added `bin/ks-approval-handoff-verify`, which boots a real `swtpm` TPM 2.0 emulator, seals/unseals a signing key secret via `tpm2-tools`, verifies a real detached `SSHSIG` (plus 4 negative checks including replay consumption) through `operator-fleet.mjs`, drives the real preflight, FSM, PTY proxy, and real wrong-PIN rejection path, asserts OSC 9/BEL notifications and zero PIN leakage, and renders 7 step-by-step Playwright xterm.js PNG screenshots (`01-dry-run-preflight` through `07-retry-wrong-pin`).

## Observability & Product Metrics

- **Observability:** `ks: timing —` / `ks: dry-run timing —` waterfall and `~/.local/state/ks/timings.jsonl` now emit per-phase `spans`, `diagnostics`, and `approvalReadyMs`, `authHandoffMs`, `approvalSignMs`, and `approvalVerifiedMs`.
- **Product metrics:** N/A
