# ks — Keystone CLI, a stdlib-only Python front end over nixos-rebuild,
# ks-fleet, ks-operator-fleet, keystone-approve-exec, and the hardware-key tools.
#
# The CLI was a 35k-line Rust crate until 2026-08-02, then a bash+jq script.
# Moving it to stdlib Python removes jq/awk/sed glue while keeping zero
# third-party Python dependencies and fast CI builds. Add a subcommand here
# only when a module, a desktop menu, or the contributor workflow calls it.
{
  lib,
  stdenvNoCC,
  makeWrapper,
  age-plugin-yubikey,
  coreutils,
  curl,
  git,
  hostname,
  nix,
  nixos-rebuild,
  openssh,
  openssl,
  pam_u2f,
  python3,
  sops,
  ssh-to-age,
  yubikey-manager,
  nftables,
  systemd,
  bash,
}:
let
  ceremonyPython = python3.withPackages (ps: [
    yubikey-manager
    ps.cryptography
  ]);
  runtimePath = lib.makeBinPath [
    age-plugin-yubikey
    coreutils
    curl
    git
    hostname
    nix
    nixos-rebuild
    openssh
    openssl
    pam_u2f
    python3
    sops
    ssh-to-age
    yubikey-manager
  ];
in
stdenvNoCC.mkDerivation {
  pname = "ks";
  version = "0.2.0";

  src = ./.;

  nativeBuildInputs = [ makeWrapper ];

  dontBuild = true;

  installPhase = ''
    runHook preInstall
    mkdir -p "$out/bin" "$out/lib/ks"
    cp -r ks_cli "$out/lib/ks/ks_cli"
    find "$out/lib/ks" -name '__pycache__' -type d -exec rm -rf {} +
    install -m 0755 ks.py "$out/lib/ks/ks.py"
    makeWrapper "${python3}/bin/python3" "$out/bin/ks" \
      --add-flags "$out/lib/ks/ks.py" \
      --prefix PATH : "${runtimePath}"
    ${lib.optionalString stdenvNoCC.hostPlatform.isLinux ''
      substitute root-ca-guard.sh "$out/lib/ks/root-ca-guard" \
        --replace-fail '/bin/bash' '${bash}/bin/bash' \
        --replace-fail '@nft@' '${nftables}/bin/nft'
      chmod 0555 "$out/lib/ks/root-ca-guard"
      substitute root_ca.py "$out/lib/ks/root_ca.py" \
        --replace-fail '@systemdRun@' '${systemd}/bin/systemd-run' \
        --replace-fail '@nft@' '${nftables}/bin/nft'
      makeWrapper "${ceremonyPython}/bin/python3" "$out/lib/ks/init-root-ca" \
        --unset PYTHONPATH --unset PYTHONHOME \
        --add-flags "-sP $out/lib/ks/root_ca.py"
      install -m 0444 sign_intermediate.py "$out/lib/ks/sign_intermediate.py"
      makeWrapper "${ceremonyPython}/bin/python3" "$out/lib/ks/sign-intermediate" \
        --unset PYTHONPATH --unset PYTHONHOME \
        --add-flags "-sP $out/lib/ks/sign_intermediate.py" \
        --prefix PATH : "${lib.makeBinPath [ openssl ]}"
      install -m 0444 sign_channel_leaf.py "$out/lib/ks/sign_channel_leaf.py"
      makeWrapper "${ceremonyPython}/bin/python3" "$out/lib/ks/sign-channel-leaf" \
        --unset PYTHONPATH --unset PYTHONHOME \
        --add-flags "-sP $out/lib/ks/sign_channel_leaf.py" \
        --prefix PATH : "${lib.makeBinPath [ openssl ]}"
      install -m 0444 root_wizard.py "$out/lib/ks/root_wizard.py"
      install -m 0444 secrets_tui.py "$out/lib/ks/secrets_tui.py"
      makeWrapper "${ceremonyPython}/bin/python3" "$out/lib/ks/tui" \
        --unset PYTHONPATH --unset PYTHONHOME \
        --add-flags "-sP $out/lib/ks/secrets_tui.py"
      install -m 0444 ${../../docs/os/root-ca.md} "$out/lib/ks/root-ca.md"
    ''}
    runHook postInstall
  '';

  meta = with lib; {
    description = "Keystone CLI for building, deploying, and enrolling hardware keys";
    license = licenses.mit;
    maintainers = [ ];
    mainProgram = "ks";
  };
}
