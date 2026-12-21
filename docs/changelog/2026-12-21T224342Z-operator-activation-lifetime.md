Run signed operator activation in the existing transient fleet worker so a
socket restart or timeout cannot interrupt the switch or its postconditions.
Both boot and switch VM tests check for the worker journal and target state.
