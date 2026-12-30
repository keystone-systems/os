# KS CLI release candidate dry run

The KS CLI release candidate dry run builds the selected revision and records
seven enrollment screens using in-memory PIV keys and simulated isolation.
The root ceremony VM shares the software PIV fixture and exercises firewall
cleanup separately. The preview creates no release, tag or published root.

Same-repository pull requests touching the CLI or preview run automatically.
Once Forgejo discovers the workflow on the default branch, choose **Actions →
KS CLI release candidate dry run → Run workflow**, select the PR branch and
download the **ks-cli-preview** artifact. Compare its revision.txt to the PR
head. The sample images in docs/os/ks-cli-preview are a single reviewed run.
Fresh simulations generate new keys, fingerprints and timestamps.

For a local run on Linux with Nix, check out the desired branch and run
`nix shell --inputs-from . nixpkgs#nodejs nixpkgs#util-linux -c bash bin/ks-cli-dry-run`.
The screenshots and revision are written to `ks-cli-preview/`.
Observability and product metrics are not applicable.
