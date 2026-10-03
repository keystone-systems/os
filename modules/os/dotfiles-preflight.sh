# shellcheck shell=bash
while IFS= read -r entry; do
  name="$(jq -r .name <<<"$entry")"
  user_home="$(jq -r .homeDirectory <<<"$entry")"
  check="$(jq -r .check <<<"$entry")"
  live="$(jq -r .liveCheckout <<<"$entry")"
  # There are no target files to inspect on a first boot. Activation creates
  # the account/home and seeds the configured template. Never skip an existing
  # home or repository, including dangling symlinks.
  if [[ "$(jq -r .bootstrap <<<"$entry")" == true &&
        ! -e "$user_home" && ! -L "$user_home" &&
        ! -e "$live" && ! -L "$live" ]]; then
    template="$(jq -r .bootstrapTemplate <<<"$entry")"
    while IFS= read -r package; do
      if [[ ! "$package" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ || ! -d "$template/$package" ]]; then
        echo "dotfiles preflight: $name has invalid or missing template package: $package" >&2
        exit 1
      fi
    done < <(jq -r '.packages[]' <<<"$entry")
    echo "dotfiles preflight: $name will bootstrap a new home during activation" >&2
    continue
  fi
  echo "dotfiles preflight: checking $name" >&2
  if ! timeout --kill-after=5s 60s runuser -u "$name" -- env HOME="$user_home" "$check"; then
    echo "dotfiles preflight: $name failed or timed out; system not installed" >&2
    exit 1
  fi
done < <(jq -c '.users[]' "$KS_DOTFILES_PREFLIGHT_MANIFEST")
echo "dotfiles preflight: ok" >&2
