# Separate activation signers from ordinary Nix cache trust

Reject a fleet signer that shares a name or public key with the global Nix
trusted keys or extra trusted keys. Require a canonical Ed25519 public key.
The fast fleet-signers check exercises both settings and renamed keys.

The boot and switch VM tests passed with disposable, separate signers and a
configured host signing key. Both refused the globally signed candidate without
changing host state, accepted it after fleet signing, and rejected replay.
These tests use a preinstalled candidate. Cold transfer and ticket lifetime
remain open under #158. No production enrollment or key changes are included.
