# Lightweight evalModules contract tests for `keystone.os.signedCache`.
{ pkgs, lib }:
let
  evalOsSignedCache =
    extraCfg:
    (lib.evalModules {
      specialArgs = { inherit pkgs; };
      modules = [
        {
          options = {
            assertions = lib.mkOption {
              type = lib.types.listOf lib.types.unspecified;
              default = [ ];
            };
            environment.etc = lib.mkOption {
              type = lib.types.attrsOf lib.types.unspecified;
              default = { };
            };
            keystone.os = {
              enable = lib.mkOption {
                type = lib.types.bool;
                default = true;
              };
              binaryCaches = {
                ksSystems = {
                  enable = lib.mkOption {
                    type = lib.types.bool;
                    default = true;
                  };
                  url = lib.mkOption {
                    type = lib.types.str;
                    default = "https://ks-systems.cachix.org";
                  };
                  publicKey = lib.mkOption {
                    type = lib.types.str;
                    default = "ks-systems.cachix.org-1:Abbd38auzcLIfJUtX7kSD6zdGUU4v831Sb2KfajR5Mo=";
                  };
                };
                extra = lib.mkOption {
                  type = lib.types.attrsOf lib.types.unspecified;
                  default = { };
                };
              };
            };
          };
        }
        ../../modules/os/signed-cache.nix
        extraCfg
      ];
    }).config;

  failedAssertions = cfg: map (a: a.message) (builtins.filter (a: !a.assertion) cfg.assertions);

  defaultCfg = evalOsSignedCache { };

  validCfg = evalOsSignedCache {
    keystone.os.binaryCaches.extra.fleet = {
      enable = true;
      url = "https://cache.example.com/nix-cache";
      publicKey = "cache.example.com-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=";
    };
    keystone.os.signedCache = {
      enable = true;
      channelUrl = "https://cache.example.com/os-channels/";
      rootCaPem = "-----BEGIN CERTIFICATE-----\nTESTROOT\n-----END CERTIFICATE-----\n";
      publicKeys = [ "-----BEGIN PUBLIC KEY-----\nTESTPUB\n-----END PUBLIC KEY-----\n" ];
      allowedLeafSubjects = [ "CN=os-channel-signer.example.com" ];
      allowedLeafSanUris = [ "https://git.example.com/org/ks-config" ];
      maxAgeSeconds = 3600;
    };
  };
  validJson = builtins.fromJSON validCfg.environment.etc."keystone/os/signed-cache.json".text;

  missingTrustCfg = evalOsSignedCache {
    keystone.os.signedCache = {
      enable = true;
      channelUrl = "https://cache.example.com/os-channels";
    };
  };

  queryUrlCfg = evalOsSignedCache {
    keystone.os.signedCache = {
      enable = true;
      channelUrl = "https://cache.example.com/os-channels?foo=bar";
      rootCaPem = "-----BEGIN CERTIFICATE-----\nTESTROOT\n-----END CERTIFICATE-----\n";
    };
  };

  mutableRootCaCfg = evalOsSignedCache {
    keystone.os.signedCache = {
      enable = true;
      channelUrl = "https://cache.example.com/os-channels";
      rootCaFile = "/tmp/mutable.pem";
    };
  };

  badPubkeyCfg = evalOsSignedCache {
    keystone.os.signedCache = {
      enable = true;
      channelUrl = "https://cache.example.com/os-channels";
      publicKeys = [ "/etc/keys/raw-path.pub" ];
    };
  };
in
assert lib.assertMsg (
  !(defaultCfg.environment.etc ? "keystone/os/signed-cache.json")
  && !(defaultCfg.environment.etc ? "keystone/os/trust/root-ca.pem")
) "keystone.os.signedCache must default to disabled with no trust files materialized";
assert lib.assertMsg
  (
    failedAssertions validCfg == [ ]
    && validJson.enable
    && validJson.channelUrl == "https://cache.example.com/os-channels"
    && validJson.substituter == "https://cache.example.com/nix-cache"
    && validJson.hasRootCa
    && validJson.publicKeyCount == 1
    && (validCfg.environment.etc ? "keystone/os/trust/root-ca.pem")
    && (validCfg.environment.etc ? "keystone/os/trust/pubkeys/key-0.pem")
  )
  "valid keystone.os.signedCache config must pass assertions and materialize immutable trust anchors";
assert lib.assertMsg (lib.any (m: lib.hasInfix "at least one trust anchor" m) (
  failedAssertions missingTrustCfg
)) "signedCache without trust anchors must fail closed";
assert lib.assertMsg (lib.any (m: lib.hasInfix "without query strings or fragments" m) (
  failedAssertions queryUrlCfg
)) "signedCache channelUrl with query string must fail closed";
assert lib.assertMsg (lib.any (m: lib.hasInfix "not a mutable string path" m) (
  failedAssertions mutableRootCaCfg
)) "signedCache rootCaFile mutable string path must fail closed";
assert lib.assertMsg (lib.any (m: lib.hasInfix "-----BEGIN PUBLIC KEY-----" m) (
  failedAssertions badPubkeyCfg
)) "signedCache publicKeys without PEM header must fail closed";
pkgs.runCommand "os-signed-cache-eval-check" { } ''
  touch "$out"
''
