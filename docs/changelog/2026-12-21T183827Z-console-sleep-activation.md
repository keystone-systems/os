# Keep console sleep from waiting for an occupied VT

Open /dev/tty1 as a file on stdin so setterm can issue its TIOCLINUX ioctl
without acquiring the login session's controlling terminal. Keep tty output
for blanking and powerdown sequences and bound startup to ten seconds.
An already stalled activation still needs its old console job stopped once.

The OS evaluation check passed. A systemd user unit ran setterm against an
occupied pseudo-terminal, emitted both sequences and preserved the original
foreground process group. The pseudo-terminal lacks the Linux VT power ioctl.
Physical monitor sleep and a live fleet switch remain unverified.
