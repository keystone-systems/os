# 2027-01-01 — Document Full Rollout, Reboot, and Post-Rollout Fleet Audit Policy

- Added the `Full rollout, reboot, and post-rollout fleet audit` checklist to `CONTRIBUTOR.md` requiring full fleet updates (`ks update`), host reboots, post-reboot health/error log verification, and 16 GiB RAM minimum host verification for the default `ks.systems/services` Prometheus/observability stack before cutting RCs.
- Updated `AGENTS.md` to reflect that `packages/ks/` is the stdlib Python CLI (`ks_cli` / `ks.py`).

Observability: Defines the post-rollout Loki/Prometheus error and 16 GiB RAM budget audit gate.
Product metrics: N/A.
