Test the installed socket under contention on its root-owned transaction
lock. Concurrent prepare, probe and apply must leave pending state intact.
After release the original request must still verify and apply.
Separate authentication and deployment SSH signature namespaces. Collect
failed per-connection units so a rejected request cannot leave stale failures.
