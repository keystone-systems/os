# Update the local Home Manager profile independently

Run `ks update client` as the target user. The command uses the same declared profile and per-user lock as the systemd reconciler. It bypasses fleet planning, OS builds and service deployment. A failed build returns its status and leaves the active profile in place.

If the system flake pointer or fleet policy is missing or invalid, positional dispatch stops before activation. A fleet member named `client` keeps its positional deployment command. Use `ks update --client` to force the local profile or `ks update --host client` to select the host explicitly.

Use `--build` to check the activation package without activating or recording it. For recovery, `--debug terminal` or `--debug desktop` explicitly selects the product pinned by the running OS. A subsequent ordinary client update restores the declared selection. Use `--offline` when the inputs are available locally.

The CLI unit suite passed. Both recovery activation derivations evaluated on a deployed host.

Observability: N/A

Product metrics: N/A
