# Consolidate Forgejo workflows

Agent handles issue triage. Validate owns required flake and shell checks, the path-gated VM and CLI jobs, and manual twin suites. The daily VM schedule calls the same validation jobs. Release handles dashboard deployment and main and version-tag mirroring. Required Forgejo check labels are preserved.

Merge after the prerequisite OpenBao workflow identities are active. https://git.ncrmro.com/ncrmro/ks-config/pulls/1065

Local flake and shell checks passed. Observability changed only in the dashboard deploy workflow path. Product metrics are unaffected.
