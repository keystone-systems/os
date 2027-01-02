"""Terminal review for the real fleet plan before the hardware signer."""

from collections.abc import Mapping
import curses
import os
import sys
import textwrap


def enabled() -> bool:
    return (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and sys.stderr.isatty()
        and os.environ.get("TERM") not in (None, "", "dumb")
        and not os.environ.get("CI")
        and os.environ.get("KS_UPDATE_TUI") != "0"
    )


def plan_lines(plan: Mapping, regions: Mapping[str, str]) -> list[str]:
    lines = [
        f"ks update  ·  {plan['fleet']} @ {plan['revision'][:12]}",
        "Review storage, backup coverage, and rollback before signing.",
        "",
    ]
    groups = {}
    for target in plan["targets"]:
        region = regions.get(target["name"], "unassigned")
        groups.setdefault(region, []).append(target)
    for region, targets in groups.items():
        lines.append(f"{region}  ·  {len(targets)} host(s)")
        for target in targets:
            lines.append(f"  {target['name']}  ·  {target['mode']}")
            if target.get("closure"):
                lines.append(f"    OS closure: {target['closure']}")
            services = target.get("services")
            if services:
                lines.append(f"    Services: {', '.join(services['components'])}")
                lines.append(f"    Service tree: {services['tree']}")
        lines.append("")
    return lines


def review(plan: Mapping, regions: Mapping[str, str]) -> None:
    """Review without taking over the PIN prompt or approving the plan."""
    lines = plan_lines(plan, regions)

    def show(screen):
        offset = 0
        while True:
            height, width = screen.getmaxyx()
            if height < 5 or width < 24:
                return
            wrapped = [
                fragment
                for line in lines
                for fragment in (textwrap.wrap(line, width - 1, drop_whitespace=False) or [""])
            ]
            page = height - 2
            offset = min(offset, max(0, len(wrapped) - page))
            screen.erase()
            for row, line in enumerate(wrapped[offset:offset + page]):
                screen.addstr(row, 0, line)
            screen.addnstr(height - 1, 0, "Enter sign · ↑↓ scroll · q cancel", width - 1)
            screen.refresh()
            key = screen.getch()
            if key in (ord("q"), 27):
                raise KeyboardInterrupt
            if key in (10, 13, curses.KEY_ENTER):
                return
            if key in (curses.KEY_UP, curses.KEY_PPAGE):
                offset = max(0, offset - (page if key == curses.KEY_PPAGE else 1))
            if key in (curses.KEY_DOWN, curses.KEY_NPAGE):
                offset += page if key == curses.KEY_NPAGE else 1

    try:
        curses.wrapper(show)
    except curses.error:
        # The existing signer prints the plan in terminals without curses support.
        return
