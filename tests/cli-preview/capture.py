"""Drive the packaged root wizard using disposable software devices."""
import hashlib
import json
import os
from contextlib import nullcontext
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
sys.path.insert(1, str(Path(__file__).resolve().parents[1] / "integration"))
import root_ca as ca
import root_wizard
from software_piv import Token


draw = root_wizard.Wizard.draw


def capture(self, prompt="", value=""):
    draw(self, prompt, value)
    if prompt and not value:
        os.write(1, b"\x1b]777;capture\x07")


with TemporaryDirectory() as home, patch.object(ca.os, "geteuid", return_value=1000):
    os.environ.update(HOME=home, LINES="32", COLUMNS="100", TERM="xterm-256color")
    for name in ("SSH_TTY", "SSH_CONNECTION", "SSH_CLIENT"):
        os.environ.pop(name, None)
    ca.INVENTORY = Path(home) / "devices.json"
    ca.INVENTORY.write_text(json.dumps({
        name: hashlib.sha256(str(serial).encode()).hexdigest()
        for name, serial in (("green", 100), ("black", 200))
    }))
    green = (Token(), SimpleNamespace(serial=100))
    black = (Token(), SimpleNamespace(serial=200))
    ca.isolated = lambda ui: nullcontext(lambda: None)
    ca.PivSession = lambda token: token
    ca.get_pivman_data = lambda token: SimpleNamespace(has_stored_key=True)
    ca.get_pivman_protected_data = lambda token: SimpleNamespace(key=b"fixture")
    sys.argv = ["ks", "--guided", "--name", "Example", "--primary", "green", "--recovery", "black"]
    root_wizard.Wizard.draw = capture
    with patch.object(ca, "list_all_devices", side_effect=[[green], [black], [green]]), \
         patch.object(root_wizard.Wizard, "key", side_effect=iter("\n\x1bq")):
        assert ca.main() == 1
    answers = ["", "y", "", "", "y", "fixture", "fixture", "",
               "", "yes", "fixture", "fixture", "", "q"]
    with patch.object(ca, "list_all_devices", side_effect=[[green], [black], [green]]), \
         patch.object(root_wizard.Wizard, "key", side_effect=iter("\n".join(answers))):
        assert ca.main() == 0
    assert green[0].cert.public_key() != black[0].cert.public_key()
    for device in (green, black):
        device[0].cert.verify_directly_issued_by(device[0].cert)

# Capture the installed dashboard using the same in-memory certificate.
import curses
import secrets_tui as dashboard


class PreviewScreen:
    def __init__(self, screen):
        self.screen = screen
        self.keys = iter("d?q")

    def __getattr__(self, name):
        return getattr(self.screen, name)

    def getch(self):
        os.write(1, b"\x1b]777;capture\x07")
        return ord(next(self.keys))


def fixture_snapshot(*, summary, fleet):
    if summary:
        return ["Green                       Connected   •   Firmware 5.7.4",
                *dashboard.capability_lines(green[0]), "", "Black                       Disconnected",
                "  Connect this key to inspect its credentials."]
    return ["green   Connected   Firmware 5.7.4", *dashboard.device_lines(green[0])]


with patch.object(dashboard, "snapshot", fixture_snapshot):
    curses.wrapper(lambda screen: dashboard.dashboard(PreviewScreen(screen), ["Fixture fleet"], []))
