# Send alerts to a phone or another system

SignalWeave shows [saved alerts](PI-OPERATIONS.md#saved-alerts) as banners in an open dashboard. The server can also send them to
**one address on your own network**, also when no page is open. That is off until an admin sets it up. It can also [mail
them](#send-alerts-by-mail) through a mail server on your network.

**Status: experimental.** What was tried, and what was not, is at the [end](#what-was-tried).

**Sent alerts are for the whole site.** A message or mail holds what a viewer may see of everything the chosen rule matches,
also if whoever receives it has an account that is [limited to places](DEPLOYMENT.md#accounts-that-see-only-some-places-experimental).
Such a limit is about what an account sees in the dashboard (experimental): there it gets the saved alerts of its places only,
read-only. Who receives a sent alert is decided by the address and the recipients that an admin sets.

## What you need
- A receiver on your network that takes an HTTP POST: Home Assistant, a self-hosted [ntfy](https://docs.ntfy.sh/install/), Node-RED or
  something of your own.
- Its address must be private (10.x, 172.16 to 172.31, 192.168.x or fc00::/7), or a name that leads to one. Addresses on the
  internet are refused, and so are `localhost` and the server's own dashboard and broker. Names ending in `.local` usually do not
  work, because the server runs in a container: use the IP address.

## Set it up
1. As an **admin**, open **Needs attention → Saved alerts → Send alerts** on the Overview.
2. Enter the address, the token if the receiver wants one, and the format (below). Leave **Send alerts** off for now and save.
3. Press **Send a test**, and look at the receiver, not only at the page. The page can say only that the receiver answered.
4. Tick the rules that are to be sent. An **operator** can do this too.
5. Switch **Send alerts** on and save. Nothing that happened before that moment is sent, also
   if a sensor reports it later.

### Home Assistant
Make an automation with a webhook trigger, and choose a long random webhook id: whoever knows it can call it.

```yaml
alias: SignalWeave alert
triggers:
  - trigger: webhook
    webhook_id: a-long-random-id
    allowed_methods: [POST]
    local_only: true
actions:
  - action: notify.notify
    data:
      title: SignalWeave
      message: >-
        {% if trigger.json.test %}This is a test.{% endif %}
        {% for a in trigger.json.alerts %}
        {% if a.kind == 'storage' %}The server cannot store events
        {%- elif a.kind == 'system' %}{{ 'Problems' if a.error else 'Warnings' }} under Needs attention: {{ a.count }}
        {%- else %}{{ a.type | replace('vision.', '') | replace('.', ' ') | capitalize }}
        {{- ' in ' ~ a.zones | join(', ') if a.zones }}: {{ a.count }}{% endif %}
        {%- if a.simulated %} (simulated){% endif %}.
        {% if a.coverage | default('watched') != 'watched' %}There may have been more.{% endif %}
        {% endfor %}
```

Address: `http://<home-assistant>:8123/api/webhook/a-long-random-id`, format **JSON**, no token.

- **For the phone:** install the Home Assistant app on it, sign in and allow notifications. `notify.notify` reaches the phones with the app; for one phone take
  `notify.mobile_app_<its name>`. As long as there is no phone, the automation runs, sends nothing and reports no error.
- **A wrong webhook id looks like success here**, because Home Assistant answers "OK" also for an id that does not exist. To check it, open the address in a browser
  on your network: error 405 means that the id exists, an empty page without an error that it does not.
- **While Home Assistant starts** it also answers "OK" and drops the message, until all of it has started (13 seconds with nothing in it, longer in a house). Core therefore
  sends only once it has reached it for 2 minutes. If Home Assistant restarts without core noticing, because nothing was to be sent while it was off, a message that falls into
  its start is lost: it is in the alert history only.
- Nothing is sent when a problem is over. The [MQTT states](DEPLOYMENT.md#home-assistant) show that.

### ntfy
Address: `http://<ntfy>:<port>/<topic>`, format **Text**, and the access token if the topic is protected. On iPhones, a self-hosted ntfy
wakes the app only if it is set up to pass a notice through ntfy.sh ([ntfy's documentation](https://docs.ntfy.sh/config/#ios-instant-notifications)).

Phone notifications normally pass through Apple's or Google's service. That is between your receiver and them: SignalWeave does
not contact either.

## Send alerts by mail
**Experimental. Tried only against a stand-in in the automated tests, never with a real mail server.**

The server can also mail the chosen rules, through a mail server **on your own network**: a NAS, a mail appliance or a relay
such as Postfix. It is off until an admin sets it up, and works beside the address above or without it.

**Where the mail server passes a mail on is its own setting.** SignalWeave connects only to a private address, but if that
server relays to the internet and a recipient is outside the site, the alert leaves the site. Use addresses of the site, or
decide that knowingly.

1. As an **admin**, open **Needs attention → Saved alerts → Send alerts by mail**.
2. Enter the mail server (an IP address is safest), the port and the security: **STARTTLS** (usually port 587), **TLS from the
   start** (usually 465) or **None** (usually 25). Enter the user name and password if the server wants them, the sender and up
   to 10 recipients. Leave **Send by mail** off and save.
3. Press **Send a test** and look in the mailbox, also in the spam folder. The page can say only that the mail server took it.
4. Tick the rules that are to be mailed. An **operator** can do this too. They are chosen apart from those sent to an address.
5. Switch **Send by mail** on and save. Nothing from before that moment is mailed.

- **A password goes only over TLS whose certificate fits the server's name**, from a public authority or this server's
  `ca.crt`. There is no switch to skip the check, and no way back to clear text if the server offers no STARTTLS.
  With **None**, others on the network can read the mails and addresses.
- The password is not shown again. Another server, port, security or user name needs it again. It is in the database and its
  backups. Sign-in is by user name and password (also an app password), not by OAuth, and was **tried only against the
  stand-in of the tests**, never with a real mail server.
- Another server or recipient list begins afresh: what was waiting is not mailed to it.
- The mail has the subject "SignalWeave alert", the text of the [text format](#what-a-message-holds), and no recipient in its
  headers ("undisclosed recipients"), so a filter that looks at To: will not match; filter by sender or subject.
- [When something is sent](#when-something-is-sent) holds for mail too, except the 2 minute wait, which mail has not.
- **If the server refuses some recipients and takes the mail for others, the refused ones never get that alert**, also
  if the refusal was only for the moment (a 4xx answer, as greylisting gives). It is not sent to them again, and nothing
  appears under **Worth a look**: only the line on this part of the page says how many were refused at the last mail.
  Set the mail server to accept these recipients from SignalWeave. If it refuses all of them, core tries again.
- A version of SignalWeave without mail ignores these settings and mails nothing. After the upgrade back, what arrived in the
  last 24 hours and is due is mailed. A restore with `server_upkeep.py` of this version pauses mail; **a restore with an older
  version does not**, so switch mail off first if a copy of the database is to run elsewhere.

| The page says | Look at |
|---|---|
| the name of the mail server was not found, not on the site's own network | Use the private IP address |
| no connection could be made, did not answer in time | Server on? Port right? Firewall? |
| certificate was not accepted | The name or IP entered must be in the certificate |
| no encrypted connection could be made | The server offers no STARTTLS or TLS on this port: check security and port |
| did not accept the user name and password | Also if the server offers no sign-in, or only OAuth |
| refused every recipient, refused the message | The server's own rules for sender, relay and recipients |

## What a message holds
For activity: the type, the zone names, how many, when the latest was, and whether somebody was watching. For system problems: how many
stand, and whether one is an error. It says what is simulated. It never holds a sensor or node name, an id of an event or a track, anything of a masked zone, or
anything about an enrolled device.

```json
{"id": "5f0c…", "test": false, "alerts": [
  {"kind": "activity", "type": "vision.vehicle.entered", "zones": ["Porch"], "count": 2,
   "latest": "2026-12-23T21:14:05Z", "simulated": 0, "coverage_since": "2026-12-23T20:55:00Z",
   "coverage": "partly"},
  {"kind": "system", "count": 1, "error": true, "simulated": 0}]}
```

`coverage` (experimental) is `watched`, `partly`, `not_watched` or `unknown`: whether the sensors that the rule needs were watching from
`coverage_since` until the message was made. If it is not `watched`, there may have been more; the text format then says so. It never says which sensor or why.
`count` is not everything since `coverage_since`: what came in quiet hours, or was in an earlier message, is left out.
A message that was sent is not corrected when late reports arrive.

`kind` is `activity`, `system`, or `storage` (the server cannot store events). A test has `"test": true` and no alerts. A message can arrive
twice, for example if the answer to the first was lost or the server's clock was corrected. If nothing changed meanwhile, the second has the same `id`,
also if `coverage` differs.

**What was sent cannot be taken back.** The message is made when the receiver answers the connection, from what is stored then. After that,
deleting events, ending a consent or masking a zone does not reach a message that has left.

## When something is sent
- About 15 to 20 seconds after the event reached the server, at most one message in 30 seconds (a test does not wait), and per rule at most one per cooldown. The
  next message then counts everything since the last one, up to 24 hours back.
- While the server's store takes nothing, what was sent is known in memory alone: if core is restarted then, a message can arrive
  again. How the word of a full disk went is shown once the store takes writes again.
- A system problem is sent when it appears, not again while it stands. It counts while it is on core's list: deleting a report does
  not take a problem off the list before core's next check.
- Quiet hours hold back both. A problem that still stands is sent when they end; activity that happened or arrived in them is only in
  the alert history.
- Activity in a new or renamed zone is not sent until the camera has reported the zone for about 2 hours, because until then it could
  be masked. What happened in that time may never be sent; it is in the alert history.
- If the receiver fails, core tries again after 30 seconds and then with longer pauses, up to 10 minutes. If it did not answer at all, core first only
  connects, and sends 2 minutes after that worked. The first alert after a start of core, or to a new address, waits in the same way. A test goes at once and does not shorten this; for these 2 minutes
  the page says that it may have been dropped. What was due when the receiver was there again is sent, also if a day has passed meanwhile; if it was there only for moments, a message can hold what is up to about 3 days old. After 3 failures operators see it under **Worth a look**.
- A version from before this wait sends as soon as the receiver takes a connection. While such a version runs, also after going back to it, an alert that is due while
  Home Assistant starts can be lost, and core counts it as sent.

**A server that is off sends nothing. Silence does not mean that all is well.** Nor does it if a camera is off: only a message that is sent says
whether anybody was watching, so send a rule about system problems too. Let something else watch the server, for example a
ping from Home Assistant.

## If it does not work

| The page says | Look at |
|---|---|
| the name of the address was not found | Use the IP address |
| the address is not one on the site's own network, or it is this server's | See [What you need](#what-you-need). A name must lead to private addresses only |
| no connection could be made | Is the receiver on? Is the port right? Does a firewall block the server? |
| the receiver did not answer in time | It has 10 seconds in all |
| the receiver's certificate was not accepted | Use a certificate from a public authority or from this server's `ca.crt`, made out to the name in the address |
| the receiver refused the message | By status: 401 or 403 the token, 404 the path, 3xx it wants another address (redirects are not followed) |
| accepted, but nothing arrived | The webhook id or topic is wrong, or the receiver passes nothing on |

## Security
- The path of the address and the token are secrets. They are not shown again, logged or audited, but they are in the
  database and in its backups. A new address does not get the old token.
- Over `http://` others on the network could read them and the messages. Use `https://` where you can.
- A server restored from a backup with `server_upkeep.py restore` does not send or mail until an admin switches it on again. By hand, use `--pause-alerts`
  ([Pi operations](PI-OPERATIONS.md)).

## What was tried
On 2026-12-23, with the server in containers on one Linux computer and simulated vehicle events from a real Raspberry Pi: tests to a
self-hosted ntfy (in the server's container network, and on a port of the same computer) and to a small receiver on another
machine arrived. A chosen rule arrived at ntfy with no dashboard open, about 30 seconds after sending was switched on. The dashboard's own address, the
broker, an address on the internet and an unknown name were refused.

On 2026-12-26, with **Home Assistant 2026.12.3** in a container without internet, simulated events, and core run from the source on the same computer (`tests/homeassistant_smoke.py`
repeats it). The automation above was used as it is written. In place of a phone there was a stand-in, registered as the app does it, that showed what Home Assistant would hand to the push service:
- The test button, an arrival (with the dashboard ended) and a problem came through. Home Assistant recorded that the automation ran.
- For a camera that had failed meanwhile the message said that there may have been more.
- In quiet hours nothing came. When they ended, the problem that still stood did, and the activity did not.
- With a wrong id the page said that it was accepted, and nothing came.
- After Home Assistant was off, the message that had waited came, although core's next try fell into its start. Before that day's correction it was lost.

Mail: only the automated tests, against a small SMTP stand-in on the same computer, with STARTTLS, TLS and three ways of signing
in. **No real mail server, mail client or spam filter.**

Not tried: **a real phone**, the way through Google's or Apple's service, Home Assistant OS or another computer, `https` outside the automated tests, and PostgreSQL outside them.
