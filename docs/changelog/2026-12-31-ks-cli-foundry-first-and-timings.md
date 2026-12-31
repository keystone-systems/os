# `ks` CLI Foundry-First Ordering, Local Timings, and `ks publish --build-only`

- **Refs:** `ks/os#206`, `ks/os#229`
- **Date:** 2026-12-31

## Summary

1. **Signed OS cache before CI wait & checkout-drift guard (`packages/ks/ks_cli/update.py`):** `_wait_for_ci_if_needed()` now resolves `self._try_signed_os_cache(h)` for every host with `os_needed` before waiting on Foundry CI. When all needed hosts already have verified signed OS closures for `HEAD`, `ks update --wait-ci` skips the CI wait completely; on any miss, it waits for CI, aborts fail-closed if `HEAD` changed during the wait, and re-checks the signed cache afterwards.
2. **Structured local timing receipts (`packages/ks/ks_cli/update.py`):** Non-dry-run `ks update` runs record a best-effort compact JSONL receipt (`schemaVersion`, `timestamp`, `rev`, `hosts`, `mode`, `signedPlan`, `exitCode`, `cacheHits`, `cacheMisses`, and non-double-counted `phasesMs`: `planMs`, `ciWaitMs`, `buildMs`, `activateMs`, `totalMs`) via a stack-aware `_time_phase` context manager to `${KS_UPDATE_STATE_DIR}/timings.jsonl` or `${XDG_STATE_HOME:-~/.local/state}/ks/timings.jsonl` (overridable/disableable via `KS_TIMINGS_JSONL`), opened with `O_NOFOLLOW | O_NONBLOCK` and regular-file/owner/nlink checks.
3. **`ks publish --build-only` + transient fetch retries (`packages/ks/ks_cli/publish.py`):** Added `--build-only` (with optional `--json`) so CI and local callers can reuse `ks publish`'s `fleet-trust.json` host selection without OpenBao auth, S3 upload, or signing; tightened dirty-tree checks whenever `--ci`, `--rev`, or `--prebuilt-closure` is passed and rejected incompatible publishing/signing flags with `--build-only`. `_build_flake_attr()` retries transient HTTP 5xx / timeout / DNS fetch failures while failing fast on 401/403/publickey auth denials and deterministic Nix derivation build failures (including Nix 2.35+ `Cannot build '….drv'` wording).
4. **Documentation (`docs/ks.md`, `docs/os/remote-building-and-caching.md`, `docs/os/artifact-provenance.md`):** Documented `ks publish`, Foundry-first `ks update` ordering and local fallback, `timings.jsonl`, and the UEFI Secure Boot UKI custody constraint (`X509_V_FLAG_NO_CHECK_TIME` / non-exportable Transit or PKCS#11 signing oracle).

## Validation

- `PYTHONPATH=tests/unit python3 -m unittest tests/unit/test_os_signed_cache.py tests/unit/test_ks_publish.py tests/unit/test_ks_cli.py`

## Observability / Product metrics

- Observability: local JSONL receipt at `${XDG_STATE_HOME:-~/.local/state}/ks/timings.jsonl` (or `${KS_UPDATE_STATE_DIR}/timings.jsonl`; no cluster pushgateway dependency).
- Product metrics: N/A.
