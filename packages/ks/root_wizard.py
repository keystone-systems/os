"""Local curses interface for the shared root ceremony."""

import curses
import getpass
import json
import textwrap


class Wizard:
    def __init__(self, screen):
        self.screen = screen
        self.suspended = False
        self.guide = ""
        self.configure_input()
        self.step("Choose root identities")

    def step(self, title):
        self.title = title
        self.lines = []
        self.attempts = ""

    def configure_input(self):
        # Reapply input modes after another program has owned the terminal.
        curses.cbreak()
        curses.noecho()
        self.screen.keypad(True)
        self.screen.timeout(-1)

    def key(self):
        return self.screen.get_wch()

    def draw(self, prompt="", value=""):
        while True:
            height, width = self.screen.getmaxyx()
            self.screen.erase()
            if height >= 22 and width >= 76:
                break
            self.screen.addnstr(0, 0, "Resize to 76 x 22 or Esc to stop", max(0, width - 1))
            self.screen.refresh()
            if self.key() == "\x1b":
                raise SystemExit("Cancelled.")
        try:
            curses.curs_set(int(bool(prompt) and value is not None))
        except curses.error:
            pass
        self.screen.addstr(0, 0, "KS SECRETS   /   " + self.title[:width - 20], curses.A_REVERSE)
        rows = [part for line in self.lines for part in textwrap.wrap(line, width - 2)]
        prompts = textwrap.wrap(prompt, width - 2)
        room = height - 5 - len(prompts)
        visible = rows[-room:]
        for y, row in enumerate(visible, 2):
            highlight = any(s in row for s in ("WARNING", "Attempts remaining", "Last attempt", "Touch", "›"))
            self.screen.addstr(y, 0, row, curses.A_BOLD if highlight else 0)
        self.screen.addnstr(height - 1, 0, "Esc cancels   •   Keep PINs and passwords local", width - 1)
        if prompts:
            y = len(visible) + 3
            if self.attempts:
                self.screen.addnstr(y - 1, 0, self.attempts, width - 1, curses.A_BOLD)
            for line in prompts:
                self.screen.addnstr(y, 0, line, width - 1, curses.A_BOLD)
                y += 1
            if value is not None:
                self.screen.addnstr(y, 0, "> " + value, width - 1)
        self.screen.refresh()

    def note(self, text, **kwargs):
        if "Attempts remaining" in text:
            self.attempts = text
        elif not self.lines or self.lines[-1] != text:
            self.lines.extend(text.splitlines())
        if not self.suspended:
            self.draw()

    def ask(self, prompt, *, secret=False):
        value = ""
        while True:
            self.draw(prompt, "•" * len(value) if secret else value)
            key = self.key()
            if key == "\x1b":
                raise SystemExit("Cancelled.")
            if key == "?" and self.guide and not secret:
                previous = self.lines
                self.lines = self.guide.splitlines()
                self.draw("Press any key to return to review.", None)
                self.key()
                self.lines = previous
                continue
            if key in ("\n", "\r", curses.KEY_ENTER):
                return value
            if key in ("\b", "\x7f", curses.KEY_BACKSPACE):
                value = value[:-1]
            elif isinstance(key, str) and key.isprintable() and len(value) < 64:
                value += key

    def before_guard(self):
        # Sudo always talks directly to the controlling terminal.
        curses.def_prog_mode()
        curses.endwin()
        self.suspended = True

    def after_guard(self):
        curses.reset_prog_mode()
        self.suspended = False
        self.configure_input()
        self.screen.clearok(True)

    def choose(self, args, inventory):
        if not inventory.is_file():
            raise SystemExit("Activate a host with keystone.hardwareKeys configured first.")
        labels = sorted(json.loads(inventory.read_text()))
        if len(labels) < 2:
            raise SystemExit("Register two hardware keys first.")
        fields = ["name", "recovery", "primary"]
        args.name = args.name or getpass.getuser()
        selected = 0
        while True:
            self.lines = ["Each device generates its own permanent key in PIV slot 9C.",
                          "You can swap devices when prompted. No changes yet."]
            for i, (field, caption) in enumerate(zip(fields, ("Publisher", "First device", "Second device"))):
                self.lines.append(("› " if selected == i else "  ") + caption + "  " +
                                  (getattr(args, field) or "[choose a key]"))
            if args.primary and args.primary == args.recovery:
                self.lines.append("Choose a different second device.")
            self.draw("↑ ↓ select   Space changes field   Enter reviews settings", None)
            key = self.key()
            if key == "\x1b":
                raise SystemExit("Cancelled.")
            if key in (curses.KEY_DOWN, "\t", curses.KEY_UP):
                selected = (selected + (-1 if key == curses.KEY_UP else 1)) % 3
            elif key in (" ", curses.KEY_LEFT, curses.KEY_RIGHT):
                field = fields[selected]
                if selected == 0:
                    self.lines = [f"Current publisher: {args.name}"]
                    args.name = self.ask("Publisher name (blank keeps current)") or args.name
                else:
                    current = getattr(args, field)
                    delta = -1 if key == curses.KEY_LEFT else 1
                    index = labels.index(current) + delta if current in labels else 0
                    setattr(args, field, labels[index % len(labels)])
            elif key in ("\n", "\r", curses.KEY_ENTER):
                if args.primary in labels and args.recovery in labels and args.primary != args.recovery:
                    return
                selected = 1 if args.recovery not in labels else 2


def guide(args, ceremony, inventory):
    def run(screen):
        ui = Wizard(screen)
        result = 0
        try:
            ui.choose(args, inventory)
            ceremony(args, ui)
        except (SystemExit, KeyboardInterrupt, Exception) as error:
            if ui.suspended:
                ui.after_guard()
            result = 1
            restored = "Temporary firewall table removed." in ui.lines
            before_isolation = ui.title in ("Choose root identities", "1 / 4   Review and isolate")
            ui.step("Enrollment stopped")
            if restored:
                ui.lines.append("Temporary firewall table removed.")
            # Never render arbitrary exception contents during secret entry.
            reason = str(error) if isinstance(error, SystemExit) else type(error).__name__
            ui.lines.append(reason)
            if before_isolation and reason == "Cancelled." and not restored:
                ui.lines.append("No key changes. Network access unchanged.")
            else:
                ui.lines.append("Check saved files and slot 9C before retrying. Never reset PIV.")
        try:
            ui.draw("Press any key to return.", None)
            ui.key()
        except (curses.error, KeyboardInterrupt, SystemExit):
            # The terminal may close or shrink after the ceremony has finished.
            pass
        return result
    return curses.wrapper(run)
