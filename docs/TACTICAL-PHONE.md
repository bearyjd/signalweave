# M5 synthetic phone report handoff

Run from the checkout with the API and development extras installed. Choose a fresh
output directory. No network, running server, installed journal or phone is required.

```sh
.venv/bin/python scripts/tactical_phone.py --out /tmp/sw-phone-rehearsal
.venv/bin/python -m pytest -q tests/test_tactical_phone.py tests/test_private_journey_api.py
```

The drill uses separate temporary SQLite journals for the offline writer and the
owner. The writer commits two marks and one phone travel warning, reopening the
journal between reports. It exports them with the existing handoff command.
FastAPI's in-process client then exercises the real private journey endpoints.

A successful run writes only `phone.json`. It excludes credentials, report IDs
and handoff contents. A different administrator cannot read or submit reports.
A batch with a future timestamp must leave the journal unchanged.

## Interrupted reconnect

The writer reloads the original transfer file and a temporary SQLite receipt
table. The in-process server reopens the journal between attempts. The simulated
phone keeps an entire request pending if the receipt is incomplete or includes
expired rows. Aggregate counts alone cannot tell it which individual rows expired.

| Attempt | Required server outcome | Pending on phone |
| --- | --- | --- |
| Latest mark and warning arrive in reverse order, receipt lost | Both stored | 3 |
| Oldest mark plus a conflicting copy of the warning | Reject both and preserve the prior state | 3 |
| Oldest mark and original warning | One save and one duplicate | 1 |
| Latest mark retried after restart | One duplicate | 0 |
| Full original handoff delivered again | Three duplicates | 0 |

The final entries, original timestamps, review reasons, urgency and rule must
match a separate journal that received all reports in order. The drill checks
the 72-hour expiry boundary, restores a closed temporary database snapshot after
expiry and confirms that opening the journal prunes old reports before display.
Replaying the handoff must leave zero entries.

## Multi-page recovery

A separate temporary owner journal receives 64 marks and a final phone warning.
The command exports two files. Sending all 65 rows together must fail without
changing the journal. After the first page commits, the simulated phone loses
the receipt. Reopening both sides must still show 65 pending reports. Retrying
the first page acknowledges 64 duplicates. Only the final warning remains
pending, and delivering it must produce one travel review reason. The drill
checks all original report times and actions and exports only aggregate results
in the `multi_page` section of `phone.json`.

Each simulated transfer uses a separate receipt table and a frozen source
journal. Before applying receipts, the drill compares every page with the
original ordered rows. A missing first, middle or last page or a substituted
row fails the drill. A live writer would need a consistent export snapshot.

The receipt table models a single synthetic transfer with synchronous responses.
It does not implement background retries, receipt authentication, process kills
during writes or a production phone queue.

This tests [private journal](PRIVATE-JOURNEYS.md) behavior with a simulated clock
and a synthetic writer. A snapshot restored **before** expiry may still restore
recent entries. Real Android pairing, permissions, secure transport, background
sync, location fallback, power loss and field behavior remain unverified. No real
media, device addresses or coordinates are involved.
