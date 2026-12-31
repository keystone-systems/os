# Parallelize ks update fleet phases, add YubiKey/sudo retry, and reduce operator flag choreography

- **Date:** 2026-12-31
- **Scope:** `packages/ks/ks_cli/operator_plan.py`, `packages/ks/ks_cli/update.py`, `tests/unit/test_ks_cli.py`

## Problem

Multi-host `ks update` runs suffered from three compounding UX and latency bottlenecks:
1. **Serial per-host execution:** `status`, signed-cache/Nix OS closure evaluation (`_evaluate_changed_fleet` / `_build_changed_fleet`), `prepare`, `digest_closure` + `copy_closure`, and `verify` all executed one host at a time.
2. **Brittle auth on butterfingers:** A mistyped YubiKey PIN, missed touch timeout, or mistyped sudo password aborted the entire multi-minute update, throwing away evaluated/prepared work.
3. **Manual flag choreography:** When a single host rejected a v2 signed plan (e.g. legacy `ks-operator-fleet` daemon or enrollment change), operators had to manually chain `ks update --sudo --os-only <host> && ks update`.

## Changes

- **Parallel non-mutating fleet phases:** Parallelized `status`, `_evaluate_changed_fleet` / `_build_changed_fleet` (signed channel check + Nix derivation eval), `prepare`, `digest_closure` + `copy_closure`, `verify`, and `check` via `ThreadPoolExecutor` (keeping state-mutating `apply` fail-fast sequential so partial-apply receipts remain exact).
- **Phase timing footer:** Added `ks: timing — status ... · eval ... · sign ... · build+copy ... · apply ... · total ...s` to `stderr`.
- **Butterfinger-proof retries:** Added interactive `[Y/n]` retry loops (up to 3 attempts on TTY; fail-closed non-interactive) for YubiKey signing (`operator_plan.py`) and upfront sudo acquisition (`update.py:_acquire_sudo`).
- **Zero-flag inline `--sudo` recovery:** On `EnrollmentMismatchError` or per-host `HostApplyError` (`verify`/`apply`), interactive TTY runs now offer an explicit `[y/N]` (default No) prompt to run `--sudo --os-only <hosts>` in-process and resume the remaining signed fleet update automatically.

## Measured Before vs. After

| Metric | Before | After |
|---|---|---|
| Operator flags for normal + 1-host enrollment/daemon drift | 3 flags + 2 chained commands (`ks update --sudo --os-only <host> && ks update`) | **0 flags** (`ks update` + inline `[y/N]` confirmation) |
| YubiKey PIN/touch butterfinger cost | Full abort & re-run (minutes lost) | **0 re-eval/re-prepare** (up to 3 inline retries on same plan) |
| 4-host `status` + `prepare` + `copy` + `verify` (50ms RPC, 80ms copy) | `0.92s` (serial) | **`0.24s` (3.8x faster)** |
| 3-host warm Nix OS closure eval (`mercury`, `ncrmro-workstation`, `ocean`) | `0.29s` (serial) | **`0.18s` (1.62x faster; ~2.5–3.5x on cold evals)** |

## Validation

- Ran `PYTHONPATH=packages/ks:tests/unit python3 -m unittest tests/unit/test_ks_cli.py tests/unit/test_ks_publish.py tests/unit/test_os_signed_cache.py tests/unit/test_signed_home_cache.py`.

## Observability & Product Metrics

- **Observability:** `ks: timing — ...` phase telemetry emitted per `ks update` run.
- **Product metrics:** N/A
