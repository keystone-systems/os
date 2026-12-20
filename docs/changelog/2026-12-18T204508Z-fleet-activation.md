# Opt-in fleet activation

Add a host-specific certificate principal and forced command for signed activation
tickets. Default to disabled, then boot staging. Validate the prior generation,
ticket signature and expiry, cache signature and resulting generation. The
dedicated account has only the fixed root wrapper. Preserve hardware-key access.

Evaluated the enabled account in an isolated NixOS configuration, checked Nix
syntax and JavaScript syntax. No fleet settings changed. A real disposable-host
activation and replay test are still required before enrollment.
