"""Keystone CLI (`ks`) main command dispatcher (stdlib-only Python)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from ks_cli import publish, secrets, update

SYSTEM_FLAKE_FILE = Path("/run/current-system/keystone-system-flake")
AGE_YUBIKEY_RE = re.compile(r"age1yubikey1[a-z0-9]*")

USAGE = """\
usage: ks <command> [flags] [HOSTS]

commands:
  build [HOSTS]              build the system closure for each host
  switch [--boot] [--dry-run] [HOSTS]
                             build and activate the current local state
  update --client            update your local Home Manager profile (see --help)
  update client              fleet host if enrolled, otherwise local after enrollment check
  update [OPTIONS] [HOSTS...]
                             plan and deploy OS (and optional consumer service)
                             layers across fleet hosts; run 'ks update --help'
                             for all options
  publish [OPTIONS]          build, push signed Nix closures to S3, and publish
                             OpenBao/YubiKey-signed OS & Home channel manifests
                             (zero SOPS); run 'ks publish --help' for options
  activate <STORE_PATH>      activate a pre-built system closure
  approve --reason R -- CMD [ARG ...]
                             run an allowlisted privileged command
  secrets [SUBCMD] [ARGS]    manage SOPS files, TPM2 enrollment/sealing,
                             OpenBao SSH certs, and flake secrets commands;
                             run 'ks secrets --help' for all subcommands
  menu update entries|dispatch
                             Walker update provider (inert: emits no entries)
  hardware-key doctor [--host H] [--strict] [--json]
                             audit committed hardware-key state against a host
  hardware-key register NAME [--serial S] [--owner U] [--repo DIR]
                             enroll a connected token and print its registration

global flags:
  --flake PATH               consumer flake (default: the path recorded at
                             /run/current-system/keystone-system-flake)
  -h, --help                 show this help

HOSTS is a comma-separated list. When omitted, build/switch use the current host; update targets the fleet (or current host for --dev/--test/--store-path).
"""


def die(msg: str) -> None:
    print(f"ks: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(1)


def note(msg: str) -> None:
    print(f"ks: {msg}", file=sys.stderr, flush=True)


def _hostname() -> str:
    env_host = os.environ.get("HOSTNAME")
    if env_host:
        return env_host
    try:
        res = subprocess.run(["hostname"], capture_output=True, text=True, check=False)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except OSError:
        pass
    return socket.gethostname()


def resolve_flake(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    if SYSTEM_FLAKE_FILE.is_file():
        try:
            text = SYSTEM_FLAKE_FILE.read_text(encoding="utf-8").strip()
            if text:
                return Path(text)
        except OSError:
            pass
    die("no consumer flake found. Pass --flake PATH.")
    raise AssertionError("unreachable")


def split_hosts(raw: str | None, local_host: str) -> list[str]:
    """Split comma-separated host list, defaulting to local_host. Rejects empty segments."""
    if not raw:
        return [local_host]
    if raw.startswith(",") or raw.endswith(",") or ",," in raw:
        die(f"malformed host list: {raw}")
    hosts = raw.split(",")
    if any(not h for h in hosts):
        die(f"malformed host list: {raw}")
    return hosts


def switch_one_host(
    flake: Path, action: str, dry_run: bool, host: str, local_host: str
) -> bool:
    if host != local_host:
        if action != "switch":
            print(
                f"ks: ks-fleet deploy has no --boot mode; {host} cannot take --boot.",
                file=sys.stderr,
            )
            return False
        if dry_run:
            note(f"{host}: would deploy remote via ks-fleet (switch)")
            return True
        if shutil.which("ks-fleet") is None:
            print(
                f"ks: ks-fleet is not on PATH; cannot deploy remote host {host}.",
                file=sys.stderr,
            )
            return False
        note(f"delegating {host} to ks-fleet deploy")
        res = subprocess.run(
            ["ks-fleet", "deploy", host, "--flake", str(flake), "--durable"],
            check=False,
        )
        return res.returncode == 0

    note(f"building {host}")
    build = subprocess.run(
        [
            "nix",
            "build",
            "--no-write-lock-file",
            "--no-link",
            "--print-out-paths",
            f"{flake}#nixosConfigurations.{host}.config.system.build.toplevel",
        ],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if build.returncode != 0 or not build.stdout.strip():
        print(f"ks: build failed for {host}", file=sys.stderr)
        return False
    closure = build.stdout.strip().splitlines()[-1]

    target_profile = (
        "/nix/var/nix/profiles/system" if action == "boot" else "/run/current-system"
    )
    current = os.path.realpath(target_profile) if os.path.exists(target_profile) else ""
    if current and current == closure:
        note(f"{host}: up to date ({closure})")
        return True
    if dry_run:
        note(f"{host}: would {action} ({closure})")
        return True

    preflight = Path(closure) / "sw/bin/ks-dotfiles-preflight"
    if not (preflight.is_file() and os.access(preflight, os.X_OK)):
        print(f"ks: built system has no dotfiles preflight: {closure}", file=sys.stderr)
        return False
    if subprocess.run(["sudo", str(preflight)], check=False).returncode != 0:
        print(f"ks: dotfiles preflight failed; system not installed on {host}", file=sys.stderr)
        return False

    note(f"installing {action} generation on {host}")
    rebuild_bin = shutil.which("nixos-rebuild") or "nixos-rebuild"
    if shutil.which("systemd-run") and os.path.isdir("/run/systemd/system"):
        cmd = [
            "sudo",
            "systemd-run",
            "--wait",
            "--collect",
            f"--setenv=PATH={os.environ.get('PATH', '')}",
            f"--unit=ks-{action}-{host}-{int(time.time())}",
            rebuild_bin,
            action,
            "--no-reexec",
            "--store-path",
            closure,
        ]
    else:
        cmd = ["sudo", rebuild_bin, action, "--no-reexec", "--store-path", closure]
    if subprocess.run(cmd, check=False).returncode != 0:
        print(f"ks: {action} installation failed on {host}", file=sys.stderr)
        return False
    note(f"{action} installation completed on {host}")
    return True


def cmd_build(args: Sequence[str], explicit_flake: str | None, local_host: str) -> int:
    hosts = split_hosts(args[0] if args else None, local_host)
    flake = resolve_flake(explicit_flake)
    installables = [
        f"{flake}#nixosConfigurations.{h}.config.system.build.toplevel" for h in hosts
    ]
    note(f"building {' '.join(hosts)}")
    return subprocess.run(
        ["nix", "build", "--print-out-paths", *installables], check=False
    ).returncode


def cmd_switch(args: Sequence[str], explicit_flake: str | None, local_host: str) -> int:
    action = "switch"
    dry_run = False
    rest: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--boot":
            action = "boot"
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--":
            rest.extend(args[i + 1 :])
            break
        elif arg.startswith("-"):
            die(f"unknown flag for switch: {arg}")
        else:
            rest.extend(args[i:])
            break
        i += 1
    if len(rest) > 1:
        die(f"unexpected extra arguments for switch: {' '.join(rest[1:])}")
    flake = resolve_flake(explicit_flake)
    hosts = split_hosts(rest[0] if rest else None, local_host)
    for host in hosts:
        if not switch_one_host(flake, action, dry_run, host, local_host):
            die(f"switch failed for {host}")
    return 0


def client_is_enrolled() -> bool:
    """Preserve the existing positional target on fleets with a host named client."""
    try:
        root = Path(SYSTEM_FLAKE_FILE.read_text().strip())
        if not root.is_absolute():
            raise ValueError("expected an absolute system flake path")
        policy = json.loads((root / "fleet-trust.json").read_text())
        if not isinstance(policy, dict) or not isinstance(policy.get("modes"), dict):
            raise ValueError("missing or invalid fleet modes")
    except (OSError, ValueError) as exc:
        die(f"cannot check fleet enrollment: {exc}. Use ks update --client for local Home Manager.")
    return "client" in policy["modes"]


def cmd_update_client(args: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="ks update --client",
        description="Reconcile the current user's Home Manager profile without a fleet update.",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--home-flake", help="Home Manager flake with optional #profile")
    source.add_argument("--debug", choices=("terminal", "desktop"),
                        help="use the OS-pinned recovery product instead of the user flake")
    parser.add_argument("--build", action="store_true", help="build without activation")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--local-build",
        "--dev",
        dest="local_build",
        action="store_true",
        help="bypass the signed cache channel and evaluate/build locally",
    )
    parser.add_argument("--dry-run", action="store_true", help="show the command without running it")
    opts = parser.parse_args(args)
    if os.geteuid() == 0:
        die("run ks update --client as the intended user")
    command = ["ks-home-apply"]
    if opts.debug:
        command.extend(["--flake", f"ks-{opts.debug}"])
    elif opts.home_flake:
        command.extend(["--flake", opts.home_flake])
    if opts.build:
        command.append("--build")
    if opts.offline:
        command.append("--offline")
    if opts.force:
        command.append("--force")
    if opts.local_build:
        command.append("--local-build")
    if opts.dry_run:
        print(shlex.join(command))
        return 0
    if not shutil.which(command[0]):
        die("ks-home-apply is missing. Enable out-of-band Home Manager on this host.")
    return subprocess.run(command, check=False).returncode


def cmd_update(
    args: Sequence[str],
    explicit_flake: str | None,
    local_host: str,
    *,
    geteuid: Callable[[], int] = os.geteuid,
) -> int:
    return update.cmd_update(args, explicit_flake, local_host, geteuid=geteuid)


def cmd_activate(args: Sequence[str]) -> int:
    closure = args[0] if args else ""
    if not closure:
        die("activate needs a store path")
    if not os.path.exists(closure):
        die(f"no such path: {closure}")
    resolved = os.path.realpath(closure)
    if not resolved.startswith("/nix/store/"):
        die(f"refusing to activate a path outside /nix/store: {resolved}")
    stc = Path(resolved) / "bin/switch-to-configuration"
    if not (stc.is_file() and os.access(stc, os.X_OK)):
        die(f"not a system closure: {resolved}")
    preflight = Path(resolved) / "sw/bin/ks-dotfiles-preflight"
    if not (preflight.is_file() and os.access(preflight, os.X_OK)):
        die(f"system has no dotfiles preflight: {resolved}")
    if subprocess.run([str(preflight)], check=False).returncode != 0:
        die("dotfiles preflight failed; system not installed")
    subprocess.run(
        ["nix-env", "--profile", "/nix/var/nix/profiles/system", "--set", resolved],
        check=True,
    )
    return subprocess.run([str(stc), "switch"], check=False).returncode


def cmd_approve(args: Sequence[str]) -> int:
    reason = ""
    cmd: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--reason":
            if i + 1 >= len(args):
                die("--reason requires a value")
            reason = args[i + 1]
            i += 2
        elif args[i] == "--":
            cmd = list(args[i + 1 :])
            break
        else:
            die(f"unknown flag for approve: {args[i]}")
    if not reason:
        die("--reason is required")
    if not cmd:
        die("missing command after --")

    helper = shutil.which("keystone-approve-exec")
    if not helper and os.access("/run/current-system/sw/bin/keystone-approve-exec", os.X_OK):
        helper = "/run/current-system/sw/bin/keystone-approve-exec"
    if not helper:
        die(
            "keystone-approve-exec is not available. "
            "Enable keystone.security.privilegedApproval on this host first."
        )

    validate = subprocess.run(
        [helper, "--validate", "--reason", reason, "--", *cmd],
        stdout=subprocess.DEVNULL,
        check=False,
    )
    if validate.returncode != 0:
        die("approval request rejected by policy")

    exec_args = [helper, "--reason", reason, "--", *cmd]
    if os.geteuid() == 0 or os.environ.get("KS_APPROVE_EXECUTING"):
        os.execv(helper, exec_args)
    if (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")) and shutil.which("pkexec"):
        os.execvp("pkexec", ["pkexec", *exec_args])
    os.execvp("sudo", ["sudo", *exec_args])
    return 0


def cmd_menu(args: Sequence[str]) -> int:
    if len(args) < 2 or args[0] != "update":
        die("usage: ks menu update {entries|dispatch TOKEN}")
    if args[1] == "entries":
        print("[]")
        return 0
    if args[1] == "dispatch":
        note("the update menu is not available; run 'ks update' from a terminal")
        return 0
    die("usage: ks menu update {entries|dispatch TOKEN}")
    return 1


def cmd_hardware_key(
    args: Sequence[str], explicit_flake: str | None, local_host: str
) -> int:
    if not args:
        die("usage: ks hardware-key {doctor|register}")
    sub = args[0]
    rest = list(args[1:])
    if sub == "doctor":
        if shutil.which("ks-hardware-key-audit") is None:
            die("ks-hardware-key-audit is not on PATH")
        final_args = list(rest)
        if "--flake" not in final_args:
            final_args = ["--flake", str(resolve_flake(explicit_flake)), *final_args]
        if "--host" not in final_args:
            final_args = ["--host", local_host, *final_args]
        os.execvp("ks-hardware-key-audit", ["ks-hardware-key-audit", *final_args])
    if sub == "register":
        return _hardware_key_register(rest, explicit_flake, local_host)
    die("usage: ks hardware-key {doctor|register}")
    return 1


def _hardware_key_register(
    args: Sequence[str], explicit_flake: str | None, local_host: str
) -> int:
    if not args:
        die("usage: ks hardware-key register NAME [--serial S] [--owner U] [--repo DIR]")
    name = args[0]
    serial = ""
    owner = os.environ.get("USER", "")
    repo = ""
    i = 1
    while i < len(args):
        flag = args[i]
        if flag == "--serial" and i + 1 < len(args):
            serial = args[i + 1]
            i += 2
        elif flag == "--owner" and i + 1 < len(args):
            owner = args[i + 1]
            i += 2
        elif flag == "--repo" and i + 1 < len(args):
            repo = args[i + 1]
            i += 2
        else:
            die(f"unknown flag for register: {flag}")
    if not owner:
        die("--owner is required when $USER is unset")
    repo_path = Path(repo) if repo else resolve_flake(explicit_flake)

    if not serial:
        res = subprocess.run(
            ["ykman", "list", "--serials"], capture_output=True, text=True, check=False
        )
        serials = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        if not serials:
            die("no hardware key detected. Insert one, or pass --serial.")
        if len(serials) > 1:
            die("more than one hardware key is connected. Pass --serial to choose one.")
        serial = serials[0]
    note(f"using token serial {serial}")

    handle_dir = repo_path / "hardware-keys"
    handle_dir.mkdir(parents=True, exist_ok=True)
    handle = handle_dir / name
    handle_source = (
        f"../hardware-keys/{name}"
        if (repo_path / "modules/keys.nix").is_file()
        else f"./hardware-keys/{name}"
    )
    if handle.exists():
        note(f"reusing the existing key handle at {handle}")
    else:
        note("touch the token to create a resident credential")
        subprocess.run(
            [
                "ssh-keygen",
                "-t",
                "ed25519-sk",
                "-O",
                "resident",
                "-O",
                f"application=ssh:{name}",
                "-C",
                f"{owner}-{name}",
                "-N",
                "",
                "-f",
                str(handle),
            ],
            check=True,
        )
    pub_parts = Path(f"{handle}.pub").read_text(encoding="utf-8").split()
    pubkey = f"{pub_parts[0]} {pub_parts[1]}"

    age_recipient = ""
    age_res = subprocess.run(
        ["age-plugin-yubikey", "--list"], capture_output=True, text=True, check=False
    )
    if age_res.returncode == 0:
        lines = age_res.stdout.splitlines()
        for idx, line in enumerate(lines):
            if f"Serial: {serial}" in line:
                window = "\n".join(lines[idx : idx + 2])
                m = AGE_YUBIKEY_RE.search(window)
                if m:
                    age_recipient = m.group(0)
                    break
    if not age_recipient:
        note(f"no age recipient found for {serial}; run 'age-plugin-yubikey' to generate one")

    note("touch the token again to create the PAM/U2F registration")
    pam_res = subprocess.run(
        ["pamu2fcfg", "-o", f"pam://{local_host}", "-i", f"pam://{local_host}"],
        capture_output=True,
        text=True,
        check=False,
    )
    pam_raw = pam_res.stdout.strip()
    pam_prefix = f"{owner}:"
    pam_fragment = pam_raw[len(pam_prefix) :] if pam_raw.startswith(pam_prefix) else pam_raw

    print(
        f"""
# Add to keystone.hardwareKeys — presence enables the key fleet-wide.
keystone.hardwareKeys.{name} = "{serial}";

# Add to keystone.hardwareKeyRegistrations.
keystone.hardwareKeyRegistrations.{name} = {{
  owner = "{owner}";
  sshPublicKeys = [ "{pubkey}" ];
  pamU2f = [ "{pam_fragment}" ];
  ageRecipients = [ "{age_recipient}" ];
}};

# Add to the keystone.keys module. handleSource is relative to that file.
keystone.keys.{owner}.hardwareKeys.{name} = {{
  publicKey = "{pubkey}";
  handleSource = {handle_source};
}};

# Key handle written to {handle}{{,.pub}}. Commit both."""
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    explicit_flake: str | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--flake":
            if i + 1 >= len(args):
                die("--flake requires a path")
            explicit_flake = args[i + 1]
            i += 2
        elif arg in ("-h", "--help", "help"):
            sys.stdout.write(USAGE)
            return 0
        else:
            break

    if i >= len(args):
        sys.stdout.write(USAGE)
        return 1

    command = args[i]
    rest = args[i + 1 :]
    if command == "update" and rest:
        # --flake has always identified a fleet, in either argument position.
        # Require --home-flake for a one-off Home Manager source.
        if rest[0] == "--client":
            if explicit_flake is not None:
                die("use --home-flake to select a Home Manager source")
            return cmd_update_client(rest[1:])
        if rest[0] == "client" and explicit_flake is None and "--flake" not in rest:
            if not client_is_enrolled():
                return cmd_update_client(rest[1:])
    local_host = _hostname()

    if command == "build":
        return cmd_build(rest, explicit_flake, local_host)
    if command == "switch":
        return cmd_switch(rest, explicit_flake, local_host)
    if command == "update":
        return cmd_update(rest, explicit_flake, local_host)
    if command == "publish":
        return publish.cmd_publish(rest, lambda: resolve_flake(explicit_flake))
    if command == "activate":
        return cmd_activate(rest)
    if command == "approve":
        return cmd_approve(rest)
    if command == "hardware-key":
        return cmd_hardware_key(rest, explicit_flake, local_host)
    if command == "menu":
        return cmd_menu(rest)
    if command == "secrets":
        return secrets.cmd_secrets(rest, lambda: resolve_flake(explicit_flake))
    die(f"unknown command: {command}. Run 'ks --help'.")
    return 1
