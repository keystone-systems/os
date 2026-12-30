# Stabilize secrets TUI terminal handoff

The enrollment wizard uses blocking input and reapplies terminal modes after
sudo. The dashboard restores its keyboard settings and polling interval after
the wizard exits. A closed terminal during the final acknowledgement no longer
produces an uncaught curses traceback.

The disposable root ceremony VM exercises the installed dashboard and wizard
on a pseudo-terminal. Real PIN entry, touch and certificate verification
remain operator steps. Observability and product metrics are not applicable.
