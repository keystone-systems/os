# Weekly-release prototype repository split

Moved OS updater, release automation and installed-system test harness from experiment commit `8aef4cb` into its owning repository.
This change is opt-in and enables no production deployment or weekly schedule.
The companion branches are named `feat/weekly-release-prototype` in
`ks.systems/os`, `ks.systems/services` and `ncrmro/ks-config`.

Historical November 30 results: 25 JS/TS and 5 Python unit tests passed;
NAS warm installed-system upgrades passed in 49–51 seconds; application
upload/thumbnail/restore/reboot checks and monitoring failure notification passed.
Those results belong to the experiment, not automatically to the extracted branches.
Current split validation and exact remaining work are recorded in the PR body.

Unfinished: connected customer closure publication, trusted status producers,
production scheduling, app migration/off-host restore and failed-boot recovery,
SMTP/secret packaging, quotas and Maia activation. The existing PR 186 and
unrelated local worktrees are untouched. No terminal/desktop behavior was changed.

## Validation of this split

TypeScript check passed; all 25 JS/TS tests passed. Nix builds of the NAS persistence and five updater checks passed, reusing cached outputs. The initial grader fixture omission was fixed before rerunning. No new full Actions/app/monitoring or installed-system upgrade run was performed after extraction.
