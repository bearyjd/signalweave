# Privacy Impact Assessment (draft v1)

The optional [private journey journal](PRIVATE-JOURNEYS.md) uses a separate owner database.
Its plaintext transfer files require trusted storage and separate deletion.

Not legal advice. **LEGAL-VERIFY** items need a qualified attorney in the deployment jurisdiction
before the capability is enabled.

## Data inventory

| Data | Purpose | Class | Retention | Notes |
|---|---|---|---|---|
| Vehicle/person/animal events (zone, random per-visit track id, category, colour, direction, dwell) | Activity statistics | sensitive | 90d | No plates, faces or embeddings are computed. |
| Crossings of a line: which line, which way, when, and whether a person, a vehicle or an animal (only on a camera for which someone drew a line, experimental, ADR-0038) | Counts in and out | sensitive | 90d; refused once the consent for the camera has ended; removed by Forget for a time, a camera or the name of the line | It carries no track number and always the same confidence. Its time still links it to a visit where few people pass. A crossing into or out of a masked place is not told; with made-up boxes a reflection beside such a place, or a box that shows one side of somebody at the edge, can give a false one (8 of 400 scenes, and at one place 2 of 300, ADR-0038). Viewers are not told whether a Forget took crossings alone: the visits of that time read "not known" to them. |
| Latest camera frame (optional) | Operator preview | sensitive | overwritten continuously | Masked before writing. People outside masks are visible. |
| Band power, occupancy; coarse spectrum | RF environment | public | 90d; 7d | IQ samples never leave the adapter. |
| Sweep readings: the level of each band of the sweep setting, every few seconds while it runs (experimental, ADR-0047) | Searching one's own car and belongings for a transmitter | sensitive: it says that somebody is searching, and the level of a mobile band can show that phones are near | 7d | No identifier or content. Operators and admins only. The dashboard keeps the quiet reading and the peaks in the open page only. The radio's usual readings go on, so they show no gap. Left out of the metrics. Any admin of the server can start it on a radio with a fixed gain; `scan = false` on the node takes that away. |
| GPS fix, clock offset | Location and time quality | sensitive | 90d | Exact coordinates only if they were asked for (`position = true`), or if the GPS was set up by an older version or by hand, without that setting. Viewers do not see them. |
| Whether the node moves (only with `motion = true` on its GPS, off by default, experimental, ADR-0046) | Other radio settings on the road; readings from there kept apart | sensitive: it says when somebody travelled | as the GPS events and radio readings it is in | No position or speed is sent for it. Viewers are not told it in event lists, but they can infer it: from the band names of the `mobile` settings, and from how often radio readings arrive. |
| Enrolled device presence (label, home/away) | Household presence | sensitive | 7d, erased on withdrawal | Only enrolled devices; consent recorded. Your own equipment (`--own-equipment`: router, printer, server) is recognised and never reported. |
| Enrollment file (label, keyed hash, consent note, own-equipment mark) | Matching | sensitive | until withdrawn | The hash key sits in the same file: anyone who can read it can test guesses. |
| Bounded selector-to-person/vehicle association (experimental, ADR-0058) | Review-window same-person or same-vehicle estimate with lineage, evidence, gaps and alternatives | sensitive | derived from accepted events; scoped to its review window; no separate persistent store | Associations reference original observations and assign no persistent ID; no identity graph. Lab identifier events support MAC+IMSI association; production without raw identifiers reports selector evidence unavailable unless an approved minimized projection exists. |
| Detection sidecar (optional, beside the preview frame): boxes of the latest detections with a class, and coarse start/stop/stand-still counts on a 16x12 grid (experimental) | Zone editor overlay and suggested zones | sensitive | overwritten with each frame, removed when the camera closes; counts only in the adapter's memory, 72 h | Operators only, through the guarded preview route; boxes touching a mask or a masked zone are left out, and cells they touch count nothing; a camera not told which zones are masked (isolated) writes no box and no count; no id, image or path (ADR-0021). |
| Checksums of the last 64 different pictures of a camera, one looked at a second (optional, `view_checks = ["frozen"]`, off by default, experimental) | Notice that a camera keeps sending the same picture | operational | in the camera process's memory only; gone when the camera is switched off or the node stops | Made with masks and masked zones blacked out, so nothing that happens there changes the answer. No picture is kept for it. Never sent, logged or written: the node reports only the fault `PictureFrozen` (ADR-0032). |
| A coarse outline of what a camera sees: how strong the edges are in each of 160x90 cells, averaged over ten minutes; the same being summed for the present minute; the mean brightness (optional, `view_checks` with `"blocked"` or `"moved"`, off by default, experimental) | Notice that a camera was covered or moved | sensitive | in the camera process's memory only; gone when the camera is switched off or the node stops, and learned again after that | It is no picture, but it would show where a house, a door or a parked car stands. A person or a plate that passes fades in it, and at 160x90 none could be recognised. Masks and masked zones, with a border, are not in it. Never sent, logged or written (ADR-0035). |
| What a camera says of its view: a word (blocked, moved, too dark and so on) and how long it has been so | Notes beside the counts, advisories | sensitive | 90d; refused once the consent for the camera has ended; removed by Forget for a time or a camera, not by Forget for a zone, which it does not name | No picture, score, shift or brightness. But the end of "too dark" is when a light was switched on: the events are for operators; a viewer, and a token without single events, reads the notes by whole hours, a viewer only of cameras that show them a zone. |
| Sensor description and property-zone outlines (adapter name, version, zone polygons, lines, a hash of the detector or radio settings) | Dashboard map and adapter list | operational | 7d, operators only | Privacy masks are never reported. The hash holds no setting (experimental). |
| Settings commands (which adapters were switched, zone names, who sent them, result) | Accountability and delivery | operational | 90d; also in the audit log | Admin only to send; operators can read them. Carry no sensor data. |
| Weather, sensor health | Context, reliability | public/operational | 90d (faults 730d) | |
| Damaged spool set aside on a node (the undelivered events in it, of any kind) | Only copy of undelivered readings | sensitive | **30 days** from when the node set it aside, by the time the node can vouch for (see Limits) | At most ten files, mode 0600, on the node only; see Limits (ADR-0025). The node deletes it, or a person before that. |
| Audit log | Accountability | operational | 365d (configurable, at least 30d) | Reasons, known field names, user names, client IPs; no sensor values. Sender-chosen ids are stored hashed. |
| Saved alert rules (event type, zone name, weekdays, hours, cooldown) and quiet hours | Banners in the open dashboard | operational | until deleted; changes also in the audit log | No free text. What matched is not stored: banners and the alert history are computed from the events on each request (ADR-0027). |
| Camera list (node and sensor name, since when it is expected, what it can detect, its present zones and lines by name with a short hash of each shape, first and last day of its earliest vehicle events) | Say whether a count is complete, also after a camera died | operational | does not expire | Never a shape. Outlives the events; "Delete" and "Forget" do not remove it. A removed camera stays on it. |
| Changes of a camera's setup (zone and line names, shape hash, detector, hash of its settings, software version, when) | Say when counts before and after cannot be compared | audit | as the audit log (365d) | Operators and admins only. Shows on which day a zone was no longer reported, which can be the day it was masked. |
| Where alerts are sent: address, token, format, chosen rules; per rule when it was last sent (one time, overwritten) and hashes of the problems told; the last result | Sending alerts (ADR-0028) | sensitive (the path and the token are secrets) | until the address is removed; a rule's part goes with the rule | Off by default. Not shown again, not audited; in backups. No copy of a message is kept. |
| Alerts by mail: mail server, port, security, user name and password, sender and up to 10 recipient addresses, chosen rules; per rule when it was last mailed and hashes of the problems told; the last result, with how many recipients were refused | Mailing alerts (ADR-0044) | sensitive (the password is a secret; the addresses are personal data) | until an admin removes the mail server | Off by default, experimental. The password is stored as given and never shown again; the user name and the addresses are shown to admins only. None of them is put in the audit log (it has the server, port and number of recipients) or in the server's log. In the database and its backups. No copy of a mail is kept here; the mail server and the mailboxes keep their own. |
| Which sensors have lost zone reports (node, sensor, an arrival number) | So that a late report cannot bring a masked zone back to viewers | operational | kept, also after the sensor's events are deleted | At most 1000 sensors. Not shown anywhere. No sensor data, no zone names. |
| When something not registered was on a node's network, and how many at once (off unless set; experimental, ADR-0048) | Noticing unknown devices, and where the node was | sensitive | as standard data (90d) | No address or hash of any such device; nothing links two times to one device. Operators, admins and access tokens with the operator's view and single events. In history, export and handover; never sent out by alerts or mail. The times can show when visitors came. A device whose consent was withdrawn counts from then on like any unregistered one. |
| When the last walk test of each real camera started (node and sensor id, time) | Setup checklist | operational | the latest 64 cameras, no age limit | Nothing about what was seen: the result of a test is dropped after a day. |
| The choices prepared for a sensor (name, type, which is in use) | Choosing one in the dashboard (ADR-0031) | operational | as sensor descriptions | Operators and admins only. No address, path, mask, band or position. The chosen name is also in the audit log and in `remote.json` on the node. |
| Versions of a node's software (checksums) and how the last switch ended | Changing the version in the dashboard (ADR-0037, only nodes installed with `--remote-updates`) | operational | as sensor descriptions | Operators, admins, and an API token with an operator's view and single events. No path, address or name. A switch and who asked for it are in the audit log. |
| What the helper on the server says of it: versions, how the last request ended, how many backups there are, and the last request of an admin | Backup and update from the dashboard (ADR-0043, only with the helper installed with `--updates`) | operational | one of each, overwritten | Admins only. No path and no name; who asked is in the audit log. The backups themselves hold all personal data: at most 8 on the server's disk, and nobody but you deletes them. A deletion does not reach them. |
| Count checks (ADR-0030): node, sensor, zone (or line and way), kind, start, end, who tapped, and the totals: passes, hits, misses, false counts | Say how many the camera counted | operational | as standard data (90d), at most 200; gone with "Delete" or "Forget" of that time | Admins and operators only. The single taps are times at which somebody passed: they are deleted once the result is worked out, at the latest a day after the start (while core is stopped: at its next start). Snapshots leave them out. |
| Accounts and sessions | Access control | sensitive | sessions 12 h | scrypt password hashes. |
| Second step at sign-in (ADR-0034): the key of the app, hashes of the recovery codes, since when, the last 20 used codes as numbers of half minutes, times of wrong codes, who must have one | Access control | sensitive (the key is a secret) | until it is turned off; times of wrong codes a day, a set-up that was not finished 10 minutes, both deleted by the API within about an hour more | Off until somebody turns it on. The key and the codes are shown once and are in no log. The audit log has who turned it on or off, and for a wrong code the account and the address, at most 20 a day for each account; for a right password without a code the same, once a day for each address and at most 5 of them, and those addresses are also kept 3 days more beside the accounts, for that limit. Nothing about the phone is known or stored. In backups. |
| Which accounts see only some places, and which: node, sensor, zone or line (ADR-0041) | Access control | sensitive | until the limit or the account is removed | Admins only: the dashboard shows them under Admin, and names these accounts in the editor of zones. Changes are in the audit log, with who made them. A copy of the accounts has them. |
| API tokens (ADR-0033): name, what it may read, who made it, when it ends, when and from which address it was last used, SHA-256 of the secret, and for a token limited to places the names of those zones and lines | Read access for a tool of the site | sensitive | until 30 days after its end; the secret's hash goes when it is revoked; the addresses seen on a day, for the limit of the audit records, 3 days more. Deleted by the API while it runs, within about an hour | Admins only. Off until one is made. A token can be limited to zones and lines (experimental). The secret is shown once. The audit log keeps the address of a tool, at most 5 a day for each token and kind of record. A token with single events copies out what its view shows: what the tool keeps is not under the retention of this server. Copies leave tokens out. The accounts file also keeps the addresses that used the fixed metrics token on a day, at most 5, for 3 days more, and the audit log gets them as `metrics.used` (experimental). |

## Enforced in code (tested)
- Allowlist of event types, metadata keys and value shapes (no free text); identifier-shaped values blocked, at edge and core.
- Camera masks applied to pixels before detection and preview; events in masked zones are dropped at the
  edge and only counted, so no record says when masked activity happened.
- The privacy card says so when a preview file is configured: it then does not claim that faces are not stored.
- The edge erases an event's content once core confirms it, except in a damaged spool that was set aside, which is deleted after 30 days (see Limits);
  the preview file is removed when the camera closes.
- Track ids are random per visit: a returning vehicle is not recognised.
- Presence discards unknown addresses immediately; with `report_unrecognized` only how many there were is kept (ADR-0048). Withdrawal applies on the next poll, and core then
  deletes that person's stored presence history (backups excepted). Core keeps the label and the time
  of withdrawal so that a late copy of older data cannot bring it back, also when an admin deletes that
  time; the retention sweep removes them.
- Core caps retention per event type, so a node cannot ask for data to be kept longer.
- Presence history and current presence are shown to operators and admins only, not viewers.
  (Home Assistant, if enabled, receives current presence. When that presence is deleted, core removes it from the
  broker at its next publish, about a minute later, and keeps the label until the broker has confirmed that.)
- The event history (any role) follows the same rules: a viewer's list, counts and filter choices leave out the event
  types only operators may see, and coordinates; asking for one by name answers as for a type that does not exist. The
  mark that continues a list is encrypted, because a plain position would tell how many hidden events lie between.
- Everything a viewer reads is made without what a camera saw in a zone that it may be masking now, also from before the
  mask: the event lists, their totals and filter choices, the summary, the digest, the learning progress, the counts of
  real and simulated events, the drift note, "last seen" and the 24-hour strip. No total holds these events, because the
  difference to the shown ones would tell of them; so a viewer's figures can be lower than an operator's. Asking for such
  a zone by name answers as for one that does not exist. A viewer's answers say `limited`, always and with no count, because
  "something is hidden here" would itself say when there was activity. Which zones may be shown is decided as for the saved
  alerts (next item), at each request. A list that is open while that changes has to be loaded again.
- An account can be limited to some zones and lines (ADR-0041, experimental). It is told only of what was seen in those, and of the
  gaps of their cameras: no radio, weather, position, health or presence, and no name of anything else. Its saved alerts
  (experimental) are made of the same alone. Alerts that are sent are not limited by account. It never says whether there is more. The same holds for every total,
  comparison and file that it gets: they are counted from that alone.
  This is a limit of what the server answers, not of what somebody can conclude: whoever enters the yard came through the gate.
- A camera that has been off for over 7 days has no valid report of its zones, so a viewer sees none of its earlier events
  in zones. The server cannot tell it from a camera that was masked and has not said so yet. They come back when it reports
  its zones again; operators see them all the time.
- Alerts that are sent (ADR-0028) hold what a viewer may see: type, zone, count, time. No node, sensor, track or device. They go only to an
  address on the site's own network that an admin set. **A message that has left cannot be deleted, masked or withdrawn from here.** What the
  receiver does with it, such as phone push through its maker's service, is up to the receiver.
- Alerts by mail (ADR-0044, experimental) hold the same, as text. Core hands them to a mail server on the site's own network.
  **Where that server passes them on is its own setting:** with a recipient outside the site, the alerts leave the site, and
  SignalWeave cannot see or prevent it. A mail names no recipient, so none learns of another from it.
- Saved alerts (ADR-0027) keep no record of a match, so an alert is gone with its event. A viewer is not told of a rule, a
  match or a count about an event type only operators may see, nor about a zone that no camera reports now (it may have
  been masked). The server is never told which zones are masked. It learns that a zone is gone from what the camera says
  about itself at every start and once an hour, so a mask hides the zone's rule and matches as soon as the edge that was
  restarted with it has reached the server. An edge older than this release may take up to an hour more, and a node that
  never comes back keeps the zones it last reported for 7 days (or as long as short-term data is kept, if that is less).
  A sensor without zones of its own, such as a door contact, shows its zone for up to that long after its last event
  there.
  This is decided for each camera: another sensor that uses the same zone name keeps the name visible, but shows nothing of
  what this camera saw there. In doubt the zone is hidden. Only the order in which the reports reached the server counts,
  not the node's clock: after a report without the zone, it stays hidden until the reports have named it for 2 hours, so
  that an older report that arrives late cannot bring it back. A zone that is new, renamed or no longer masked therefore
  appears to viewers after about 2 hours. After zone reports of a camera were deleted or have expired, all its zones wait
  as long, counted from the last report that is gone, also if nothing of the camera is left. Nothing of a forgotten node's zones is shown. In saved alerts, operators see the zones
  of the newest report by the node's clock. Their map marks the zones as not certain while the reports contradict each
  other.
- A viewer's list of system problems that are over is read from the sensors' health reports only. The node's status
  reports are for operators, and the end of a silence would tell when one came. So a viewer reads that no sensor of a node
  was reporting, where an operator reads whether the node itself was silent. For a problem that stands and is about a node or
  the server, a viewer is not told since when (`first_seen` is null in the list, `first` in the alert history, and a banner
  about nothing else has no `latest`): that is the time of the last status report. That a node is silent is still told, so
  a viewer who keeps watching sees when it is put on the list.
- Automatic hourly retention sweep with `secure_delete`; export and deletion by time range (admin, audited).
- An export (JSON lines or CSV, of all events or of a filtered selection) writes two audit records:
  `data.export_started` before the first event leaves, and `data.exported` at its end with the number of rows and
  `complete` (false if it broke or the receiver went away; the count is then what was read for it, at most one batch
  more than what arrived). If a deletion or the retention sweep takes events that the export had yet to read, the answer
  breaks off and `complete` is false: export again. The export holds no lock and no read open, so it never delays a deletion.
- A handover bundle (ADR-0050, admin) holds all events of its period, the audit records about data and sensors (no sign-ins, account names
  or addresses), and files somebody added by hand. It writes
  `data.handover` in the audit log: who, the period, the number of events and of added files, and the checksum of the manifest; no file
  names. It is built in a private folder beside the database that is removed when it was sent; one that a killed process left is removed when
  the API starts, before the next bundle, and by every retention sweep and deletion. What has left is outside retention and
  deletion.
- Core keeps a list of the site's cameras that does not expire (ADR-0029): node and sensor names, since when each is expected, its software version, a hash of its detector settings and
  its zones' names, each with a short hash of its shape. The audit log records each change of these for as long as it is kept. No shape, picture, event or time of
  activity is in either. A zone that is no longer reported is called that, never "masked".
- What was watched is worked out for each answer and not stored. A viewer is told when a camera was not watching, but no time of receipt, no loss, no
  change of a zone, nothing about a forgotten node and no cause that is for operators; that something is withheld there reads "not certain". Every viewer reads
  the same sentence about zones, whether or not one is masked.
- The rows an export can begin with hold names of nodes, sensors and zones, and times of gaps: no events. The audit record counts the events only.
- A report (`GET /api/report`, every signed-in account) holds totals by day or week, for the site and each zone: no sensor, track or
  time of an event, and no node, except in the column `node_losses`: for an operator or admin (also an API token with such a
  view) it names the nodes that lost events or whose store was damaged, with the number of lost events. A viewer's holds no zone that is masked and says `limited` whether or not one is. Nothing of it is kept on the server but the audit record
  `data.report` (who, which days of which time zone, by day or week, real or simulated). **A saved file cannot be taken back:** it outlives the retention, a deletion and a
  zone that is masked later. Delete old files yourself.
- An alert that is sent says in one word whether the time since a given moment was watched, as a viewer is told. Home Assistant gets one word
  for the day, made from all real cameras, like the count beside it.
- A filter typed for an export or for Forget is recorded only if it is a name of this install (an event type of the schema, a
  node or sensor with stored events, a zone that a camera reported or that an event of the range is in). Anything else is
  recorded as `true`, because the box takes any text and an audit record outlives every deletion.
- A day of the site never includes an event of another date. Where the clocks went back over midnight (St. John's until 2011),
  no single range is exactly the day: the hour in which both dates occur then belongs to neither day in the history, an
  export or a deletion, and is reached with a range over both days, or with `since` and `until`.
- The browser's address bar holds the day and filters of the history. Signing out clears it, and entries of an earlier
  sign-in are not followed; the browser's own history list may still name them, as for any site.
- Settings pushed from the dashboard are limited to switching adapters the node already has, replacing
  the zones and lines of cameras and, on a node where someone prepared choices (`--offer`, experimental, ADR-0031), naming one of them; a radio with a fixed gain also offers a scan for each
  region without anything prepared, unless its block says `scan = false` (experimental, ADR-0047). The names and types of
  the choices are reported, never their settings. Each choice of a camera has the masks of all of them. Starting a real
  sensor this way needs the admin's password again. On a node installed with `--remote-updates` (experimental, ADR-0037) a command can also
  start another version that a person has put there, with the password too; the versions are named by a checksum, and nothing is downloaded. The node checks each command (key, node, expiry, order) and refuses the rest; masks,
  `masked_zones`, the profile and retention cannot be changed this way, and a zone cannot reuse a masked name.
- Local only: no telemetry or cloud calls; the dashboard loads nothing external.

## Journey and clothing review (ADR-0052)

The experimental person detector adds coarse upper and lower clothing labels to eligible events.
They share the event's access, deletion and retention policy. Repeated colors and time filters
can reveal patterns of presence. The export audit can include the selected color names.
Enrolled episode counts use retained observations only and are recomputed on read.
The journey demonstration is synthetic. The current radio software only receives.
The planned administrator-controlled transmitter is subject to [§8](NORTH-STAR.md).

## Derived rows
The only stored total is rain per 15 minutes (`rollup_weather`: time, number of observations, number with rain; no
node, sensor or zone; ADR-0015). Database triggers subtract from it in the same transaction that deletes a source
event, by retention or by request, and remove the row with its last one, so it lives no longer than the events it
was computed from. It is not exported: the events are.

## Limits
- **A damaged spool on a node is kept for 30 days** (`<spool>.damaged-<n>`, with its `-wal` and `-shm`, mode 0600, at most
  ten; ADR-0025), because it may be the only copy of undelivered readings. It can hold any event of that node, with presence,
  location and camera events, also ones that core confirmed afterwards. Until the node deletes it, retention, deletion,
  forgetting a node and withdrawal of consent do not reach it. The dashboard says that there is one (`spool_damaged`, for
  7 days); a person can delete it on the node at once, and should when a consent is withdrawn.
  **The 30 days are usually longer on the calendar.** They are the time the node can vouch for, because its clock can be wrong:
  the time it runs, and for each start at most one day of the time before it, so a clock that is wrong at a start can make them
  up to a day shorter for that start. A node that is stopped, or often switched off,
  keeps the files longer, and a node that is never started again keeps them for good. Files from before this rule have
  their 30 days from the first start with it. A file that was changed starts again. Only the node's own names are
  deleted: a copy under another name, a link and a file whose set-aside was not finished (`-part`) stay. So does everything if
  `SW_SPOOL_PATH` is itself a link: what is set aside is then the link, and the data behind it stays. A deletion that
  fails is logged and tried every hour. It is an ordinary deletion: see the next points on what may remain.
- Forgetting deletes events, not the camera's preview frame or its sidecar file (boxes, and coarse start/stop/stand-still
  counts of up to 72 hours); the Forget result says so. The login throttle keeps a hash of a typed user name, never the name.
- A value pattern cannot catch every identifier (for example a MAC written without separators). The allowlist is the main control; short labels (zone, band and enrollment names) are the residual risk, so do not name them after people.
- To check an enrolled device is still there, the presence adapter sends it an empty UDP datagram. Nothing is sent to other devices.
- Withdrawal notices reach core only while the presence adapter runs and can reach it.
- Camera preview and any video source you configure can show people; keep preview off unless needed.
- "Deleted" means removed from the live database (decided by the owner on 2026-12-29). Deletion does not reach backups,
  filesystem snapshots or SSD remanence.
- In the database file, SQLite can leave copies of deleted ids (never seen: event contents) in unused index space. If the
  database is busy, deleted rows can stay in its write-ahead log for a while after a deletion is reported as done; core
  logs a warning and keeps trying (ADR-0017, item 10).
- Data about a household can identify its members even without identifiers.

## Prohibited by design
Persistent identities for unknown people, vehicles or devices; identity graphs; communication
payloads; subscriber or equipment identifiers in production; transmission by the acquisition service; automatic biometric
identification of unknown visitors. Bounded, inspectable same-person or same-vehicle association
probabilities within a review window are allowed under [North Star §7](NORTH-STAR.md#same-person-association-experimental)
and [ADR-0058](ARCHITECTURE.md#adr-0058); they assign no persistent ID and build no identity graph.

## Lab
Synthetic fixtures (non-assignable ranges), consent records with purpose and expiry, withdrawal
deletes observations. The lab profile also accepts registered identifier events (`wireless.identifier_observed`, experimental,
from optional plugins, including 3G/4G/5G cellular SUCI, GUTI and TMSI); real captures are marked `provenance.synthetic=false`, checked against the allowlist and kept as
`ephemeral` (1 day). Production still drops every identifier event; without an approved minimized
projection, production reports selector evidence unavailable for the bounded association
([North Star §7](NORTH-STAR.md#same-person-association-experimental), [ADR-0058](ARCHITECTURE.md#adr-0058)).
**Facial and plate recognition experiments are not built**:
they await legal review (item 3) and an explicit decision.

## Legal questions requiring independent verification (**LEGAL-VERIFY**)
1. Camera coverage of public road, neighbours and shared drives.
2. What notice or consent each modality needs. Signage and ownership do **not** authorise every modality.
3. Biometric processing statutes, even with consenting participants.
4. Radio reception rules: measuring power versus decoding; interception statutes.
5. Audio recording laws (no audio capture exists today).
6. Notice to guests, staff or tenants; access and deletion requests.
7. Cross-border transfer if the server is hosted elsewhere.
8. Spectrum and equipment regulations for the SDR and antennas.
9. Presence logging of household members, including children, and of anyone who later withdraws.
