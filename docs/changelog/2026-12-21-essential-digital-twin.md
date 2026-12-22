# Essential NAS digital twin smoke

The matrix now declares an execution tier for each case. The generator checks
that it matches the verification boundary. Only MVP software cases can enter
the smoke suite. The simulated owner keys and the attestation key are ephemeral.
The smoke checks public anchor enrollment, signed approvals, PCR policy and
Stage-2 drift. Full OpenBao, recovery and network acceptance remain planned.

Run `node scripts/run-essential-twin-smoke.mjs` for a local check. It reports
missing TPM tools and uses synthetic evidence in that case. With the tools
installed it runs an isolated TPM 2.0 on private Unix sockets. The image
requires this path. Build it with `nix build .#essential-digital-twin-image`.
Its default command waits for `twin-ctl test --suite essential`.

The manual workflow defaults to `local-smoke`. For offline nektos/act, run
`bin/act-essential-twin -P ubuntu-latest=-self-hosted -e tests/fixtures/act-essential-twin-event.json`.
The helper removes only the Forgejo OIDC grant from a temporary copy because
act 0.2.97 rejects that field before selecting jobs.

For `kata-twin`, the runner needs Node, kubectl and a version of ks-twin
supporting a development namespace, the nas node and the essential suite.
Set `TWIN_IMAGE` to a published digest and optionally override `DEV_NAMESPACE`
(default `ncrmro-development`) and `TWIN_RUNNER`. Forgejo uses OIDC with
`K8S_API_SERVER`, PEM `K8S_CA_CERT` and optional `K8S_OIDC_AUDIENCE`. Under act,
replace the fixture argument with `--input mode=kata-twin`, pass the image
with `--var`, and explicitly supply a mounted `KUBECONFIG` with an ocean context.

The matrix check, fallback, strict swtpm run, Nix evaluation and build, and
network-disabled Podman test passed. Local act passed the smoke fixture.
Stubbed Kata and OIDC checks covered kubeconfig cleanup and teardown after
success and failure. The ks/services main revision inspected during development
(`aeb9aad8`) still uses the four-node CLI. Live Kata, Forgejo authentication
and physical hardware were outside this validation.
