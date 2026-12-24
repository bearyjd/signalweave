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
| T6 | Malicious adapter/plugin | Built-in adapters run in the edge process. Third-party adapters run as `type = "isolated"` (ADR-0011): own process, Landlock file allow-list, no `socket()` at all, only connected pairs, signals only to itself or its own process group (Landlock signal scope, ABI 6, required by default, so a kernel below ABI 6 refuses the plugin unless `require` is shortened, which leaves the supervisor open to SIGSTOP and SIGKILL), no socket files such as the systemd user bus), resource limits, sampled CPU limit over the whole process tree, empty environment; the reply queue is bounded (a plugin that writes faster than the supervisor polls is killed); the supervisor's launch directory is not readable; an optional `plugin.toml` is checked against the grants and changes none; every event it returns is checked against schema, sensor/node id and declared types, then the privacy filter; fails closed if a layer is missing | **Partly open**: experimental, one kernel and rootless podman on amd64 tested; **not available on stock Raspberry Pi OS with the default backend (kernel has no Landlock, measured); ADR-0014's container backend is experimental, tested on amd64 podman only, and a plugin there runs under whatever limits podman enforces (see `container_limits`)**; plugins that need a local daemon (syslog, D-Bus, BlueZ) do not work; CPU limit is sampled, per plugin, and misses up to 5 s per restart (PLUGIN-SDK.md); no limit on process count; the manifest is not a signature; a plugin can still read what its `read_paths` and `devices` allow and report false readings; built-in adapters are unconfined; Linux only. Review plugin code first |
| T7 | Container escape | Non-root, no capabilities, read-only root, specific devices only | Done in compose |
| T8 | Lab/production mixing | No network, separate volume, no shared code path | Done at container level |
| T9 | Data outlives retention | Per-type retention caps, hourly sweep, secure_delete, WAL truncation, edge erases delivered content | Done; backups not covered. **Open**: a damaged spool that an edge sets aside keeps readable events with no time limit until a person deletes it (mode 0600, at most ten; PRIVACY.md, Limits) |
| T10 | Audit tampering | Hash chain, anchored at the last pruned record | Detects edits and gaps; **not** tail truncation or a full rewrite by someone with DB access |
| T11 | Unauthorised API access | scrypt, atomic per-name and per-address throttling, body size limit, roles, server sessions, SameSite cookie + custom header, Host allowlist, CSP | Done; no MFA |
| T12 | Camera frame exposure | Off by default; operator role; masked before writing | Done |
| T13 | SDR used to transmit or decode | No TX or demodulation code; a test checks only RX calls are made | Done for this code |
| T14 | GPS spoofing | Clock offset recorded | **Open**: no cross-check against NTP |
| T15 | Stolen device | None in software | **Open**: use disk encryption. A node holds what it has not delivered, and any damaged spool that was set aside |
| T16 | Supply chain | Images pinned by index digest, Python versions pinned, pip-audit job; model checksum | Partial: no package hashes, no image signing |
| T17 | Re-identification from aggregates | No cross-modal joins on unknown subjects | Policy only |
| T18 | Secrets disclosure from the deploy directory | 0700 directory, gitignored | Files inside are world-readable; keep `ca.key` offline |
| T19 | Forged or replayed settings command, or a hijacked admin turning collection on | Admin role only and audited; HMAC per node; node-side check of node, expiry, sequence; closed vocabulary (switch existing adapters, replace zones; no new adapters or sources, masks and profile untouched); off unless the node has its key | A hijacked admin session can still switch provisioned sensors on or off; core holds every node's key, so a compromised core can sign commands; a stolen node password can publish a false "applied" answer for its own node. On a node with prepared choices it can do more: T23 |
| T20 | A node's valid credentials used to disturb another node | Per-node topic ACL (a node publishes and reads only its own topics, checked from outside the server's network by tests/two_host/identity-and-acl.sh); the broker sets client id = username, so no one can take over another node's session (tests/compose_secure_smoke.sh holds a node connected, then connects another valid account with its client id) | An account holds one session, so a stolen password still lets its holder disconnect that one node by connecting as it (the thief can already publish as that node); revoke it |
| T21 | One node id used by two installs, by mistake or on purpose | Per-install random number in simulator and supervisor event ids, so neither edge's events replace the other's; core flags reports that alternate between two numbers (`node.conflict`, dashboard); the edge reports repeated session takeovers (ADR-0016, tests/test_duplicate_nodes.py) | **Detection only**: nothing is refused. Real sensors' streams still merge under one node; a thief can send any number, or none; a cloned disk shares the number; the takeover reason from the broker has not been checked against a running one |
| T22 | The address for alerts used to reach other systems, or messages read on the way | Admin only, audited; private ranges only, checked at each attempt and connected to as checked; no redirects or proxies; the server's own services refused; TLS verified by name; 10 s limit; a new address does not get the old token (ADR-0028) | An admin can make core send a POST to any host of the site, and learns whether it answers. Over `http` the message and token are readable. A private address can still lead off site through a VPN |
| T23 | A stolen admin session, or a hole in the API, starts a sensor that was prepared but never ran, or swaps a real one for a simulated one (ADR-0031, experimental) | Only on a node whose installer offered choices and gave it the command key; commands carry names only and which of them are real, checked by one function in API, core and node, and the node refuses what is not so; the account's password again for a real sensor, with the login's limit; every readable mask of all choices applies to each, and one bad block ends the offer for its sensor; commands are carried out in order, but an "off" goes past all that waits, so a session cannot hold it back with other commands; off stays off; "Sign out everywhere"; every push audited; what was chosen shows on the dashboard | A session is enough for a simulated or absent sensor in place of a real one. **A hole that queues commands, or a compromised core, is not asked for the password.** Someone who knows the password can start whatever was offered. A mask in an option that cannot be read is not applied to the installed camera (the log warns). A stolen node password can report false choices for its own node |

## Review history
One security review and one correctness review by separate AI agents (December 2026), 12 findings
each, then a check of those fixes that found 8 more; all fixed with regression tests
(`tests/test_review_*.py`). The last round of fixes was not reviewed again. This is not a human audit.

## Residual risks
Physical access, a malicious administrator, and legal exposure (PRIVACY.md).
