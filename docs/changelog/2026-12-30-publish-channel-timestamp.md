# Match the signed cache timestamp contract

The Python publisher now signs the RFC 3339 UTC field `timestamp` for OS
and Home Manager manifests. Both clients require it to check freshness.
Earlier signatures covered `publishedAt` and passed signature verification
but failed client validation. Regenerate affected manifests from the same
clean revision with `ks publish --skip-nix-copy` only after confirming the
corresponding closures are already in the cache.

The publisher regression failed before the fix and passed afterward.
Publisher and signed cache suites passed 26 tests with four activation
tests skipped because they require a real activation package.

Observability: N/A
Product metrics: N/A
