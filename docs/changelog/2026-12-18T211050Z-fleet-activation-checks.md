# Verify the activated generation inside the transient service

Check recursive store signatures before starting activation. Tolerate 15 seconds
of issuer clock lead and reject expired tickets. Verify the prior generation
again inside the service. Compare failed units before and after a switch so
an unrelated existing failure does not obscure the outcome. A boot result
describes staging only.

Local tests cover signed inputs, replay, generation changes and failure sets.
Keep this prototype disabled pending a trusted issuer and disposable-host
tests of SSH, sudo, systemd, cache trust and independent reboot verification.
