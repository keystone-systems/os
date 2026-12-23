# The twin's coordination server: Headscale behind nginx, as Mercury runs it.
#
# A real fleet gets its certificate from ACME. The sandbox has no network, so
# the certificate is self-signed and every host trusts it (`trust`).
{ pkgs }:
let
  name = "mercury";
  certificate =
    pkgs.runCommand "standard-fleet-twin-certificate" { nativeBuildInputs = [ pkgs.openssl ]; }
      ''
        mkdir -p $out
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -sha256 -days 3650 -nodes \
          -out $out/cert.pem -keyout $out/key.pem \
          -subj '/CN=${name}' -addext 'subjectAltName=DNS:${name}'
      '';
  stunPort = 3478;
in
{
  loginServer = "https://${name}";
  user = "twin";

  # Every host, the server included, verifies the login server.
  trust.security.pki.certificateFiles = [ "${certificate}/cert.pem" ];

  server =
    { config, ... }:
    {
      environment.etc."headscale/acl.hujson".text = builtins.toJSON {
        tagOwners."tag:server" = [ "twin@" ];
        acls = [
          {
            action = "accept";
            src = [ "*" ];
            dst = [ "*:*" ];
          }
        ];
      };

      services.headscale = {
        enable = true;
        address = "127.0.0.1";
        port = 8080;
        settings = {
          server_url = "https://${name}";
          logtail.enabled = false;
          policy.path = "/etc/headscale/acl.hujson";
          # Addresses are handed out in join order; the registry relies on it.
          prefixes = {
            v4 = "100.64.0.0/10";
            allocation = "sequential";
          };
          derp = {
            # No public relays are reachable; hosts fall back to this one.
            urls = [ ];
            server = {
              enabled = true;
              region_id = 999;
              stun_listen_addr = "0.0.0.0:${toString stunPort}";
            };
          };
          dns = {
            base_domain = "mercury.test";
            magic_dns = true;
            override_local_dns = false;
          };
        };
      };

      services.nginx = {
        enable = true;
        virtualHosts.${name} = {
          onlySSL = true;
          sslCertificate = "${certificate}/cert.pem";
          sslCertificateKey = "${certificate}/key.pem";
          locations."/" = {
            proxyPass = "http://127.0.0.1:${toString config.services.headscale.port}";
            proxyWebsockets = true;
          };
        };
      };

      # Only nginx and the relay's STUN need ingress; Headscale is loopback-only.
      networking.firewall = {
        allowedTCPPorts = [ 443 ];
        allowedUDPPorts = [ stunPort ];
      };

      environment.systemPackages = [ config.services.headscale.package ];
    };
}
