# Default the root publisher to the fleet administrator

The OS records the configured administrator username for offline enrollment.
Both interfaces use it unless the operator supplies a name. The wizard keeps
the login fallback on older systems. The VM enrolls as a different operator
and verifies the resulting certificate subject and line-mode re-entry.

The wizard shows a single selection cursor, explains confirmation and
cancellation, and moves offline guide paths behind the help key. Preview
screens use simulated keys. No hardware enrollment or trust changes occur
during validation.

Observability: N/A. Product metrics: N/A.
