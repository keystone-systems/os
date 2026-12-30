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
}:
let
  runtimePath = lib.makeBinPath [
    age-plugin-yubikey
    coreutils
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
    runHook postInstall
  '';

  meta = with lib; {
    description = "Keystone CLI for building, deploying, and enrolling hardware keys";
    license = licenses.mit;
    maintainers = [ ];
    mainProgram = "ks";
  };
}
