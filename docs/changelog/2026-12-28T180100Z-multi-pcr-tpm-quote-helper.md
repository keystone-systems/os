# 2026-12-28 — Add multi-PCR TPM 2.0 quote receipt & Prometheus textfile helper

- Added `modules/os/scripts/ks-tpm-quote.py` to generate and verify `tpm2_quote` receipts at selectable PCR profiles (`public-7-11`, `essential`, `hardened`) bound to `sha256(nonce || manifest_sha256)` and emit low-cardinality Prometheus textfile gauges (`keystone_trust_quote_verified`, `keystone_trust_quote_timestamp_seconds`) compatible with `keystone-trust-collector` and `ks/services/services/host-trust/`.
- Added unit tests in `tests/module/test-tpm-quote.py`.
