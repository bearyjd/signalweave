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

A successful run writes only `phone.json`. The drill exits unsuccessfully if
another administrator can access the reports, a future timestamp allows a partial
import, or original report times change. After reconnect the owner sees three new
reports and a travel warning. A retry after a lost receipt and server restart must
count all three as duplicates. The drill checks the 72-hour expiry boundary, restores
a closed temporary database snapshot after expiry and confirms that opening the
journal prunes the old reports before display. Replaying the handoff must leave zero
entries. The result omits random credentials, request IDs and the original handoff.

This tests [private journal](PRIVATE-JOURNEYS.md) behavior with a simulated clock
and a synthetic writer. A snapshot restored **before** expiry may still restore
recent entries. Real Android pairing, permissions, secure transport, background
sync, location fallback, power loss and field behavior remain unverified. No real
media, device addresses or coordinates are involved.
