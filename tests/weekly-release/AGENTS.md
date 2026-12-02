# Keystone automation experiment

Use `corepack pnpm` if `pnpm` is not on PATH. Keep dependencies locked.

The adapter represents the automation system. New scenarios MUST implement the shared seed/trigger/observe/grade lifecycle. Reviews MUST NOT require a commit or merge. Hidden expectations MUST remain outside seeded repositories and workflow/model inputs. Resolve references to SHAs before dispatch. Keep failed eval results visible; never weaken a grader to make a model pass.

Never commit `.env`, `.local`, tokens, provider keys, or unredacted job logs. Preserve native Forgejo media/report attachments unless cleanup is explicitly requested. `pnpm down` preserves data; do not use `down --volumes` for routine cleanup.

Before concluding changes: `pnpm check`, `pnpm test`, then relevant live evals. Distinguish infrastructure failures from model-quality failures. The media smoke check verifies storage, not agent-authored UI behavior.

NAS and release changes also require the relevant Nix checks and live twin/Flux scenarios. Record actual results and limitations in a dated docs/changelog entry. Never format a physical data disk through the disposable-twin storage option.
