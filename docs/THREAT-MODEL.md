# Threat model (draft v1)

STRIDE over the data flow in ARCHITECTURE.md. "Done" means implemented and exercised by tests or the
container smoke tests, not independently audited or penetration tested.

## Assets
Activity and presence history; location; camera frames; credentials and CA key; consent records; audit integrity.

## Trust boundaries
Sensors | edge host | LAN | broker | core/DB | API clients | lab.

| # | Threat | Mitigation | State |
|---|---|---|---|
| T1 | Spoofed node | Per-node passwords; topic ACL; core takes node identity from the topic; dedupe per node | Done |
| T2 | Eavesdropping or tampering on MQTT | TLS 1.3 listener, private CA, hostname verification | Done (`compose.secure.yml`); `sim` is plaintext |
| T3 | Malformed or oversized events | Size limits at broker and core; schema; value rules; future timestamps refused; no input stops core; reject and audit | Done |
| T4 | Compromised edge sends identifiers | Core re-applies the allowlist policy | Done |
| T5 | Event or audit flood from a valid node | Dedupe; per-node rate limit; size warning; audit retention | Rate is bounded, total size is not: 50 msg/s sustained still fills a disk, so watch the warning |
| T6 | Malicious adapter/plugin | Runs in the edge process with its privileges | **Open**: review plugins as code |
| T7 | Container escape | Non-root, no capabilities, read-only root, specific devices only | Done in compose |
| T8 | Lab/production mixing | No network, separate volume, no shared code path | Done at container level |
| T9 | Data outlives retention | Per-type retention caps, hourly sweep, secure_delete, WAL truncation, edge erases delivered content | Done; backups not covered |
| T10 | Audit tampering | Hash chain, anchored at the last pruned record | Detects edits and gaps; **not** tail truncation or a full rewrite by someone with DB access |
| T11 | Unauthorised API access | scrypt, atomic per-name and per-address throttling, body size limit, roles, server sessions, SameSite cookie + custom header, Host allowlist, CSP | Done; no MFA |
| T12 | Camera frame exposure | Off by default; operator role; masked before writing | Done |
| T13 | SDR used to transmit or decode | No TX or demodulation code; a test checks only RX calls are made | Done for this code |
| T14 | GPS spoofing | Clock offset recorded | **Open**: no cross-check against NTP |
| T15 | Stolen device | None in software | **Open**: use disk encryption |
| T16 | Supply chain | Images pinned by index digest, Python versions pinned, pip-audit job; model checksum | Partial: no package hashes, no image signing |
| T17 | Re-identification from aggregates | No cross-modal joins on unknown subjects | Policy only |
| T18 | Secrets disclosure from the deploy directory | 0700 directory, gitignored | Files inside are world-readable; keep `ca.key` offline |

## Review history
One security review and one correctness review by separate AI agents (December 2026), 12 findings
each, then a check of those fixes that found 8 more; all fixed with regression tests
(`tests/test_review_*.py`). The last round of fixes was not reviewed again. This is not a human audit.

## Residual risks
Physical access, a malicious administrator, and legal exposure (PRIVACY.md).
