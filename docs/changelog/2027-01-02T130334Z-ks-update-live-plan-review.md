# Review the real fleet plan in the terminal

Interactive signed updates display a scrollable review grouped by region.
The screen uses the actual plan passed to the existing YubiKey signer.
It shows the selected revision, host modes, OS closures and service tree.
Enter opens the normal hardware approval prompt. Escape or q cancels.
Verbose, noninteractive and unsupported terminal sessions use the existing
text output. Set `KS_UPDATE_TUI=0` to opt out.

Validated cancellation and continuation in a 48-column pseudo-terminal
and ran the CLI unit suite. Hardware approval remains in the existing
handoff. This change wires the approval review; build and apply retain
the existing progress and receipt output.
