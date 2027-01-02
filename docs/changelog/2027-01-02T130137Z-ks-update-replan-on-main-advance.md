# Replan signed updates when main advances during approval

Preserve the checkout diagnosis through the fleet updater. If the local tree
is still clean and the origin's latest revision is a verified fast-forward,
retry the update once. The retry synchronizes main, computes a fresh plan, and
requires a new approval. A parallel fetch updating origin/main no longer
masks this case as a generic stale or dirty checkout.

Uncommitted edits, divergent origin history, and remote signature sessions
keep their existing stop behavior. Deferred application retains the existing
rule for an origin advance during its pinned build. Automatic replanning stops at the apply boundary. The retry never reuses
a signature across revisions.

Validation covers the command-level retry and local Git repositories with
parallel fetch, uncommitted changes, rollback, and divergence.

The Nix CLI check also covers signed-cache activation with the diagnostic callback.
