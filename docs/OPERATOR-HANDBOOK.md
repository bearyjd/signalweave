# SignalWeave operator handbook

The optional [private journey journal](PRIVATE-JOURNEYS.md) uses a separate owner database.
Its plaintext transfer files require trusted storage and separate deletion.

Use this for a shift check, planned downtime or a data removal request. For installation and recovery of individual services, see [Deployment](DEPLOYMENT.md). For a hardware trial, use the [Pi checklist](PI-CHECKLIST.md). SQLite is the default. PostgreSQL is experimental.

## Start a shift

1. Check the server clock and the time of the latest report. Open **Needs attention**. After a server gap, wait for **checking** to resolve before treating a quiet panel as evidence of recovery.
2. Check the source filter and the **SIMULATED** badges. Use real data for operational decisions. A simulated sensor can be healthy while the physical sensor is disconnected.
3. Read **Learning progress** before interpreting an unusual hour or day. A gap in observations can mean missing coverage. Compare with sensor health and planned downtime.
   Read the sentence beside a figure: it says when nobody was watching. "–" or "not known" is not zero.
4. Open **Saved alerts** under Needs attention. Read the alert history for what matched since the last shift, and check that the
   rules you rely on are switched on, that their zones are still reported and when quiet hours apply. Banners show only
   while a signed-in dashboard is open. **Send alerts** (to one address on your network) and **Send alerts by mail** (experimental,
   tried only with a stand-in, never a real mail server) say whether rules are also sent elsewhere and how the last message went. An admin
   sets them up: [Alerts](ALERTS.md). No message is no proof that all is well: a server that is off sends none.
5. Review **What this install stores**. For a shared console, sign out at handover and have the next operator sign in with their own role.

## Read the dashboard

- **Names.** Events, radio bands, retention categories and audit actions are shown in plain words. History, Storage, Radio, the retention form and the audit log show the internal name small beside them: use that one for a type prefix, the API or a report. A name without plain words is shown as it is. In the audit log, **Show the records as they are stored** switches to the stored text.
- **Finish setting up** (admins, Overview) lists each setup step as done or not done, computed from stored data, and gives the next command or a button to the right place. It pairs no node and changes no setting, and goes away once every step is done.
- **Roles.** A viewer has no Admin view. An operator sees storage, nodes, sensors and retention there without the controls. Shell commands are shown to admins only. A viewer also has no **Timeline** tab and no sweep on the Radio tab. An account limited to some places has only Overview, Activity and History.
- **Radio.** "Busy" is the part of the band's frequencies that were above the noise in one reading. It is not a share of time.
- **Was anybody watching?** (experimental) *Watched* means that no gap of over 15 minutes is known. It does not say that the picture was usable: a
  covered or frozen camera still reports. With the camera's view checks on, a note says when its view looked blocked (or was turned to
  a plain view, such as the sky or a wall), too dark or moved; the counts stay as they are. If the camera was turned, check the privacy
  masks on the node first, then the zones. If the new view is right, an admin switches the camera off and on; saving the zones is enough
  only for "moved". Look at the camera first: off and on, or a restart, ends "blocked" even if it is still covered. *Not watched* means that a camera had a fault, was off, restarted or was silent; the real number may be
  higher. *Not known* means that nothing more was heard, or that the data expired, was deleted or refused, or the node's clock was wrong. Late reports
  can still turn "not known" into "watched".
- **After the update to camera software 0.0.3, counts can change in both directions.** Up where people or cars pass quickly, one at a time: fewer are lost.
  Down where several are in view at once: fewer are counted twice, but at busy places more are missed. One who walks to and fro, or stops and walks on, can be counted more often than before. One who goes out of view at a door and comes back within five seconds is now two visits. It does not mean that more or fewer came (tried with made-up tracks only). Compare with
  the time before only with care, and do a new count check. A camera with a zone in `masked_zones` follows as before; there only fewer entries are told beside that zone. For that day the dashboard says that the software of the camera changed. The usual hours do
  not know about the update: for some weeks days can be called unusual only because the camera counts differently.
- **What a viewer reads.** The same, without the cause where it is for operators. Viewers always read that changes to zones are shown to operators only.
- **Exports** made here begin with rows whose type starts with `coverage.`, unless the box beside the buttons is unticked. Do not count them as events.
- **Walk test.** "Not known: the camera was not reporting" says nothing about the zone. Look at the camera, then walk again.
- **Count check** (experimental, admins start one, operators read it). It tells how many of those who entered a zone, or passed a line one way, the camera counted.
  1. Stand where you see the whole zone, with a phone. Under **Zones and lines** choose the zone and what to count, then **Start count check**.
  2. Tap once each time one enters. Two together are two taps. Out and straight back in is one. At a door the camera counts that as two, which shows as a false count. Leave the screen on: another page, a locked phone or two
     minutes without a connection end the check.
  3. Count at least 20 passes, in at most an hour, then **Stop**. The result comes after the camera's next report, usually within minutes.
  4. Do one by day and one in poor light. They are two results: do not add them up.

  For a line choose **Line (name), in** or **out**, and tap only those who pass that way; the arrow on the map points to "in". The other way is a check
  of its own, which a second person can run at the same time. Those who pass the other way are not compared, so one that the camera counted the wrong way
  round shows as a miss. Near a protected zone passages are left out, and show as misses too.

  If the camera's software or detector, or the zone or line, changes during a check, there is no result. If it changes later, the old result says so: do a new one.
  "18 of 20 passes counted" is about that place and that time. Do not look at another screen of the dashboard while you tap, and do not test while
  the node's clock is wrong: there is then no result.
- **Empty lists** say which it is: nothing stored, not ready to be judged yet, or judged and nothing unusual.

### Lines: who passes, and which way
Experimental, tested with made-up data only. A line counts who passes over it, "in" and "out" apart. Needs a camera whose detector knows people and vehicles.

1. On the Overview, under **Zones and lines**, an admin chooses the camera above the map and presses **Edit zones and lines**. If the camera cannot count at lines, or its node is too old, the
   editor says so.
2. Type a name and press **Add a line**. Drag the ring at each end to its place. Or go to a ring with Tab and use the arrow keys, with Shift in larger steps.
3. The arrow points to "in", and the list says it in words. **Swap in and out** turns it round. Where lines are too close together for an arrow, the text below the map says it instead.
   The map shows one camera at a time. With more than one, choose it above the map; the choice stays until you sign out or load the page anew, or until the camera has been gone for an hour.
4. **Send to node**. Then walk over the line once each way: it should count 1 in and 1 out, a few seconds after you passed. Look at **Lines today**.

- Put the line where the feet of people can be seen. Where they walk from side to side in the picture, an upright line counts better than a level one.
- Not where people stand about, and not close to a protected zone: near one, passages are left out.
- "Were changed after you opened them": the zones or lines of this camera were changed meanwhile, by somebody else or by you in another window. Nothing was sent. Your drawing stays
  on the page to look at; press **Cancel** and draw it again on what is there now.
- "Has not reported for more than two hours": what the camera has is not known. It may have zones and lines although none are shown. Get it to report again first.
- "Somebody else's change ... has no answer from the node yet": wait for it. It ends an hour after it was sent, or later if several wait: each gets its hour after the one before, so
  with five it can be five hours. If there was no answer, the editor opens after the camera's next report, at most an hour later. If the node does not answer at all, look in Admin whether settings pushes are switched off for it, and switch them on or change its `edge.toml`.
- Two cameras with a line of the same name are added up, as zones are. To take back a change, press **Revert** in the settings history (Admin), as with zones.
  If it was not known what the change replaced, for example because the camera was silent, there is no Revert, and the history says so.
  A switch of a node's version has none either: go back under **Versions** (Admin).
  A switch-off that the server sent by itself because a consent ended has none either: renew the consent and switch the sensor on.
- **Lines today** is on the Overview, and **Lines, last 90 days** in Activity, with a table of the last 8 weeks under it. A dash means not known. It is not 0. Passages are not arrivals and are in no other figure.
- **In minus out is not the number inside.** Every passage that was missed stays in that sum. SignalWeave does not show it.

### Daily and weekly reports
Experimental, tested with made-up data only. **Report** on the Activity view saves a CSV file with the visits of each day, or of each week from Monday to Sunday.
Anyone who can sign in can make one, and each download is in the audit log.

- **`node_losses`**, the last column, is filled for operators and admins if a node lost events or its store was damaged. It stands in every row whose period began before the server was last told of that kind of loss, because lost events have no time: it says that they may be missing from that row, not that they are. The number is the total of the losses still shown, not the number missing from that row. It goes 7 days after the last loss, also from a file made later.
- **An empty number means not known.** Nothing was counted, and nobody is known to have been watching. It is not 0. Under `vehicles` it can also mean that no camera there can tell vehicles.
- **A number is a lower bound** if `state` is `partly`, `not_watched` or `unknown`. `watched_s`, `not_watched_s` and `unknown_s` are seconds and add up to
  `length_s`; `some_s` is the time in which at least one camera was watched. `reasons` says why time is missing: the words are those of ADR-0029 in
  [Architecture](ARCHITECTURE.md).
- **Choose `site`, `zone` or `line` in the column `area` before you add anything up.** The first row of each period is the whole site. A visit through two zones counts in
  both, and one outside every zone only for the site, so the zones do not add up to it.
- **Rows for lines** have `line` in `area` and the name of the line in `zone`. Their passages are in the last six columns, `people_in` to `animals_out`; `vehicles`, `people`,
  `animals` and `packages` are empty there, because a passage is no visit. In all other rows the six are empty. A file without a line does not have these columns.
- **A week is whole**, whatever days were asked for, and counts each visit once. One that was seen on several days is one of each of them, so the days can add up to a little more than the week, as on the dashboard. A day has 23 or 25 hours when the clocks change; `starts` and `ends` show it.
- **A later file can differ.** If `may_change` is `yes`, the period is not over or a node may still hold something back. A deletion changes it too.
  `made_utc` says when the file was made.
- **Download in time.** Events are kept for 90 days unless that was changed. Days from before that stay in the file, with empty numbers and the reason `expired`.
- `figures` is `limited` in every viewer's file: it covers what that account may see. It is `places` for an account that sees only some places; the row `site` is then the total of those. Changes to zones are in `setup_changes` for operators only.
- Real and simulated events are never in one file. `packages` are bags and suitcases that the camera's detector knows, not parcels.

A script can ask for `GET /api/report?by=day&since=2026-12-14&until=2026-12-21&source=real` (`until` is not in the file, at most 400 days).

## Review clothing and equipment episodes

In History choose a day, then upper or lower clothing color, zone and sensor. To count
arrivals instead of seeing both ends of a visit, choose Person arrived. Missing labels
on older cameras cannot match a color filter. Unknown means an estimate was attempted
but the sample was inadequate. Compare lighting, dwell and actual coverage. A color match
cannot establish that one person returned. An export with coverage records the filters.

Timeline groups registered equipment reports within the chosen period. Each first positive
report counts once. Later positives start another episode only after an explicit absence.
A carried state can be visible with zero new reports. Review gaps before drawing conclusions.

## Timeline, sweep and moving

**Timeline** (experimental, tried with made-up data only; operators and admins) is a tab that shows 6 hours, 24 hours or 7 days side by
side: whether a box with GPS moved, radio levels, camera counts and your registered devices. Two things at the same time are not thereby
connected. A bar at the left edge of a camera's cell marks a change of the camera, a zone or a line, and lost events are named below. An empty or hatched cell does not mean that nothing happened. [Details](DEPLOYMENT.md#timeline-experimental).

**Sweep** (experimental, never tried with a tracker; on the **Radio** tab, operators and admins) is a signal strength meter for searching
your own car and belongings. An admin chooses the country and presses **Scan**, and **Stop scan** ends it; both ask for the password.
Press **This is quiet** away from what you search. Finding nothing does not mean there is nothing. Read
[If you find a tracker](ANTI-STALKING.md#if-you-find-a-tracker) first. [How to search](DEPLOYMENT.md#sweep-search-your-car-and-belongings-experimental).

**A box in a car** (experimental, not tried on the road) can notice from its GPS that it moves, and use other radio settings then. It is off
unless set on the node. [Details](DEPLOYMENT.md#a-node-in-a-car-experimental).

## Respond to an alert

| Observation | First action | Recovery check |
|---|---|---|
| Several nodes go quiet together | Check the server clock, broker and core before restarting nodes. | Check for fresh receipts from each node. |
| One node offline | Check power and network, then the edge service. The offline item groups sensor issues. | Wait for a new node report, then inspect any remaining sensor issues. |
| One sensor degraded or failed | Follow the displayed fix and check its adapter and input. | Look for a fresh healthy report and allow time for the alert to clear. |
| Clock warning or duplicate node | Compare clocks or check whether two installations share a node name. | Verify fresh reports after correcting the cause. Maintenance leaves these warnings visible. |
| The server cannot write to its database | Follow **Full disk** or **Damaged database** below. Leave the nodes alone. | The note goes by itself; then check the backlogs. |
| The server's disk is low | Free space outside the data directory now. | The note goes when enough is free. |
| A node lost events | Find out why: a long outage, or the node's own disk. Treat that period as incomplete. | The note goes 7 days after the last loss. |
| A node cannot write to its own disk | Free space on the node before you restart anything there. | Wait for a new node report. |
| Settings push partly applied | Check each node's result before retrying. | If reverting, verify the new command's result on each affected node. |

A banner of something that cameras see also says if a camera, a zone or a setting changed in the time it counts (a viewer is told only of a camera that came or went); the alert history lists the changes.

A banner names a rule and how many events or problems match it. **Show events** opens the first place to look; **Dismiss** hides
the banner on this page until the cooldown is over. A match says that a sensor reported something, not who or what it was.
A **SIMULATED** badge means the event did not come from a real sensor. While alerts cannot be checked, the page says so and since when,
and the banners stay as they were at the last check.

For planned work, an admin selects the node or sensor and duration, then **Put in maintenance**. End it when work finishes. Outstanding issues return immediately. **Ignore for 24 hours** acknowledges one issue and expires earlier if the cause clears. Neither action stops collection.

## Handle a data request

Use an admin account. Record the approved scope and UTC interval without copying event bodies. Check **Storage** and **Audit log** first.

- **Retention level** and **How long data is kept, in days** change future policy. Both follow one rule: keeping any category for less time first counts what the next sweep would delete, and nothing changes until you confirm that count. The confirmation names the days or the level it is for: a number changed after **Save** is not part of it. If the data changed meanwhile, or 15 minutes passed, the server refuses and you count again. Keeping data for longer is saved at once and brings nothing back. Review the preview by category before confirming. Health and node status age from receipt time. Review consent deadlines separately.
- **A camera that was taken down or renamed** counts as missing, and every total says it is incomplete, until an admin says it was removed. Once it has
  been silent for over 7 days, or was switched off for all of the last 24 hours, the sentence beside the figures on the Overview has a button **This camera was removed**, with a date from its last report on. The gap
  before that date stays. A renamed camera is the old one removed and a new one. It is refused while the camera still reports, and a camera that reports
  again is expected again. To do it sooner: `POST /api/cameras/remove` ([deployment guide](DEPLOYMENT.md)).
- **Forget** removes matching non-operational, non-audit events. Enter the narrowest applicable sensor, zone or time range, then **Count**. Either event time or receipt time can qualify. If the count changes, repeat the preview and review it again before confirming. A count alone cannot establish that the same rows still match.
- **Delete** (Admin, **Export or delete**) removes every event of every type in the chosen days, by event time. The first day is included and "Until" is not. It includes operational events. Check the days before you confirm. Deleting only one type is possible through the programming interface only (`POST /api/delete` with `prefix`). **Delete simulated events only** keeps every real event of the range. Without it, a range that includes today also removes what the sensors said about themselves: the sensor lists and zones are then empty until the nodes describe their sensors again, which takes up to an hour.

During deletion, let active readers finish. SQLite journal cleanup can wait for readers. If a request times out, check the audit record and remaining count before retrying. Check the audit chain after the operation. A passing chain check alone cannot detect a missing tail. Escalate a failed check and preserve the database for review. Do not edit the audit table.

### Hand records to somebody else

Experimental, admins. On **Admin**, under **Export or delete**, choose From and Until (Until is not included) and press
**Handover bundle (zip)**. It holds the events, the times nobody was watching, records of deletions and settings changes, an empty incident
log, a README in plain words and checksums. It can show where the box was and when somebody was at home. The checksums show that a file was
not changed afterwards, not that it is true. What you hand over is no longer covered by deletion or retention. To add your own photos or
notes, use the command on the server: [details](DEPLOYMENT.md#event-history-times-and-exports).

## Sign in with a second step

Experimental. With it, somebody who learns your password still cannot sign in. Any authenticator app will do that shows a new 6-digit number every 30
seconds; none has been tried yet. The phone needs no network.

1. **Your sign-in**, at the top of every page, then **Turn it on**. Enter your password.
2. In the app, add an account by typing the key that the page shows. If the page is open on that phone, use the link instead.
3. Type the 6 digits that the app shows. Your other devices are signed out.
4. **Write the eight recovery codes on paper.** They are not shown again. Each signs you in once without the phone.

From then on, signing in asks for the password and then for the code. So do making a token, starting a real sensor, starting or stopping a radio scan, changing accounts, switching a node's version, and a backup or update of the server from the dashboard. A code works once: right after signing in, wait for the next one.

- **No code fits?** A clock is wrong. The page says so if it can tell. Sign in with a recovery code and have the server's clock put right.
- **New phone:** **Your sign-in**, **Change to another phone**. It takes a code from the old one, or a recovery code.
  If you do not finish within 10 minutes, or close the window, the next try takes another code.
- **Lost phone:** this takes **two recovery codes**. Sign in with one, and at once make **New recovery codes** with the other: you get eight, without the phone. Then **Change to another phone**
  with one of the new ones. With fewer than two, another admin resets it (Admin, **Sign-in and accounts**, **Reset**):
  be sure who asks. If there is no other admin: [on the server](DEPLOYMENT.md#lost-phone).
- **Few codes left, or none on paper?** Make new ones (**Your sign-in**, **New recovery codes**). It takes one code: from the app, or a recovery code, also the last one.
- **Sign out everywhere or Reset?** *Sign out everywhere* ends your sessions, for example after you used somebody else's computer. The phone's codes stay good. For a
  lost phone that is not enough: change to another phone, or have it reset. Both also sign out the other devices. API tokens go on working after each of
  them: an admin revokes them in Admin.
- **"Somebody who knows your password entered wrong codes"**: if that was not you, change your password at once
  (**Your sign-in**, **Change your password**).
- **You are asked for a code and never turned this on?** Somebody knows your password and did. Tell an admin: you need a new password **and** a reset, then turn on your own.
- **Type a code only into the page you always use.** It does not protect you from a page that only looks like this one.

An admin can ask it of every admin or of everyone: Admin, **Sign-in and accounts**. Turn on your own first. Those without one are signed out and set it up when
they next sign in, so tell them at once: whoever knows the password first can do it.

## Passwords and accounts
Experimental. **Your own password:** **Your sign-in**, **Change your password**. Enter the new one twice, then the present one, and a code if you have a second step. Your other devices are signed out, and this one stays signed in. If the page says that it does not know whether the new one was saved, try the new one first. An admin's API tokens end with it.

**You were given a password:** sign in with it, and the page asks for one of your own. Do that soon: until then the admin knows it too. If it is refused: did you already choose one of your own, and the page did not answer? Then sign in with that one. If not, somebody may have used it before you. Tell an admin.

**You forgot it:** ask an admin. If you are the only one: [on the server](DEPLOYMENT.md#accounts-and-passwords-experimental), `users add` with your name.

For an admin, under **Admin, Sign-in and accounts**. Each step asks for your own password, and a code if you have a second step, and is in the audit log.

- **New account...**: name, role and a first password. Tell the person both, not through a channel that others read. Choose *viewer* unless more is needed. For somebody who is to see only some zones use the other button.
- **Change...** beside a name: a new password, another role, *Sign out everywhere* for a lost device, *Delete the account*. Be sure who asks for a new password.
- "Has not chosen a password yet" in the list: the person has not signed in since a password was given, or nobody gave one after `only-admin` on the server. If that takes long, ask, or delete the account.
- Your own account is changed by another admin, except for the password. Have two admins.
- Who did what: **Admin, Audit log**, *changes of accounts*, or *accounts and sign-ins* to see those too. **Older records** goes further back.
- "This account was changed since you opened this": another admin was faster. Close, and look at the list again.
- An admin's password was stolen: [what to do](DEPLOYMENT.md#after-an-admins-password-was-stolen).

## Let somebody see only some places
Experimental, for an admin. In **Admin, Sign-in and accounts** press **Places...** beside a viewer, tick the zones and lines that this person may see, and confirm with your password. The person is signed out and
sees only those at the next sign-in. For somebody new, use **New account that sees only some places**. A zone that is drawn later is hidden from them until you tick it.

- When the zone editor says that a name is among somebody's places, that person will see whatever you draw under it. Use another name if they should not.
- "Cannot sign in" in the list: open **Places...**, it says why. A new password under **Change...** lets the person in again, with the places that it has: look at them first.
- What it does not hide, and the same with a command: [DEPLOYMENT.md](DEPLOYMENT.md#accounts-that-see-only-some-places-experimental).

## Give a tool read access

Experimental. An admin can make a token with which a tool of the site reads figures. It cannot change anything.

1. On the Admin view, under **API tokens**, enter a name that says which tool it is for. Leave the other choices as they are unless the tool needs
   more. An operator's view together with single events shows the tool who is at home and where the site is.
2. Enter your password, and a code if you have a second step, and choose **Make the token**. Copy it now: it is not shown again.
3. Put it into a file that only the tool can read ([example](DEPLOYMENT.md#api-tokens-for-your-own-tools-experimental)). Do not send it by mail or chat.

Look at the list now and then. **Revoke** what is no longer used, and at once what may have been seen by others. A tool stops when its token ends,
and when the admin who made it gets a new password, another role or is deleted. The list says which, except that the
tokens of a deleted account are no longer in it. Make a new token then.

## Back up, upgrade and restart the server

Tested only with rootless podman on amd64. Details, and what a backup leaves out: [Deployment](DEPLOYMENT.md#back-up-restore-upgrade-and-roll-back-a-server).
Run the commands in the source tree, as the user who owns the containers. Leave the nodes running: they keep what is not confirmed. Try each
with `--dry-run` first.

**Backup** (weekly, and before any change to the host)

1. `python3 scripts/server_upkeep.py backup`. The dashboard is away while it copies.
2. Check that it ends with `Backup complete` and that the number of events looks right.
3. Move the directory to the encrypted backup disk. It holds personal data and all keys. Dispose of backups older than the site's rules allow.

**Restore on a new or repaired machine**

1. Stop the old server if it still runs, and check with `podman ps` that it has stopped
   ([command](DEPLOYMENT.md#restore), with the project name after `-p`).
2. `python3 scripts/server_upkeep.py restore <backup>`. It refuses to write over an existing install.
3. Sign in and check the audit chain. Repeat the deletions, withdrawals, and account and retention changes made since the backup.
   Tools need new API tokens: a backup has none. Everybody with a second step makes new recovery codes: used ones are good again.
4. Check that every node reports. Record that events confirmed after the backup are lost.

**Upgrade**

1. Update the source tree, then run `python3 scripts/server_upkeep.py upgrade`. It makes its own backup.
2. `Upgrade complete`: check the software version under Admin, Storage, and that every node reports. Keep the backup until you are sure.
3. `The upgrade failed, and the server runs ... again`: nothing is lost. Repeat any deletion or consent change that the output lists.
   Send the logs named there to whoever maintains the software, after reading them.

**Rollback** (the new version runs, but you do not want it)

1. `python3 scripts/server_upkeep.py rollback <backup>` with the backup that the upgrade made.
2. Read the output: it says whether the database stayed as it was. If it was replaced, repeat the changes that it lists.
   `The rollback was not done, and the server runs as before`: mend the reason it gives (often a full disk) and run it again.
3. Check the software version and the nodes.

**The same from the dashboard** (experimental, only if the server has the helper with `--updates`): Admin, **Server**. If the card says that somebody has to look at the
server, run `python3 scripts/server_helper.py status` there; the log that it names has the next command.

**After a host reboot** the server starts by itself only if the helper is installed (`python3 scripts/server_helper.py status` says so; experimental). Otherwise:

1. `podman-compose --env-file signalweave.env -p signalweave -f compose.secure.yml --profile server up -d --no-build` (`--profile full` with an edge on the same machine), with your own
   name after `-p` if the install was made with `--project`. Without `-p` a directory with another name would start a second, empty server. If it says that an image is missing, run `python3 scripts/signalweave_init.py` again.
2. `podman ps`: three containers, all `healthy` after about a minute. Then check that the nodes report and their backlogs fall.

**Do not press Ctrl-C twice or close the window** while a command runs: it first brings the server back, which can take some minutes.

**If a command ends with `THE SERVER NEEDS ATTENTION`**: leave the nodes running, delete nothing, and follow the lines below that text.

## Recover the database

The full steps with the commands are in [Pi operations](PI-OPERATIONS.md#back-up-and-restore-the-sqlite-core). In all three cases leave the edge nodes
running: they keep the events that the server has not confirmed (up to 100,000 each). Never delete a `-wal`, `-shm` or `-journal` file.

**Damaged database** (core logs `could not store an event` with `malformed`, or does not start)

1. Stop core and the API. Copy the whole data directory to a private place before anything else, with the `-wal` and
   `-shm` files. Without the `-shm` file the tool cannot tell a write that was never finished from one that was lost.
2. Run `core_snapshot.py recover COPY NEW_FILE`. It includes the journal. If it ends without `INCOMPLETE`, use the new file.
   `INCOMPLETE` means that confirmed events are lost, or that the tool cannot rule it out, and that later deletions or withdrawals may be missing: record it and
   follow the full steps before you use that file.
3. If it is refused, verify the newest snapshot and restore it to a new path. Never over the original.
4. Continue with the restore steps below.

**Full disk** (core logs `database or disk is full` or `disk I/O error`, and may restart again and again; the dashboard says that the
server cannot write; nobody can sign in, so a browser that is signed in already is worth keeping open)

1. Free space outside the data directory: logs, unused images, superseded snapshots. Do not start with deletions in the
   dashboard. They need free space first and do not shrink the file.
2. If nothing can be freed, stop core and the API and write a copy to a larger disk with
   `core_snapshot.py recover`. A plain backup is refused, because the journal still holds stored events. Do not delete it.
3. Watch the backlog of each node fall to zero, and look for "lost events" under **Worth a look**.

**After a restore**

1. Run `core_snapshot.py changes SNAPSHOT REPLACED_DATABASE`. It lists the deletions, consent withdrawals and retention
   changes that the restored database does not know about. Treat `INCOMPLETE` as an open question, not as a pass. An admin adds
   `--full` to see the sensor, zone and user of each. A type prefix is not in the audit log: ask the user who deleted.
2. Start only the API. Review the accounts, then repeat the retention, deletion and consent changes on the list.
3. Check the audit chain, start core and wait for the backlogs to reach zero.
4. Count the deleted ranges again and take a new snapshot.

Record that events confirmed between the snapshot and the failure are lost. The edge no longer has them.

Rehearse with `python scripts/recovery_drills.py` (temporary files, synthetic data).

## Rehearse offline

Run from the source root with the project virtual environment active. These commands use a fresh temporary directory and synthetic data. They do not connect to an edge node or start a listener.

```bash
export PYTHONPATH=$(python -c "import tomllib;print(':'.join(tomllib.load(open('pyproject.toml','rb'))['tool']['pytest']['ini_options']['pythonpath']))")
lab=$(mktemp -d)
python -m signalweave_edge.firstrun init --config "$lab/edge.toml" --node-id node-lab
python -m signalweave_edge.firstrun status --config "$lab/edge.toml"
python -m signalweave_sim --days 1 --db "$lab/core.db"
python - "$lab/core.db" <<'PY'
import sys
from signalweave_core import CoreService

core = CoreService(sys.argv[1], profile="lab")
try:
    rows = core.storage_stats()["events_by_source"]
    assert rows and all(simulated for _, simulated, _ in rows)
    assert core.verify_audit() and core.verify_rollups()
    print("Synthetic events", sum(count for _, _, count in rows))
finally:
    core.close()
PY
```

Expect simulated sensors and a positive event count. If a step fails, stop and check the environment and temporary path. Keep this exercise separate from production. Opening a database with CoreService can create indexes and fill missing rollups.
