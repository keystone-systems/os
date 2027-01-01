# Live approval handoff UX fixes (`--check-auth`, deferred apply, SSH probe timeout)

## Summary

- **`--check-auth` Approval Handoff FSM** ([`packages/ks/ks_cli/operator_plan.py`](../../packages/ks/ks_cli/operator_plan.py)): Dispatches `PlanReady`, `SignerSucceeded`, `VerifyStarted`, `VerifyFailed`, and `VerifySucceeded` on `--check-auth` runs so authentication checks exercise the exact same desktop notification and `>>> Touch your blinking YubiKey now to approve...` handoff banner as live updates.
- **Narrowed deferred-apply `origin/main` advance handling** ([`packages/ks/ks_cli/operator_plan.py`](../../packages/ks/ks_cli/operator_plan.py)): Added `diagnose_clean_head()` so pre-signing clean-head checks explain the exact reason on failure. In deferred approve-before-build mode, when the local checkout remains clean at the signed revision and *only* remote `origin/main` advanced while the immutable pinned `.drv` was building, `ks` logs a note and continues applying the already-approved revision; dirty trees, branch/HEAD mismatches, failed `origin` queries, and custom clean-head rejections continue to fail closed and cancel verified hosts.
- **Build completion & SSH probe feedback** ([`packages/ks/ks_cli/update.py`](../../packages/ks/ks_cli/update.py), [`packages/ks/ks_cli/operator_plan.py`](../../packages/ks/ks_cli/operator_plan.py)): Added `-o ConnectTimeout=10` to `_ssh_setup`, printed `Probing N remote host(s): ...` before parallel generation reads, emitted explicit stderr errors on strict SSH probe failure, and logged `ks: built and attested N closure(s) in X.Xs. Applying approved revision ...` after deferred builds finish.

Observability: N/A
Product metrics: N/A
