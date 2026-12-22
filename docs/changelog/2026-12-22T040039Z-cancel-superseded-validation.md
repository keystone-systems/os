# Cancel superseded pull request validation

A new validation run for the same pull request cancels its predecessor so
obsolete Nix builds can release their runners. Each push, schedule and manual
dispatch keeps its own run ID. Required jobs, triggers and fork checks stay
unchanged. YAML comparison covers those invariants. Live cancellation still
needs two successive pushes to an open pull request.

Nine synthetic act cases exercised the expressions with the equivalent
GitHub context. Two updates to PR 186 shared a group, PR 187 had its own,
and two runs each of push, schedule and workflow_dispatch used distinct
run IDs with cancellation disabled. Only Forgejo can confirm live teardown.
