# /// script
# requires-python = ">=3.11"
# dependencies = ["textual==8.2.8"]
# ///
"""Development dashboard. Run with uv and an installed Linux ks backend."""

import argparse
import asyncio
from pathlib import Path
import subprocess
import sys

from textual import work
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Footer, Static


class Secrets(App):
    CSS = """
    Screen { background: $surface; }
    #title { background: $primary; color: $text; padding: 0 2; text-style: bold; }
    #status { padding: 1 2 0 2; color: $warning; height: auto; }
    VerticalScroll { padding: 1 2; }
    #inventory { height: auto; }
    """
    BINDINGS = [("e", "enroll", "Enroll"), ("i", "sign_intermediate", "Sign Intermediate"),
                ("f", "fleet", "Fleet"),
                ("d", "details", "Details"), ("question_mark", "key_help", "Help"),
                ("r", "refresh_keys", "Refresh"), ("q", "quit", "Quit")]

    def __init__(self, backend, options):
        super().__init__()
        self.backend = backend
        self.options = options
        self.view_name = "keys"
        self.busy = False
        self.result = ""
        self.enroll_pending = False
        self.sign_pending = False

    def compose(self) -> ComposeResult:
        yield Static("KS SECRETS   /   Hardware keys", id="title")
        yield Static("Reading hardware…", id="status", markup=False)
        with VerticalScroll():
            yield Static("", id="inventory", markup=False)
        yield Footer()

    def on_mount(self):
        self.action_refresh_keys()
        self.set_interval(3, self.refresh_devices)

    def refresh_devices(self):
        if self.view_name in ("keys", "details") and not self.busy:
            self.action_refresh_keys()

    def action_fleet(self):
        self.switch_view("fleet")

    def action_details(self):
        self.switch_view("details")

    def action_key_help(self):
        self.switch_view("help")

    def switch_view(self, view):
        if self.busy:
            return
        self.view_name = "keys" if self.view_name == view else view
        self.query_one("#title", Static).update(
            "KS SECRETS   /   " + {"keys": "Hardware keys", "details": "Technical details", "fleet": "Fleet access", "help": "Help"}[self.view_name])
        self.query_one(VerticalScroll).scroll_home(animate=False)
        self.action_refresh_keys()

    @work
    async def action_refresh_keys(self):
        if self.busy:
            return
        self.busy = True
        status = self.query_one("#status", Static)
        args = [self.backend, "secrets", "tui", "--once"]
        if self.view_name == "keys":
            args.append("--summary")
        elif self.view_name == "help":
            args.append("--key-help")
        elif self.view_name == "fleet":
            status.update("Reading local fleet configuration…")
            args.append("--fleet")
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
            except asyncio.TimeoutError:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
                status.update("Inventory timed out. Press R to retry.")
                return
            if proc.returncode:
                status.update(f"Inventory failed (exit {proc.returncode}). Press R to retry.")
                return
            data = output.decode(errors="replace")
            if self.view_name == "fleet" and "FLEET CONFIG" in data:
                data = data[data.index("FLEET CONFIG"):]
            if self.view_name == "details":
                data = data.partition("\n")[2]
            self.query_one("#inventory", Static).update(data.strip())
            status.update(self.result or ("Local configuration • R refreshes" if self.view_name == "fleet"
                          else "Read only • Refreshes every 3 seconds • E enrolls roots • I signs OpenBao intermediate"))
        except OSError:
            status.update("Cannot start the installed ks backend. Check its path.")
        finally:
            self.busy = False
            if self.enroll_pending:
                self.enroll_pending = False
                self.call_later(self.action_enroll)
            elif self.sign_pending:
                self.sign_pending = False
                self.call_later(self.action_sign_intermediate)

    def action_enroll(self):
        if self.busy:
            self.enroll_pending = True
            self.query_one("#status", Static).update("Opening enrollment after the current key read…")
            return
        with self.suspend():
            try:
                result = subprocess.run([self.backend, "secrets", "init-root-ca",
                                         "--guided", *self.options])
                self.result = ("Enrollment complete. Verify both fingerprints independently."
                               if result.returncode == 0 else
                               "Enrollment stopped. Check Details for the current key status.")
            except (KeyboardInterrupt, OSError):
                self.result = "Enrollment interrupted. Check slot 9C and saved records."
        self.query_one("#status", Static).update(self.result)
        self.action_refresh_keys()

    def action_sign_intermediate(self):
        if self.busy:
            self.sign_pending = True
            self.query_one("#status", Static).update("Opening intermediate signing after the current key read…")
            return
        with self.suspend():
            try:
                result = subprocess.run([
                    self.backend, "secrets", "sign-intermediate",
                    "--openbao", "https://openbao.ncrmro.com",
                    "--pause",
                ])
                self.result = ("OpenBao Intermediate CA signed, imported, and verified."
                               if result.returncode == 0 else
                               "Intermediate signing stopped. Check OpenBao mount status before retrying.")
            except (KeyboardInterrupt, OSError):
                self.result = "Intermediate signing interrupted."
        self.query_one("#status", Static).update(self.result)
        self.action_refresh_keys()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", type=Path, required=True)
    args, options = parser.parse_known_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("Use a terminal or run ks secrets tui --once")
    Secrets(str(args.backend.resolve()), options).run()
