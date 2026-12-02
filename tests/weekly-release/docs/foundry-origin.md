# Foundry automation evaluations

A local Forgejo automation system with Actions, PostgreSQL, RustFS S3 storage, and a persistent Valkey queue. The custom `@vercel/agent-eval` adapter evaluates operations through `seed → trigger → observe → grade`; producing a commit or merge is not a universal success criterion.

## Start

On this host PNPM is available as `corepack pnpm`; use that in place of `pnpm` below.

Requirements: Node 22+, PNPM 10.24, Docker Compose (Podman socket also tested), and Chrome for the media smoke test.

```sh
pnpm install --frozen-lockfile
pnpm seed-env
pnpm run up
pnpm eval --force
pnpm smoke
pnpm playground
pnpm down
```

`seed-env` creates mode-0600 `.env`, imports only `OPENAI_API_KEY` from `~/repos/ai-outfitter/.env`, generates local passwords, and probes the DGX Spark model endpoint. It preserves an existing `.env`. For another host, copy `.env.example`, supply credentials, and set `CONTAINER_SOCKET`. No credentials belong in Git. `pnpm exec playwright install ffmpeg` supplies the video encoder if Playwright requests it. Set `CHROME_PATH` if Chrome is elsewhere.

Forgejo: http://localhost:13000. RustFS console: http://localhost:19001. Log in as `ncrmro` with `FORGEJO_PASSWORD` from `.env`. Organization: `foundry-evals`. The separate `foundry-bot` account posts reviews, with repository write access only to seeded fixtures. Model credentials live in per-repository Actions secrets; the provisioning token stays in ignored `.local/`.

`pnpm eval` provisions the shared stack once, then runs all fixtures through Vercel's runner. `FOUNDRY_PROVIDER=spark pnpm eval --force` selects the discovered Spark endpoint/model; OpenAI is the default. `pnpm scenario pr-review-clean` runs one adapter directly for diagnosis.

## Scenarios and grading

Five runnable scenarios cover issue implementation and defective/clean PR and release reviews. Release fixtures contain direct-to-main commits, a synthetic pinned dependency advisory, and an unrelated pre-existing defect. Seeding resolves and records immutable base/head SHAs before workflow dispatch. A unique evaluation ID correlates the run, review, and report.

The Actions job reads the exact Git diff and pinned advisory data, calls the selected OpenAI-compatible model, submits a PR review with inline comments when applicable, and uploads `review.json` as a native Forgejo issue/PR attachment. Release reviews publish a report without creating or merging a PR.

The host grader checks completion, evaluation ID, base/head SHAs, review SHA and disposition, attachment contents, required finding locations/severity/advisory IDs, and unexpected findings. Hidden expectations MUST NOT be copied into the seeded repository or workflow. Matching currently uses explicit lexical terms and stable expected IDs; ambiguous matches fail visibly. It is not a semantic judge or a comprehensive security audit.

`results/<evaluation-id>/result.json` retains normalized findings and grading details, including failures. Vercel run metadata receives the same evidence. `pnpm playground` browses its runs; a dedicated review-quality UI is not implemented.

`Scenario` and `Environment` are harness types, not agent-eval APIs.

## Pre-release CI and evidence

Three release-readiness fixtures exercise a successful prerelease, a blocked UI journey, and a blocked security defect. Code/simplification, security and design reviews are reusable Forgejo workflows with manual dispatch. See [release evals](docs/release-evals.md) for commands, evidence flow, and deferred improvements. The broader contract proposal is in [evedence.md](docs/evedence.md).

## Issue implementation

```sh
corepack pnpm run up
corepack pnpm scenario issue-implementation
FOUNDRY_EXPERIMENT=implementation corepack pnpm eval --force
```

Creating the scenario issue triggers the trusted `issues.opened` Actions workflow. A Pi agent session reads that issue and the starter task-board HTML using tools, writes an updated candidate, and the automation creates a branch, commit, and linked PR as `foundry-implementer`. No solution is prewritten in the fixture. Only `index.html` may change.

The harness resolves the PR's immutable head, dispatches a separate trusted Actions syntax/scope check, and verifies UI behavior in a browser container addressed by its immutable local image ID. The container has no network, credentials, host engine socket, or writable source mount; its inputs are just baseline/candidate HTML and a separately mounted trusted verifier. It receives memory, CPU, PID and time limits. Candidate code executes only in the container browser. CI parses candidate JavaScript without executing it in the credential-bearing job.

Browser assertions cover adding tasks, Enter submission, rejecting blank text, completion and remaining counts, active/completed filters, persistence, mobile overflow, safe rendering of hostile text, and browser errors. The baseline MUST lack the requested Add task control. Desktop before/after screenshots, a mobile screenshot, an interaction video and the checks report are uploaded as native PR attachments. Every file is downloaded from Forgejo and independently retrieved from RustFS to verify its SHA-256 hash; the evidence records which revision it depicts.

A fresh read-only Pi session reviews the diff and original issue using `foundry-bot`, which is separate from the author. A public deterministic UI policy also rejects dynamic JavaScript evaluation (`eval`/`Function`); this supplements the model rather than relying on it to catch every unsafe construct. Protected main requires this reviewer's approval and both `foundry/ci` and `foundry/ui` checks. The grader independently re-reads the PR, branch protection, status creators, review SHA/state, changed files, and downloadable report; stale heads, self review, untrusted check creators, altered workflows, or missing/wrong-revision media fail. Once the current revision passes every gate, the harness merges through the normal Forgejo API with `head_commit_id`, `force_merge=false`, and protected-branch checks enforced for administrators. It re-reads the current gates immediately before the merge. It then verifies the actual merge commit on main, its two parents and tree equality to the approved head, and runs fresh isolated browser checks against that merge SHA. Merged screenshots, video and a complete loop manifest are stored as native attachments. This verifies merged repository content; it does not deploy a public application.

The implementation agent runs an initial Pi session and then up to three fresh repair sessions. Each session owns its own multi-turn tool loop; the outer eval adapter still owns the repair rounds. Each failed round publishes revision-correlated CI diagnostics, browser failures and review findings; the repair workflow reads that feedback, updates only the existing PR branch, and must produce a new commit as `foundry-implementer`. All gates rerun on that new SHA. The complete chain, including failed rounds, is retained in `results/<id>/loop.json` and native PR attachments. Hidden verifier source and expected findings are never sent to the model.

The default fixture sets `repairProbe: true`: after the initial agent PR, the harness deliberately disables persistence and introduces an unsafe message handler. These are explicitly recorded as harness-injected regressions, not attributed to the initial model. Successful grading requires the probe to fail browser validation and receive REQUEST_CHANGES, followed by an agent-authored repair and successful merge verification. Set `repairProbe: false` in a fixture to exercise natural model failures only; `maxRepairs` accepts 0–5. Exhaustion leaves the PR open and unmerged. Infrastructure failures stop the loop rather than ask the model to modify application code. If post-merge verification fails, the evaluation remains failed and records the already-merged state; it never reports an unmerge or silently rolls back. The verifier image builds on first use from `infra/verifier.Dockerfile` with matching Playwright runtime/browser versions. To prebuild it, run `docker build -f infra/verifier.Dockerfile -t localhost/foundry-ui-verifier:1.56.1 .`.

## Pi inside Actions

Actions use the pinned Pi SDK `@earendil-works/pi-coding-agent@1.7.0`, packaged with the PNPM lockfile in `infra/pi.Dockerfile`. Provisioning builds a local image tagged by the dependency/configuration hash. On a Kubernetes runner, publish that same image to a reachable registry and reference its immutable digest.

Pi owns streaming inference, conversation history and tool dispatch. Implementation/repair tools read the issue/feedback and read/write the candidate `index.html`; a submission tool returns its title and summary. Review tools read the immutable diff/advisory snapshot and submit a structured finding report. Pi has no shell, general filesystem or Forgejo/network tools. Candidate code remains data until the existing isolated browser verifier runs it. Model credentials stay in the SDK runtime; the trusted wrapper retains Forgejo credentials and performs Git/API mutations. Project extensions, skills, context-file discovery, persistent sessions, automatic retries and compaction are disabled for reproducible evaluations. Hidden grading data is never available to these tools.

Both `OPENAI_MODEL`/`OPENAI_API_KEY` and `SPARK_MODEL`/`SPARK_BASE_URL`/`SPARK_API_KEY` use Pi's OpenAI-compatible streaming provider. The endpoint must support streamed tool calls. Each session has a 14-minute deadline, a 12-assistant-turn/32-tool-call bound and a 16,384-token response ceiling. An operation must complete through its submission tool; prose or missing writes fail. No custom model-request transport remains. Sanitized `pi-session` log records capture timing, turns, tool names and token usage without source, tool arguments, keys or model reasoning. Comparison JSON retains these records.

The eval adapter, scenario contracts, graders, immutable SHA checks, independent review identity, protected merge and native Forgejo/RustFS evidence chain are unchanged. Historical direct-model-call results remain available; Pi runs use different prompts and tool interactions and should not be treated as identical inference workloads.

Pi validation: both providers completed the full repair/merge loop with 14/14 merged-UI checks. The separate release-review benchmark retained a model-quality failure; see the [Pi verification report](docs/verification/pi-actions-2026-11-27/README.md) for traces, timings and native media.

## Provider comparison

`corepack pnpm compare` provisions one shared stack, then runs one full Spark trial and one full OpenAI trial sequentially. Both use the same fixture, regression probe, repair budget and timeout. Dedicated `implementation-spark` and `implementation-openai` experiments label the actual configured models and keep playground results separate. The comparison always forces fresh runs and preserves nonzero outcomes. Set `FOUNDRY_EVAL_TIMEOUT_SECONDS=1800` for an explicitly labeled 30-minute budget on both providers (default: 900 seconds). Long comparisons can run under a persistent user service; do not restart the shared runner while a trial is active.

Machine-readable results under `results/comparisons/<timestamp>/` include provider/model attribution, total wall time, eval time, workflow timestamps (queue and execution), failed attempts, repair chains, merge status and native UI-media links. Workflow execution includes model calls, Forgejo API and artifact operations; it is not an isolated inference-speed measurement. One trial per provider is a paired smoke comparison, not an estimate of long-run reliability.

## Native image/video evidence

`pnpm smoke` captures a visible Forgejo issue change in before/after PNG screenshots and a WebM recording. It uploads through Forgejo's issue-assets API, links the native URLs on the issue, and verifies SHA-256 equality across the local file, native download, and RustFS S3 object. This proves the media storage path; it is not an agent-created application UI change. The implementation scenario uses the same native upload mechanism for screenshots/video of the actual model-authored app, with reusable `attachVerified()` hash verification.

Forgejo's `[storage]` uses its `minio` driver against RustFS; attachment ACLs and links remain Forgejo-owned. No direct object URLs are exposed. Actions logs and other supported storage subsystems inherit the same S3 backend. See the [Forgejo storage documentation](https://forgejo.org/docs/latest/admin/setup/storage/).

## Lifecycle and Kubernetes mapping

| Compose service | Kubernetes counterpart |
| --- | --- |
| Forgejo + Git data volume | Deployment/StatefulSet + repository PVC |
| PostgreSQL | Managed database or database operator |
| RustFS | S3 service / RustFS StatefulSet |
| Valkey with AOF | Persistent Redis-compatible queue |
| Actions runner | Runner Deployment or ephemeral Job pool |
| `.env` and Actions secrets | Secret resources / secret manager |

All service images are digest-pinned. Valkey is actually configured as Forgejo's queue, not an unused sidecar. This is architectural parity, not a tested Kubernetes deployment or HA topology.

The runner uses the container-engine socket to start disposable job containers. This grants broad host-container control and is appropriate only for trusted local fixtures. A Kubernetes deployment SHOULD use isolated worker nodes or a dedicated engine, scoped S3 credentials, TLS, network policies, and secret-manager integration. Model jobs do not execute candidate source code. Hidden implementation checks run in the separate restricted browser container without model/provider credentials.

The shared stack and scenario repos persist by default so evidence URLs remain usable. `pnpm down` stops the stack without deleting volumes. `FOUNDRY_STOP_AFTER_EVAL=1` stops it after a batch. `FOUNDRY_CLEANUP=delete` deletes only each attempt's repository, intentionally removing its native evidence. Timeouts request cancellation of the correlated workflow. Host crashes can leave jobs/resources; inspect them before cleanup. There is no automatic volume reaper.

## Verification

```sh
pnpm check
pnpm test
pnpm eval --force
pnpm smoke
```

Upstream interfaces: [agent-eval](https://github.com/vercel-labs/agent-eval), [runner registration](https://forgejo.org/docs/latest/admin/actions/registration/), [RustFS containers](https://docs.rustfs.com/en/installation/container).

## Local browser auto-login

Open **http://foundry.localhost:13001** to browse as `ncrmro` without entering a password. `corepack pnpm run up` starts the proxy. `foundry.localhost` resolves to loopback in modern browsers and keeps its cookies separate from the normal localhost endpoint and other experiments. The proxy binds only to `127.0.0.1`; other Host headers are rejected.

The normal **http://localhost:13000** URL, Forgejo ROOT_URL, runner URL and token-based eval/API authentication remain unchanged. The normal port passes through a header-stripping proxy, because Forgejo's trusted-proxy address setting does not itself restrict identity-header authentication. The browser endpoint overwrites the identity with `ncrmro`; the normal endpoint removes it. Forgejo has no directly published host port. A random 192-bit header name, stored only in private `.env`, authenticates proxy requests; ordinary runner/network callers cannot forge the standard `X-WEBAUTH-USER` header to impersonate you. Never expose the generated Nginx configuration or this secret. API proxy authentication and automatic user registration remain disabled. Keep private-artifact/auth tests on port 13000.

`FORGEJO_AUTO_LOGIN_PORT` can override the convenience port. This is a local development account shortcut, not a production authentication setup. The proxy translates canonical browser links and redirects to its hostname; share the normal URLs with automation.

Run `corepack pnpm seed-env` before starting an older checkout: it adds the private auto-login secret to an existing `.env` while preserving all credentials. New `.env` files include it automatically. Verify the running setup with `node scripts/check-auto-login.mjs`.
