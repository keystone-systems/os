# Opt-in signed OS channel cache for zero-eval `ks update`.
#
# When enabled, materializes root-owned immutable trust anchors under
# `/etc/keystone/os/trust/` and non-secret channel config at
# `/etc/keystone/os/signed-cache.json`. Disabled by default to preserve
# User 2's offline/airgap appliance contract.
{
  config,
  lib,
  pkgs,
  ...
}:
with lib;
let
  osCfg = config.keystone.os;
  scCfg = osCfg.signedCache;
  system = pkgs.stdenv.hostPlatform.system;
  binaryCache = import ../../lib/binary-caches.nix { inherit lib; };

  enabledExtraBinaryCaches = attrValues (
    filterAttrs (_: binaryCache.usable) osCfg.binaryCaches.extra
  );
  derivedSubstituter =
    if enabledExtraBinaryCaches != [ ] then
      (head enabledExtraBinaryCaches).url
    else if binaryCache.usable osCfg.binaryCaches.ksSystems then
      osCfg.binaryCaches.ksSystems.url
    else
      null;
  effectiveSubstituter = if scCfg.substituter != null then scCfg.substituter else derivedSubstituter;

  hasRootCaFile = scCfg.rootCaFile != null;
  hasRootCaPem = scCfg.rootCaPem != null && scCfg.rootCaPem != "";
  hasRootCa = hasRootCaFile || hasRootCaPem;
  hasPublicKeys = scCfg.publicKeys != [ ];
  isImmutablePath = v: isPath v || isDerivation v;

  channelUrlValid =
    scCfg.channelUrl != null
    && binaryCache.credentialFreeHttpsUrl scCfg.channelUrl
    && !(hasInfix "?" scCfg.channelUrl)
    && !(hasInfix "#" scCfg.channelUrl);

  rootCaStoreFile =
    if !scCfg.enable then
      null
    else if hasRootCaFile && isImmutablePath scCfg.rootCaFile then
      scCfg.rootCaFile
    else if !hasRootCaFile && hasRootCaPem then
      pkgs.writeText "ks-os-root-ca.pem" scCfg.rootCaPem
    else
      null;

  pubkeyStoreFiles = optionals scCfg.enable (
    imap0 (
      idx: key: if isImmutablePath key then key else pkgs.writeText "ks-os-pubkey-${toString idx}.pem" key
    ) scCfg.publicKeys
  );

  signedCacheManifest = {
    enable = scCfg.enable;
    inherit system;
    channelUrl =
      if scCfg.enable && scCfg.channelUrl != null then removeSuffix "/" scCfg.channelUrl else null;
    substituter = if scCfg.enable then effectiveSubstituter else null;
    trustDir = "/etc/keystone/os/trust";
    hasRootCa = scCfg.enable && hasRootCa;
    publicKeyCount = if scCfg.enable then length scCfg.publicKeys else 0;
    allowedLeafSubjects = scCfg.allowedLeafSubjects;
    allowedLeafSanUris = scCfg.allowedLeafSanUris;
    maxAgeSeconds = scCfg.maxAgeSeconds;
  };
in
{
  options.keystone.os.signedCache = {
    enable = mkOption {
      type = types.bool;
      default = false;
      description = ''
        Enable cache-first, zero-eval OS closure resolution for `ks update`
        by verifying signed OS channel manifests offline against pinned fleet
        trust anchors (OpenBao Root CA or OpenBao Transit Cosign public keys).
        Human / YubiKey activation approval (`fleet-trust.json`) still applies.
      '';
    };

    channelUrl = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "https://cache.example.com/os-channels";
      description = ''
        Credential-free HTTPS base URL (no query string or fragment) for signed
        OS channel manifests (`<channelUrl>/<system>/<host>/<rev>/manifest.json`).
      '';
    };

    substituter = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "https://cache.example.com/nix-cache";
      description = ''
        Credential-free HTTPS Nix binary cache URL passed to
        `nix copy --option require-sigs true --from <substituter>`.
        Defaults to the host's first usable configured binary cache when null.
      '';
    };

    rootCaFile = mkOption {
      type = types.nullOr types.path;
      default = null;
      description = ''
        Nix path or store derivation for the pinned PEM Root CA certificate
        (e.g. a dual-YubiKey OpenBao Root CA). Mutually exclusive with `rootCaPem`.
      '';
    };

    rootCaPem = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = ''
        Inline PEM-encoded Root CA certificate for offline X.509 certificate
        chain verification. Mutually exclusive with `rootCaFile`.
      '';
    };

    allowedLeafSubjects = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "CN=os-channel-signer.example.com" ];
      description = ''
        Optional list of allowed X.509 leaf certificate subject patterns
        (exact RFC 2253 DN when containing `=`, or unambiguous single bare CN).
      '';
    };

    allowedLeafSanUris = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "https://git.example.com/org/ks-config" ];
      description = ''
        Optional list of allowed X.509 leaf certificate Subject Alternative
        Name (SAN) URIs matched directly from DER.
      '';
    };

    publicKeys = mkOption {
      type = types.listOf (types.either types.path types.str);
      default = [ ];
      description = ''
        Pinned PEM-encoded ECDSA P-256 or Ed25519 public keys (Nix paths,
        store derivations, or inline PEM strings) for offline verification of
        `cosign sign-blob --tlog-upload=false` OS channel signatures.
      '';
    };

    maxAgeSeconds = mkOption {
      type = types.ints.unsigned;
      default = 0;
      description = ''
        Maximum allowed manifest age in seconds based on its RFC 3339
        `timestamp`. Set to `0` (default) to disable staleness enforcement.
      '';
    };
  };

  config = mkIf (osCfg.enable && scCfg.enable) {
    assertions = [
      {
        assertion = channelUrlValid;
        message = "keystone.os.signedCache.channelUrl must be a valid credential-free HTTPS URL without query strings or fragments when signedCache is enabled";
      }
      {
        assertion = !(hasRootCaFile && hasRootCaPem);
        message = "keystone.os.signedCache.rootCaFile and rootCaPem are mutually exclusive; set only one";
      }
      {
        assertion = !hasRootCaFile || isImmutablePath scCfg.rootCaFile;
        message = "keystone.os.signedCache.rootCaFile must be a Nix path or store derivation, not a mutable string path";
      }
      {
        assertion = !hasRootCaPem || hasInfix "-----BEGIN CERTIFICATE-----" scCfg.rootCaPem;
        message = "keystone.os.signedCache.rootCaPem must contain a PEM-encoded certificate (-----BEGIN CERTIFICATE-----)";
      }
      {
        assertion = hasRootCa || hasPublicKeys;
        message = "keystone.os.signedCache requires at least one trust anchor (rootCaFile, rootCaPem, or non-empty publicKeys) when enabled";
      }
      {
        assertion = (scCfg.allowedLeafSubjects == [ ] && scCfg.allowedLeafSanUris == [ ]) || hasRootCa;
        message = "keystone.os.signedCache.allowedLeafSubjects and allowedLeafSanUris require rootCaFile or rootCaPem";
      }
      {
        assertion = effectiveSubstituter != null && binaryCache.credentialFreeHttpsUrl effectiveSubstituter;
        message = "keystone.os.signedCache requires a valid credential-free HTTPS substituter (either signedCache.substituter or a usable host binary cache)";
      }
      {
        assertion = all (
          key: isImmutablePath key || (isString key && hasInfix "-----BEGIN PUBLIC KEY-----" key)
        ) scCfg.publicKeys;
        message = "keystone.os.signedCache.publicKeys entries must be Nix paths, store derivations, or PEM public key strings (-----BEGIN PUBLIC KEY-----)";
      }
    ];

    environment.etc = {
      "keystone/os/signed-cache.json".text = builtins.toJSON signedCacheManifest;
    }
    // optionalAttrs (rootCaStoreFile != null) {
      "keystone/os/trust/root-ca.pem".source = rootCaStoreFile;
    }
    // listToAttrs (
      imap0 (
        idx: storeFile:
        nameValuePair "keystone/os/trust/pubkeys/key-${toString idx}.pem" { source = storeFile; }
      ) pubkeyStoreFiles
    );
  };
}
