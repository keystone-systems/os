"""Disposable guest only. Exercise the installed guard and signer with fake PIV I/O."""
import importlib.util
import os
import pty
import select
import signal
import subprocess
import time
import sys
from types import SimpleNamespace
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes

assert os.path.exists("/etc/ks-ceremony-vm")
spec = importlib.util.spec_from_file_location("ceremony", sys.argv[1])
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
os.umask(0o077)


def connectivity(enabled):
    for ip in ("192.0.2.2", "fd00::2", "127.0.0.1"):
        result = subprocess.run(["ping", "-c1", "-W1", ip], capture_output=True)
        assert result.returncode == (0 if enabled or ip == "127.0.0.1" else 1), (ip, result)


sys.modules["root_ca"] = c
sys.path.insert(0, sys.argv[2])
from software_piv import Token


ui_spec = importlib.util.spec_from_file_location("dashboard", c.HERE / "secrets_tui.py")
ui = importlib.util.module_from_spec(ui_spec)
ui_spec.loader.exec_module(ui)
with patch.object(Token, "verify_pin", side_effect=AssertionError("status must never authenticate")) as verify:
    rows = ui.device_lines(Token())
    assert "2/3 CAUTION" in rows[0] and "3/3" in rows[0]
    assert any("Slot 9C" in line and "empty" in line for line in rows)
    verify.assert_not_called()
with patch.object(ui, "list_devices", return_value=[]):
    assert any("primary" in line and "unknown" in line for line in ui.snapshot())

fleet_host = {
    "sshEnabled": True, "rootLogin": "prohibit-password", "pubkey": True,
    "rootKeys": ["sk-ssh-ed25519@openssh.com AAA fixture"],
    "registrations": {"a": {"id": "first", "ssh": ["sk-ssh-ed25519@openssh.com AAA"]},
                      "b": {"id": "second", "ssh": ["sk-ssh-ed25519@openssh.com BBB"]}},
    "volumes": {"cryptroot": {"tokens": {"a": 0}, "options": ["fido2-device=auto"]}},
}
hosts = {"server": fleet_host, "other": dict(fleet_host, rootLogin="no", volumes={
    "credstore": {"tokens": {}, "options": ["fido2-device=auto"]}})}
rows = ui.fleet_rows(hosts, {"a": "first", "b": "second"}, "outside")
assert any(row.startswith("server") and "yes / -" in row and "0 / -" in row for row in rows)
assert any(row.startswith("other") and "disabled" in row and "auto !" in row for row in rows)
print("Fleet SSH key matching, root restrictions and LUKS token zero verified")

connectivity(True)
try:
    with c.isolated() as check:
        check()
        connectivity(False)
        raise KeyboardInterrupt
except KeyboardInterrupt:
    pass
connectivity(True)
print("Guest IPv4/IPv6 blocked, loopback retained, cancellation restored access", flush=True)

# No finally block runs after SIGKILL. The service must still see EOF.
pid = os.fork()
if pid == 0:
    with c.isolated() as check:
        check()
        os.kill(os.getpid(), signal.SIGKILL)
    os._exit(1)
assert os.waitpid(pid, 0)[1] == signal.SIGKILL
for _ in range(20):
    if subprocess.run(["ping", "-c1", "-W1", "192.0.2.2"], capture_output=True).returncode == 0:
        break
    time.sleep(0.1)
connectivity(True)
print("Controller death restored access", flush=True)

with patch("builtins.input", side_effect=["GENERAT", "CANCEL"]):
    try:
        c.confirm("GENERATE", "recovery")
    except SystemExit as exc:
        assert str(exc) == "Cancelled."
    else:
        raise AssertionError("Cancellation must stop enrollment")

devices = [(Token(), SimpleNamespace(serial=200)), (Token(), SimpleNamespace(serial=100))]
c.PivSession = lambda session: session
c.get_pivman_data = lambda session: SimpleNamespace(has_stored_key=True)
c.get_pivman_protected_data = lambda session: SimpleNamespace(key=b"fixture")
sys.argv = ["ks", "--primary", "primary", "--recovery", "recovery", "--name", "Fixture"]
with patch.object(c, "list_all_devices", return_value=[devices[0]]), \
     patch("builtins.input", side_effect=["ISOLATE", "", "GENERATE"]), \
     patch("getpass.getpass", side_effect=["fixture", "mistype", "fixture", "fixture"]), \
     patch.object(devices[0][0], "verify_pin", side_effect=c.InvalidPinError(2)) as verify:
    try:
        c.main()
    except SystemExit as exc:
        assert "2 attempts remaining" in str(exc) and "No key generated" in str(exc)
    else:
        raise AssertionError("Unexpected success with rejected PIN")
    verify.assert_called_once_with("fixture")
    assert devices[0][0].key is None
connectivity(True)
print("Mismatched PIN withheld, rejection stopped after one attempt, network restored", flush=True)

# Exercise curses and the real guest guard. Only the card and keystrokes are simulated.
os.environ.update(TERM="xterm-256color", LINES="32", COLUMNS="100")
# Drive the installed dashboard and wizard through a real terminal. Delay input
# after sudo so the dashboard's 250 ms timeout cannot leak into enrollment.
pid, terminal = pty.fork()
if pid == 0:
    os.execlp("ks", "ks", "secrets", "tui", "--primary", "primary",
              "--recovery", "recovery", "--name", "Fixture")

def wait_for_text(expected):
    output = b""
    deadline = time.monotonic() + 15
    while expected not in output:
        remaining = max(0, deadline - time.monotonic())
        assert select.select([terminal], [], [], remaining)[0], (expected, output)
        chunk = os.read(terminal, 65536)
        assert chunk, (expected, output)
        output += chunk
        assert b"Traceback" not in output, output

try:
    wait_for_text(b"e enroll roots")
    os.write(terminal, b"e")
    wait_for_text(b"Choose root identities")
    os.write(terminal, b"\r")
    wait_for_text(b"Review and isolate")
    os.write(terminal, b"y\r")
    wait_for_text(b"Connect only recovery")
    connectivity(False)
    os.write(terminal, b"\x1b")
    wait_for_text(b"Press any key to return.")
    connectivity(True)
    os.write(terminal, b"x")
    wait_for_text(b"e enroll roots")
    os.write(terminal, b"q")
    done, status = os.waitpid(pid, 0)
    assert done == pid and status == 0
finally:
    os.close(terminal)

print("Installed TUI terminal handoff and cancellation verified", flush=True)

sys.path.insert(0, str(c.HERE))
import root_wizard

# Exercise the fleet default for both guided enrollment and line-mode re-entry.
assert sys.argv[-2:] == ["--name", "Fixture"]
del sys.argv[-2:]
sys.argv.append("--guided")
with patch.object(root_wizard.Wizard, "key", side_effect=iter("\n\x1bq")), \
     patch.object(c, "isolated") as guard:
    assert c.main() == 1
    guard.assert_not_called()
answers = ["", "y", "", "", "y", "fixture", "fixture", "",
           "", "yes", "fixture", "fixture", "", "q"]
with patch.object(c, "list_all_devices", side_effect=[[devices[1]], [devices[0]], [devices[1]]]), \
     patch.object(root_wizard.Wizard, "key", side_effect=iter("\n".join(answers))):
    assert c.main() == 0
connectivity(True)
print("Guided cancellation, wrong device, enrollment and cleanup verified", flush=True)
sys.argv.pop()
# Re-enter via the line interface. Reject a different label and a blank answer.
answers = ["ISOLATE", "", "KEEP primary", "", "KEEP", "", "KEEP primary", ""]
with patch.object(c, "list_all_devices", side_effect=[[d] for d in devices]), \
     patch("builtins.input", side_effect=answers), patch("getpass.getpass", side_effect=AssertionError):
    c.main()
connectivity(True)
assert devices[0][0].cert.public_key() != devices[1][0].cert.public_key()
for token, _ in devices:
    cert = token.cert
    cert.verify_directly_issued_by(cert)
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.path_length == 1
print("Two independent self-signed roots and safe re-entry verified", flush=True)

# Replacement must match the old certificate, then generate a different key.
old_cert = devices[0][0].cert
fingerprint = old_cert.fingerprint(hashes.SHA256()).hex()
sys.argv.extend(["--replace-root", "recovery=" + fingerprint])
devices[0][0].allow_replace = True
with patch.object(c, "list_all_devices", side_effect=[[d] for d in devices]), \
     patch("builtins.input", side_effect=["ISOLATE", "", "REPLACE recovery", "", "KEEP", ""]), \
     patch("getpass.getpass", return_value="fixture"):
    c.main()
assert devices[0][0].cert.public_key() != old_cert.public_key()
assert devices[0][0].cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value == "Fixture recovery Root CA"
connectivity(True)
print("Fingerprint-pinned replacement and peer subject verified", flush=True)
