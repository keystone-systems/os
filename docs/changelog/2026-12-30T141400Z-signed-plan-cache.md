# Reuse verified OS closures during signed fleet updates

The signed plan used to evaluate every host before approval, even on a
signed channel hit. Resolve each host once per update. Keep the verified
path through approval and realization, and reuse the evaluated derivation
on a miss. The operator still checks the approved path, policy and digest.

On a verified hit, request destination substitution and keep Nix signature
checks enabled. Preserve local build and offline transfer behavior. Close
HTTP error responses, including misses on optional certificate files.

Local tests covered a signed fixture, mixed hits and misses, invalid
signatures, offline copies and operator plan checks. SSH transfers and
hardware approvals were simulated. Live rollout requires a consumer pin,
signed manifests for the exact fleet revision and host enrollment.

Observability: N/A

Product metrics: N/A
