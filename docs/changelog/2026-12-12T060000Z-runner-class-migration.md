# Migrate legacy Forgejo runner labels

Use the platform CI_RUNNER default (ubuntu-slim) for lightweight automation and
AGENT_RUNNER default (ubuntu-slim-spark) for model jobs. Explicit Docker and Nix
build jobs retain ubuntu-latest; Docker acceptance matrices use ubuntu-latest-spark.
Existing credentials and dependency ordering are preserved. Shared-agent callers
defer factory enablement to the reusable workflow. Any retired shared-cache or
Nix-daemon references in the changed workflow use the current pod contract.

Validation: Forgejo workflow schema validation passed locally. No live
deployment, model run or application test is claimed by this label-only migration.
