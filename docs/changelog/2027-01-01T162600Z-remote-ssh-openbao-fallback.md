# Remote SSH / Termius Auto-Fallback for `ks update` and OpenBao OIDC

## Summary

- **Shared remote terminal detection** ([`packages/ks/ks_cli/remote_terminal.py`](../../packages/ks/ks_cli/remote_terminal.py)): Detects interactive remote SSH sessions (`SSH_CONNECTION`, `SSH_TTY`, `SSH_CLIENT`), mobile SSH clients (`TERM_PROGRAM`/`LC_TERMINAL` containing `Termius`), reattached `tmux` sessions with an active SSH client (`tmux list-clients` + `/proc/<client_pid>/environ`), and headless Linux TTYs, and provides a sanitized OpenBao Web UI token-paste helper.
- **`ks update` enrolled-fleet remote fallback** ([`packages/ks/ks_cli/update.py`](../../packages/ks/ks_cli/update.py)): Stops overriding auto-detected remote SSH / headless fallback back into `--signed-plan` on enrolled fleets, avoiding local USB YubiKey prompts over remote SSH without requiring `--sudo`. Live (non-dry-run) unsigned activation on an enrolled fleet requires an explicit interactive `[y/N]` confirmation (failing closed on empty Enter, decline, or non-TTY), while explicit `--signed-plan`, `--remote-signature`, `--hardware-key-ssh`, `--dev`, and local desktop flows remain unchanged.
- **OpenBao OIDC remote fallback** ([`packages/ks/ks_cli/publish.py`](../../packages/ks/ks_cli/publish.py), [`packages/ks/ks_cli/secrets.py`](../../packages/ks/ks_cli/secrets.py), [`packages/ks/sign_intermediate.py`](../../packages/ks/sign_intermediate.py)): Honors `OPENBAO_TOKEN`/`BAO_TOKEN`/`VAULT_TOKEN` and falls back to the hidden Web UI token-paste prompt on remote SSH / mobile / headless TTYs instead of binding an unreachable `http://localhost:8250/oidc/callback` listener, while revoking ephemeral tokens on exit.

Observability: N/A
Product metrics: N/A
