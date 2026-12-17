# Shared parser/resolver for "username/keyname" hardware key references
# looked up from keystone.keys.<username>.hardwareKeys.<keyname>.
{ lib }:
let
  parseRef =
    ref:
    let
      parts = lib.splitString "/" ref;
    in
    if lib.length parts == 2 then
      {
        valid = true;
        username = lib.elemAt parts 0;
        keyname = lib.elemAt parts 1;
      }
    else
      {
        valid = false;
        username = null;
        keyname = null;
      };
in
{
  inherit parseRef;

  validateRef =
    keysCfg: ref:
    let
      parsed = parseRef ref;
    in
    {
      assertion =
        parsed.valid
        && keysCfg ? ${parsed.username}
        && keysCfg.${parsed.username}.hardwareKeys ? ${parsed.keyname};
      message =
        if parsed.valid then
          "keystone.hardwareKey.rootKeys references '${ref}' but no such key exists in keystone.keys.${parsed.username}.hardwareKeys.${parsed.keyname}"
        else
          "keystone.hardwareKey.rootKeys references '${ref}' which must be in 'username/keyname' format";
    };

  resolvePublicKey =
    keysCfg: ref:
    let
      parsed = parseRef ref;
    in
    keysCfg.${parsed.username}.hardwareKeys.${parsed.keyname}.publicKey;
}
