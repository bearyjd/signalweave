# Tactical evidence rehearsal (M4)

Run offline with project dependencies installed and choose a new output directory.

```sh
.venv/bin/python scripts/tactical_evidence.py --out /tmp/tactical-evidence
.venv/bin/python scripts/tactical_evidence.py --verify /tmp/tactical-evidence
```

The [synthetic journey](JOURNEY-REPLAY.md) supplies two owner marks, a GPS outage
and ten-second GPS observations. Each mark requests five minutes before and ten
minutes after its timestamp. The temporary SQLite store models availability using
only sample times. Overlapping incidents share slots through separate references.
A third simulated phone mark arrives after its entire window has rolled out of the
five-minute prebuffer. Even slots retained for another incident remain unavailable
to that late mark in this drill.

Read `timeline.txt` and `evidence.json` for source availability, coverage gaps,
rollback after an uncommitted close, a simulated quota failure, retry, hold owner,
review date, 72-hour expiry and final release. Exported fixture summaries retain
the pre-expiry results for inspection after the temporary database is removed.
Verification reruns the frozen drill and compares every file including the SHA-256
manifest. This tests reproducibility and file consistency, without authenticating
an observation. Verify with the same version of the checkout.

## Restoring an older snapshot

The drill backs up SQLite while the first incident is held. The simulated primary
survives and supplies a complete, current list of holds independently of the
snapshot. Recovery reconciles that list and applies expiry in a private in-memory
copy before writing a new database. Missing decisions or a held incident absent
from the snapshot block recovery. An explicitly empty list means all holds ended.

At the review deadline the first incident still has 86 samples. Only an explicit
release ends its hold. Restoring the same snapshot one second after release leaves
zero incidents, claims or sample slots. After reopening the database, replaying
all three original reports with their old receipt times must still leave it empty.
The drill checks age against the simulated recovery clock.

The source snapshot remains unchanged until the drill closes it. This assumes
a trusted current hold list. It does not recover that list after total loss,
authenticate it, erase stored backups or enforce a deployed backup lifetime.

No media, physical power cut, real disk exhaustion, encrypted segment storage or
operational hold controls are exercised. These remain field and implementation
requirements under [North Star §9](NORTH-STAR.md#9-evidence-privacy-and-recovery).
