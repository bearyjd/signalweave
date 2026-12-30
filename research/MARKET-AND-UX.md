# Market landscape, UX findings and a plan for the remaining roadmap

Target user: a technical self-hoster or small operator with one to a few Raspberry Pi edge nodes and a server on a
LAN. They tolerate a terminal but want guided setup, safe defaults, few decisions and no log reading.

How to read this document. Every external claim carries a URL. Many pages were seen only as search titles or
snippets; those are marked "not opened" or listed under "Could not verify". Where a claim is our own inference or
design judgement it says so. Nothing here changes the hard rules in AGENTS.md (privacy, receive-only, no hardware
claims, synthetic-first, no external network by default). This is a plan, not a measurement: no feature is upgraded
to `proven` by anything in this file.

Status (2026-12-17): W1, the Needs-attention panel, is built on `feature/w1-needs-attention` (ADR-0018, BACKLOG.md);
W2 is built (BACKLOG.md); W3, the server `init` command and read-only preflight, is built on `feature/w3-server-init` (`scripts/signalweave_init.py`, BACKLOG.md); W6, the hour-of-week grid, the 24-hour digest and outage-aware anomalies, is built on `feature/w6-analytics` (BACKLOG.md; delivery of the digest is not built: owner decision); the other workstreams are not started.

## 1. Market landscape

### 1.1 NVR and camera software (self-hosted)

| Product | Setup effort | Pricing | Top complaints |
|---|---|---|---|
| [Frigate](https://docs.frigate.video/configuration/masks) | Hardware planning is the main work: CPU with AVX/AVX2, accelerator sized to camera count, 4 to 16 GB RAM ([planning](https://docs.frigate.video/frigate/planning_setup)). Masks and zones drawn in the UI. | Not verified | Motion mask vs object-filter mask confusion ([HA forum](https://community.home-assistant.io/t/frigate-false-positives-object-detection/464471), snippet only); parked cars keep alerting ([#12635](https://github.com/blakeblackshear/frigate/discussions/12635), title only); wrong zones after 0.17.0 ([#22220](https://github.com/blakeblackshear/frigate/discussions/22220), confirmed in review: wrong zone detections after upgrade with no config change). Docs themselves warn that over-masking breaks tracking ([masks](https://docs.frigate.video/configuration/masks)). |
| [Viseron](https://github.com/roflcoopter/viseron) | Docker plus web config editor; components enabled one by one. | Free, MIT (GitHub page) | Not researched. Ships face and plate recognition, the opposite of SignalWeave's posture. |
| [Scrypted + NVR plugin](https://docs.scrypted.app/) | Many install paths; steps not read. | NVR plugin licensed per camera; extra camera $10 ([billing](https://billing.scrypted.app), snippet); the $40/yr base is third-party ([aicybr](https://aicybr.com/blog/scrypted-self-hosting-camera-platform-guide)). | A secondary write-up says the NVR plugin contacts a billing server ([privacysmarthome](https://www.privacysmarthome.com/guides/scrypted-vs-frigate-privacy-telemetry-specs-2026/), not opened). |
| [Blue Iris](https://www.blueirissoftware.com/) | High, from forum tuning threads ([CodeProject FAQ](https://www.codeproject.com/Articles/5358543/FAQ-Blue-Iris-and-CodeProject-AI-Server)). Vendor page failed to load. | One-time licence; third-party listings conflict ([fitgap](https://us.fitgap.com/products/blue-iris), [techjockey](https://www.techjockey.com/detail/blue-iris)). | Built-in AI reported to alert on empty boxes as "person" ([post](https://piefed.0x0c.link/c/selfhosted/p/1400/spent-money-renewing-support-license-for-blue-iris-6-for-the-builtin-ai-image-recogn), title only). |
| [ZoneMinder](https://zoneminder.readthedocs.io/en/latest/) | Distro repos often carry older releases, so users may compile; detection is a separate project. | Not verified | Not researched. |
| [Shinobi](https://shinobi.video/) | Not researched. | Prices not on page; points to Pro licensing. | Not researched. |

### 1.2 Commercial cameras and subscriptions

| Product | Setup effort | Pricing | Top complaints |
|---|---|---|---|
| [Ring](https://ring.com/protect-plans) | App-driven, cloud-linked; not verified from a primary source. | Solo $4.99/mo or $49.99/yr; Multi $9.99/mo; Pro $19.99/mo; add-ons per camera (Ring page). Plans renamed in Jan 2026, older guides are stale ([Ring support](https://ring.com/support/articles/v5hc7/introducing-ring-plans)). | No permanently free cloud tier ([security.org](https://www.security.org/security-cameras/ring/), secondary). Alert grouping (Single Event Alert) and learned-normal alerts (Unusual Event Alert) sit in the Pro tier (Ring page). |
| [Arlo](https://community.arlo.com/t5/Arlo-Secure/Subscription-Price-Increase-2025/m-p/2438759) | Not verified | Sources conflict; Secure Plus about $7.99/mo per camera ([homecamcafe](https://www.homecamcafe.com/arlo-smart/), [Tom's Guide](https://tomsguide.com/home/smart-home/arlo-just-raised-the-price-of-its-secure-camera-subscription-service-again), snippet). Current rate not confirmed. | Repeated price rises (thread title, posts not read); too many motion alerts after smart-alert changes ([thread](https://community.arlo.com/t5/Arlo-Smart/Motion-Alerts-a-lot-after-new-smart-alert-settings/m-p/1658253), 403). |
| [Verkada](https://www.verkada.com/pricing) | Not found | About $249 per camera per year per secondary sources ([getsafeandsound](https://getsafeandsound.com/blog/verkada-cameras-price/), [coram](https://www.coram.ai/post/verkada-pricing)); official page not read. | Not researched. Enterprise, not our segment. |
| [UniFi Protect](https://home-assistant.io/integrations/unifiprotect) | Needs a UniFi console first; Ubiquiti help returned 403. | Not verified | Installers advise turning off generic motion alerts and alerting on smart detections only ([scos](https://scos.co.uk/troubleshooting/unifi/unifi-too-many-alerts), marketing-oriented). Users want a smart-detection-only entity ([HA forum](https://community.home-assistant.io/t/detect-only-smart-detection-on-unifi-cameras/405082), snippet). |
| [Reolink](https://reolink.com/home-security-systems-no-contract-monthly-fee/) | Not verified | No subscription (vendor claim); optional cloud price not found. | One anecdote on connectivity ([Wyze forum](https://forums.wyze.com/t/wyze-is-good-but-not-enough/332481)). |
| [Eufy](https://www.eufy.com/uk/blogs/security-camera/no-subscription-security-camera) | Not verified | Depends on model ([Consumer Reports](https://www.consumerreports.org/home-garden/home-security-cameras/best-home-security-cameras-without-a-subscription-a1077107880), summary only). | One anecdote; a cloud-upload claim from a low-quality site is unconfirmed. |
| Wyze / Tapo | Not researched | Not researched | One user wants no subscription, local control and no third-party access ([thread](https://forums.wyze.com/t/wyze-is-good-but-not-enough/332481)). |

### 1.3 RF awareness

Researched in a second pass on 2026-12-17 (the first pass returned nothing). Only pages that were opened are cited; anything seen
only in search results is marked "snippet only". Pricing was mostly not stated on the pages opened.

| Product | Setup effort | Top complaints (source) |
|---|---|---|
| [rtl_433](https://github.com/merbanan/rtl_433) | Distro package or source build; needs an RTL-SDR or SoapySDR radio; some decoders are off by default; may need the DVB kernel driver blacklisted. | README: "should not be assumed secure", MQTT output "can be controlled by anyone with a radio sender". |
| [rtl_433 HA autodiscovery add-on](https://github.com/pbkhrv/rtl_433-hass-addons/blob/main/rtl_433_mqtt_autodiscovery/README.md) | About 5 UI steps, but needs rtl_433 already publishing to MQTT; run once, register devices, then stop. | Transient devices such as TPMS add many unwanted devices ([README](https://github.com/pbkhrv/rtl_433-hass-addons/blob/main/rtl_433_mqtt_autodiscovery/README.md)); one user saw about 35 entities for 2 weather stations, and battery changes can change a sensor's ID ([forum](https://community.home-assistant.io/t/mqtt-autodiscovery-and-too-many-entities/716443)). |
| [Kismet](https://www.kismetwireless.net/docs/readme/installing/linux/) | Some distro packages are very old; source build needs many dependencies, `suidinstall`, a group change and a re-login. | Needs tuning on 1 GB or less of RAM and a `tracker_device_timeout` for long-lived installs ([tuning](https://www.kismetwireless.net/docs/readme/tuning/tuning/)). |
| [PiAware image](https://flightaware.com/adsb/piaware/build/) | Flash the image, plug in the SDR and antenna, claim the device (the lowest-friction setup seen); page says about 2 h and about USD 100 in parts. | The gain procedure differs by install type; edits to `/etc/default/dump1090-fa` are overwritten at restart ([forum](https://discussions.flightaware.com/t/for-beginners-how-to-change-set-gain/34596)). |
| [ADSB-Ultrafeeder](https://github.com/sdr-enthusiasts/docker-adsb-ultrafeeder) | Five-step Docker compose setup; builds for amd64, armv7 and arm64. | Documented caveats, not user complaints: MLAT needs a correct location and clock; autogain needs 90 min uninterrupted; graph writes wear SD cards. |
| [OpenWebRX](https://github.com/jketterl/openwebrx/wiki/Setup-Guide) | Pi SD image is the easiest path; SSH is off, default user removed, Wi-Fi needs a country set. | Packaged driver support is limited; manual setup is "for advanced users only". |
| [Gqrx](https://github.com/gqrx-sdr/gqrx) | Desktop app; devices may need udev rules or drivers. | A single-user GUI, not a headless multi-node monitor (inference); no mention of frequency correction on the page. |
| [ESPresense](https://espresense.com/guides/calibration/) | One ESP32 per room plus an MQTT broker. | Calibration is manual and per device type; users report very different distances per phone or watch ([forum](https://community.home-assistant.io/t/espresense-calibration-help/617296)). |
| [Home Assistant Private BLE Device](https://www.home-assistant.io/integrations/private_ble_device/) | Adding it is easy, but getting the phone's key needs a Mac with the same iCloud account, a rooted Android phone, or a Windows registry export. | The key-extraction burden is documented on the same page. |
| [ESPectre](https://esphome.io/components/espectre/) | Minimal YAML on an ESP32; needs about 10 s of a still room to calibrate. | "Cannot tell whether a person who stays still is in the room"; users report manual threshold tuning and seasonal false positives ([forum](https://community.home-assistant.io/t/espectre-wi-fi-motion-detection-for-home-assistant/961251)). |

Seen but not usable as evidence: room-assistant (repo page only, maintenance status not confirmed), SDR++ (no complaints found),
Electrosense (its domain redirected to a for-sale page on 2026-12-17; kits mentioned only in search snippets).

What others do for privacy:
- BLE presence tools are identifier-centric: ESPresense tracks by MAC, and the supported answer to address randomisation is to enrol the phone's key so one person can be followed across address changes ([HA](https://www.home-assistant.io/integrations/private_ble_device/)). This is the opposite of SignalWeave's no-identity-graph rule.
- rtl_433 output is per device and identifier-rich; no privacy filter was found in the pages opened.
- ESPectre is the closest to identifier-free (a motion boolean from Wi-Fi CSI, processed on the ESP32) but makes no explicit privacy claim and does not count people or report RF activity levels.
- Academic crowd counting by hashing probe-request MACs: snippet only, no source page opened.

Setup and calibration pain seen across these: per-node, per-device-type calibration (ESPresense), a still room needed for a baseline
(ESPectre), gain as a recurring trap whose method differs by install (ADS-B), and ID and entity churn from discovery (rtl_433). No
calibration coverage was found for PPM, gain or sample-rate quirks in the Gqrx README or the OpenWebRX Setup Guide.

Where SignalWeave differs or is behind (inference, not measurement):
- Different: none of the products opened emits aggregate-only, identifier-free RF activity events with a tested identifier-shape check. This rests on one search round, so absence of a product here is weak evidence.
- Behind on setup: PiAware is flash, plug in, claim; Ultrafeeder is five steps; SignalWeave's Pi quick start takes about 45 minutes, with no user test comparing them.
- Behind on ecosystem: no Home Assistant add-on or SD image for SignalWeave's radio path.

### 1.4 Fleet, enrolment and updates

| Product | Setup effort | Pricing | Top complaints |
|---|---|---|---|
| [balenaCloud](https://balena.io/pricing) | Flashing flow not verified. | Free to 10 devices (hard cap); Prototype $159/mo for 30 devices; offline devices still count. | Cost scales steeply for a small fleet; no LAN-only mode seen in pages opened. |
| [Mender](https://mender.io/pricing) | Whole-disk A/B updates need a Mender-enabled image; Pi 3B/B+ and 4B image documented ([blog](https://mender.io/blog/ota-updates-raspberry-pi)); Pi 5 unconfirmed. | Open source free; hosted Basic $34/mo for up to 50 devices (device-limit tiers, not per-device); Professional $291/mo for 250. | No complaints gathered. Phased rollouts and audit logs are Enterprise only. |
| [Tailscale auth keys](https://tailscale.com/kb/1085/auth-keys/) | One command on the device after the operator creates a key and ACL tags. Keys expire in 1 to 90 days; docs warn about reusable keys. | Not checked | A forum thread says a node already logged in ignores a new key ([forum](https://forum.tailscale.com/t/authkey-connection-issue/1093), not confirmed against docs). |
| [ESPHome](https://esphome.io/changelog/2026.7.0/) | USB first flash, then OTA. | Free | "Update All" leaves devices offline ([thread](https://community.home-assistant.io/t/cant-get-esphome-devices-to-update-firmware/593767?page=2), snippet); no easy firmware rollback ([thread](https://community.home-assistant.io/t/esphome-possibility-to-revert-to-previous-firmware-after-upgrade/833751)). The 2026.7.0 changelog was read in full and has no queue-for-offline-device entry. |
| [Zigbee2MQTT](https://www.zigbee2mqtt.io/guide/usage/pairing_devices.html) | Press permit-join in the UI; 254 s window by default, closable early. | Free | Devices that never appear with nothing in logs ([thread](https://community.home-assistant.io/t/aqara-p2-wont-pair-with-sonoff-zigbee-3-0-usb-dongle-plus-e-on-zigbee2mqtt/1013541), snippet; the thread may concern a Matter-only device). |
| [Home Assistant Supervisor](https://www.home-assistant.io/blog/2020/09/16/supervisor-joins-the-party/) | Mostly 2020-era sources; 2024 to 2026 flow not verified. | Free | Onboarding and update stalls ([tag listing](https://community.home-assistant.io/tag/supervisor/105), not opened). One instance, no multi-node fleet management found. |

### 1.5 Privacy-preserving analytics and presence

| Product | Setup effort | Pricing | Top complaints |
|---|---|---|---|
| [Dor](https://www.getdor.com/pricing) | Door-frame mount; no install steps on page. | $150/mo ($135 annual) plus $300 hardware per door; hourly dashboard refresh. | None found. Anonymity claims are vendor self-reports ([blog](https://www.getdor.com/blog/2026/07/13/gdpr-compliant-people-counter/)). |
| [Density](https://density.io/competitors/butlr) | Self-installable per vendor page. | $ tiers on vendor page; third-party figures ([vizologi](https://vizologi.com/5-best-camera-free-occupancy-sensors-for-offices/)) unconfirmed. | Only vendor claims. |
| Butlr | Installer needed per Density's page (competitor claim). | Custom | Battery life claim is secondhand. |
| mmWave presence in Home Assistant (LD2410, Everything Presence, Aqara) | High: hand-tuned distance, dwell, ignore regions ([thread](https://community.home-assistant.io/t/how-do-you-keep-mmwave-presence-sensors-from-firing-on-the-dog/1019053)). | Hardware only | A dog keeps triggering "occupied" despite tuning (same thread); firmware causing ghost triggers ([FP300](https://community.home-assistant.io/t/aqara-fp300-ghost-false-pir-triggers/986732), confirmed: false PIR triggers after a firmware version). |
| [HA Bayesian sensor](https://www.home-assistant.io/integrations/bayesian/) | Needs hand-estimated probabilities; no automatic baseline (confirmed in review). | Free | Fusion workaround leans on phones or BLE tags. |

### 1.6 Where SignalWeave is different and where it is behind

Different (some of this is inference, flagged):
- Local-first, no subscription, no external calls by default, which matches stated user wants ([Wyze thread](https://forums.wyze.com/t/wyze-is-good-but-not-enough/332481), one user) and contrasts with Scrypted's reported billing contact and cloud-first commercial products.
- No identity features by rule; Viseron and Frigate 0.16 ship face and plate recognition ([idtechwire](https://idtechwire.com/frigate-0-16-adds-facial-and-license-plate-recognition-to-open-source-nvr/)). Ring carves out regions for face features ([Ring](https://ring.com/protect-plans)). Our stance is a stated feature, not a gap.
- Alert grouping, "unusual for this hour" and baselines are paid at Ring (Pro tier); SignalWeave already computes baselines locally. Whether any other product offers longitudinal analytics, RF awareness or cross-sensor fusion was not searched; absence of evidence only.
- Cross-sensor corroboration (camera plus RF aggregate) as a false-positive reducer is our inference; none of the pages read describe it.

Behind (from AGENTS.md and the repo review, not market sources):
- Setup is a multi-stage manual path (docs/DEPLOYMENT.md, "not run as written"); mature products have browser onboarding or a one-line join.
- No in-dashboard zone editing parity with Frigate (masks absent by ADR-0010), no named presets, no live tuning feedback.
- SDR is experimental; the arm64 image builds in GitHub CI under QEMU (2026-12-16) but nothing has been run from it, and the CI workflow has run green on GitHub.
- Health is a bare word per sensor; no grouped "needs attention" view; no push channel.

### 1.7 Could not verify (market)

- Blue Iris vendor page; Frigate, ZoneMinder, Shinobi, Viseron pricing (not researched).
- Home Assistant camera integrations; Viseron masks and zones; ZoneMinder zone UX; Shinobi detection.
- Most GitHub and forum links are known from titles or snippets only.
- Scrypted current pricing; Arlo and Verkada official pricing; Tom's Guide amounts; Eufy cloud-upload claim.
- Onboarding flows for Ring, Arlo, Verkada, UniFi, Reolink, Eufy; Ubiquiti help (403).
- balenaCloud flashing flow and any LAN-only mode; Mender on Pi 5; Tailscale pricing; ESPHome adoption and Improv.
- Consent UX for presence detection in any product; seasonality or weather correction in any product; Xovis; Butlr primary docs.
- Cross-sensor fusion in any product: not searched. RF pass: pricing for most tools, complaints for SDR++, room-assistant and Electrosense, Kismet GitHub issues, and the academic MAC-hashing papers (snippets only).

## 2. UX findings per friction point

### 2.1 First run and enrolment
Patterns:
- Short browser onboarding, optional steps deferred ([HA onboarding](https://www.home-assistant.io/getting-started/onboarding/)).
- Discovery list for one-click confirmation, with a manual host fallback and a "what can I see" diagnostic ([HA zeroconf](https://www.home-assistant.io/integrations/zeroconf/); the page documents VM/macvtap multicast failures; VLANs are not mentioned there).
- Wizard first, config file as escape hatch ([ESPHome](https://esphome.io/guides/getting_started_hassio/)).
- Side-channel credential handoff to headless devices ([Improv Wi-Fi](https://www.improv-wifi.com/)).
- Time-boxed enrolment ([Zigbee2MQTT](https://www.zigbee2mqtt.io/guide/usage/pairing_devices.html)); one-off expiring keys ([Tailscale](https://tailscale.com/kb/1085/auth-keys/)).

Anti-patterns: generated admin password only in container logs ([Frigate](https://docs.frigate.video/guides/getting_started/)); multicast as the only path; requiring a config file before anything works.
Recommendation: make time to first useful data the target metric; one server command prints URL and one-time credential; Pi shows a pairing code; simulated source first. Inferences, not tested designs.

### 2.2 Zones and masks
Patterns: polygon drawn on the live frame, relative 0-1 storage, named zones ([Frigate zones](https://docs.frigate.video/configuration/zones)); prefer an inclusion zone over many masks ([masks](https://docs.frigate.video/configuration/masks)); few zones plus a sensitivity dial and a sensitivity-first fix order ([Ring](https://ring.com/support/articles/85pqb/Using-Camera-Motion-Zones)); typed temporal filters (loitering, inertia) instead of geometry tweaks.
Anti-patterns: hand-edited coordinates; over-masking; two overlapping concepts (privacy mask vs non-detection zone) with unclear docs ([Reolink blog](https://reolink.com/blog/security-camera-privacy-zones-vs-detection-zones/)); hard tiny zone limits; silent drift after the camera moves (Reolink advises retesting).
Gaps nobody was found to fill (unvalidated): in-editor live overlay (Frigate's is a separate debug view); suggested zones from observation. UniFi's "default is whole frame" is unconfirmed (help page 403).

### 2.3 Health and operations
Patterns: actionable-only "Repairs" list ([HA Repairs](https://www.home-assistant.io/integrations/repairs), [quality rule](https://contributors.home-assistant.io/core/quality-scale/repair-issues/)); cause plus context plus suggestion ([Supervisor 249](https://home-assistant.io/blog/2020/10/21/supervisor-249)); debounced state machine with No Data separate from Error ([Grafana](https://grafana.com/docs/grafana/latest/alerting/fundamentals/alert-rules/state-and-health/)); grouped notifications ([Grafana](https://grafana.com/docs/grafana/latest/alerting/fundamentals/notifications/group-alert-notifications/)).
Anti-patterns: bare "unhealthy" ([HA forum](https://community.home-assistant.io/t/your-installation-is-unhealthy-help-needed/473926)); notifying on the first failed poll or per sensor when a node is down; mapping No Data to "keep last state"; issues the user cannot act on.
Self-healing is not evidenced by these sources; any auto-restart is our own design and must be logged.

### 2.4 Tuning
Patterns: live-adjusted sliders on the real view ([Frigate motion tuner](https://docs.frigate.video/configuration/motion_detection/)); layered knobs with stated tradeoffs and masks as last resort ([object filters](https://docs.frigate.video/configuration/object_filters)); plain-language sensitivity ends naming their cost ([Reolink](https://support.reolink.com/articles/37510518506777-How-Sensitivity-Settings-Work-for-Perimeter-Protection-Smart-Event-Detection)); review triage ([Frigate review](https://docs.frigate.video/usage/review)).
No shipped auto-calibration from a learning period was found; feedback loops in cited products are slow and cloud-leaning. Any observe-then-propose mode is experimental and must ask for confirmation.

### 2.5 Alerts
Patterns: group wait, group interval, repeat interval; defaults 30 s, 5 min, 4 h ([Grafana](https://grafana.com/docs/grafana/latest/alerting/fundamentals/notifications/group-alert-notifications/)); notify only on the top tier with a per-source cooldown ([Frigate](https://docs.frigate.video/configuration/notifications)); priority and quiet hours with bounded escalation ([Pushover](https://pushover.net/api#priority), a cloud service, so a pattern source only); specific messages, auto-clear, snooze ([NN/g](https://www.nngroup.com/articles/smart-home-notifications/)); inhibition when a root cause is already alerting ([Grafana](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/inhibition-rules/)).
Anti-patterns: one global cooldown starving quiet sources; inhibition that silently hides issues (keep a visible suppressed count).
No data on digest cadence, open rates or default quiet hours; those are design judgement.

### 2.6 Consent and privacy controls
Patterns: opt-in toggle, activity log and fixed 60-day auto-delete with "delete all" ([Google Home](https://support.google.com/googlehome/answer/10000312)); named privacy levels with an irreversibility warning ([Pi-hole](https://docs.pi-hole.net/ftldns/privacylevels/)); persistent sensing indicator ([Android](https://source.android.com/docs/core/permissions/privacy-indicators), indicators only; a 24 h timeline claim was not confirmed on that page); manual hardware off ([Ring shutter](https://www.digitaltrends.com/home/ring-indoor-cam-gets-privacy-shutter/), 2023).
Anti-patterns: one switch that misses a store ([Pi-hole thread](https://discourse.pi-hole.net/t/disable-query-logging-does-not-stop-all-logging/13300)); retention that covers only part of the data; silent early deletion under disk pressure (Frigate removes the oldest recordings regardless of retention settings when space is low, [record docs](https://docs.frigate.video/configuration/record)); irreversible anonymisation not announced.
No consumer example of a notice for passive sensing in shared spaces was found; the login-free notice page is our own idea.

## 3. Verified design proposals per roadmap area

Method: 50 proposals were reviewed against sources and AGENTS.md rules. Statuses: **ok** (passed), **revised** (a source claim was removed or reworded as the reviewer's fix says; design unchanged), **dropped** (rules failed, or the fix is a different design). **5 proposals were dropped**, 20 are revised, 25 passed as written. Effort S/M/L. "Needs": SW software-only, HW needs hardware, OWN needs owner decision.

### 3.1 Onboarding (8 proposals, 0 dropped, 6 revised)

| ID | Proposal | Effort / needs | Status and notes |
|---|---|---|---|
| onboarding-1 | `signalweave init` on the server: detects LAN address, generates secrets with right SANs, starts stack, prints URL, one-time admin credential and CA path in the installer output. Idempotent. | M / SW | ok. Needs compose smoke scripts. |
| onboarding-2 | Time-boxed "Add edge node" window with short pairing code; single-use token; explicit replace prompt for existing node ids. | L / OWN | revised: the Tailscale "ignores a new key" gotcha removed (forum thread only). Needs ADR and threat-model entry (rogue Pi during window). |
| onboarding-3 | Edge finds server via mDNS advertising name, port and cert fingerprint only; manual host fallback; visibility report. | M / OWN | revised: cite only the VM/macvtap failure. mDNS opt-out; review the zeroconf dependency. |
| onboarding-4 | Pi installer probes hardware, writes `edge.toml`, sets up venv, env file and systemd unit. | M / HW | ok. Enumerate only, receive-only; simulated sensors stay labelled. Needs a real Pi run. |
| onboarding-5 | Start new nodes on labelled simulated adapters; enable real sensors one by one; soak test becomes optional. | S / SW | revised: Frigate "restart gap" claim removed; design judgement. Simulated and real data must never be confusable (`provenance.synthetic` badge). |
| onboarding-6 | Per-node health card with closed reason codes and first-run checklist. | M / SW | revised: cite Repairs only for actionable items; Z2M thread removed. Codes go in `privacy.py` with a test and EVENT-SCHEMA.md. Merged with health-ops-1. |
| onboarding-7 | Dashboard revoke and rotate with per-node result and certificate-expiry warning. | M / OWN | revised: ESPHome evidence reworded (manual revert is hard). Gives the API power over broker and secrets, so needs owner approval and ADR; consider CLI-only first. Do not deliver secrets over the command channel (see dropped rf-and-fleet-2). |
| onboarding-8 | Saved profile file replaces setup flags; derived defaults. | S / SW | revised: Blue Iris "drop-off" claim removed. Config validation stays in `config.py`. |

### 3.2 Camera setup (9 proposals, 2 dropped, 4 revised)

| ID | Proposal | Effort / needs | Status and notes |
|---|---|---|---|
| camera-setup-1 | "Check camera": 60 s guided walk test with fixed-template verdict, reusing `camera_report.py`. | M / SW | ok (reword Reolink cite to "retest after changes"). Labelled one scene, one trial; never "proven". |
| camera-setup-2 | Single 3-step sensitivity control mapped to threshold, min_hits, timing. | M / OWN | **dropped**: ADR-0010 limits pushes to adapter on/off and zones; needs an owner-approved ADR amendment first. Revisit after that decision. |
| camera-setup-3 | Suggested zones and static-object ignore areas from a 5-minute coarse grid. | L / SW | ok. Grid in memory only, never persisted or published; experimental. |
| camera-setup-4 | Zone presets (Doorway, Driveway, Yard, Whole view), click-to-close editor, prefilled names. | S / SW | revised: UniFi default claim removed. Presets are design judgement. |
| camera-setup-5 | Live track overlay inside the zone editor. | M / SW | revised: stays opt-in and off by default (docs/PRIVACY.md); boxes pass masks; document the new surface in PRIVACY.md. |
| camera-setup-6 | One-tap right/wrong feedback and threshold suggestions. | M / OWN | **dropped**: Frigate FAQ describes cloud submission, not what was claimed; also new stored feedback type needs owner decision on retention. See analytics-alerts-6 for the same idea. |
| camera-setup-7 | Plain-language "why no event?" lines on the camera card. | S / SW | revised: cite HA Repairs for actionable items only. |
| camera-setup-8 | Camera-moved check using a coarse brightness fingerprint. | M / HW | revised: only the Reolink retest cite kept. Experimental; needs a real camera trial. |
| camera-setup-9 | Camera preflight in the quick start; simulated camera first; 10 s frame-rate probe. | S / SW | ok. The probe result is not a benchmark. |

### 3.3 Health and operations (10 proposals, 0 dropped, 3 revised)

| ID | Proposal | Effort / needs | Status and notes |
|---|---|---|---|
| health-ops-1 | "Needs attention" panel: stable issue ids (node+sensor+cause), fixed-template text, one fix step, ignore, auto-clear; new closed `cause` key. | M / SW | ok. |
| health-ops-2 | Debounced state machine; silent vs error; one "node offline" item suppressing its sensors with visible count. | M / SW | ok. Test with injected clock via `seconds_since`. |
| health-ops-3 | Bounded restarts of a failed adapter, recorded as an issue. | M / SW | ok. Short ADR; do not restart while a driver call is outstanding; real-hardware success needs a measurement before any claim. |
| health-ops-4 | Local-first grouped notifications, quiet hours, bounded critical reminders; default dashboard-only. | M / OWN | ok. Delivery to LAN targets only; any cloud channel (Pushover, ntfy) is an owner decision. |
| health-ops-5 | Maintenance and "off by hand" mode; clean-shutdown marker (`shutdown` boolean key). | S / SW | ok. |
| health-ops-6 | Per-node results for settings pushes; queue offline nodes; revert if node not healthy. | M / SW | revised: ESPHome queue claim removed. The 24 h TTL is already allowed; sequence is timestamp-based so replay protection holds, but write the ADR note. |
| health-ops-7 | Version and skew display; operator-run LAN update script with rollback. | L / OWN | revised: Mender restated as device-limit tiers ($34/mo up to 50). Arm64 path stays experimental. |
| health-ops-8 | 24 h per-sensor strip and "what can I see" diagnostic for silent nodes. | M / SW | revised: Android 24 h timeline claim removed; timeline is design judgement. |
| health-ops-9 | Read-only preflight in quick start; storage and backlog card. | S / SW | ok. |
| health-ops-10 | Verdict-based proposals for longer stale windows, nothing auto-applied. | M / OWN | ok. Experimental. |

### 3.4 Analytics and alerts (8 proposals, 0 dropped, 2 revised)

| ID | Proposal | Effort / needs | Status and notes |
|---|---|---|---|
| analytics-alerts-1 | Weekly plain-language digest card; optional LAN MQTT publish. | M / SW | ok. |
| analytics-alerts-2 | Render hour-of-week baseline; "unusual for this hour" with expected range. | M / SW | ok. Experimental until checked on real data. |
| analytics-alerts-3 | Learning-progress card replacing "needs 3 earlier same weekdays". | S / SW | ok. |
| analytics-alerts-4 | Three-tier notifications (critical, notable, info), quiet hours, one local channel. | L / OWN | ok. Blocking owner decision: whether any third-party push is ever allowed. Same notifier as health-ops-4; build once. |
| analytics-alerts-5 | Outage-aware anomalies: demote false "low" days to "low, data gap". | M / SW | ok. |
| analytics-alerts-6 | One-tap "normal"/"snooze"/"mute"; suggested threshold changes. | L / OWN | revised: "slow and verified" Frigate+ claim removed; tuner described as live-adjust only; replay preview is design judgement. |
| analytics-alerts-7 | Richer `/metrics` and Home Assistant MQTT discovery bundle. | M / SW | revised: wrong Z2M citation removed; HA MQTT discovery docs were not read, so the pattern is unsourced here. |
| analytics-alerts-8 | Baseline drift warning after config changes. | M / SW | ok. Experimental. |

### 3.5 Privacy and consent (7 proposals, 1 dropped, 2 revised)

| ID | Proposal | Effort / needs | Status and notes |
|---|---|---|---|
| privacy-consent-1 | Dashboard-driven presence enrolment window. | L / OWN | **dropped**: a remote command that starts collection would let a hijacked admin login or stolen broker credential begin tracking neighbours, which ADR-0010 prevents by keeping privacy settings on the node. The safe subset (dashboard shows status and withdraws) is covered by privacy-consent-6. |
| privacy-consent-2 | Consent that expires (30/90/365 days) with versioned fixed notice and renewal card. | M / SW | ok. Only a version label and dates, no free text. |
| privacy-consent-3 | Persistent "what is sensed" banner, 24 h counts timeline, "pause all". | M / SW | revised: cite Android for indicators only; LED complaint claim removed. |
| privacy-consent-4 | Three retention levels with per-store cards, preview of deletion, "purge now". | M / SW | revised: Frigate wording corrected (continuous recording off by default; oldest recordings deleted when space is low regardless of settings). Never longer than existing caps. |
| privacy-consent-5 | Login-free local notice page, off by default. | S / OWN | ok. LAN only; test that it never lists labels, zone names or addresses. |
| privacy-consent-6 | "Forget this person" across every store, with checklist and tombstone. | M / SW | ok. Soften Google Home wording on who can delete. |
| privacy-consent-7 | First-run screen: all sensing off until confirmed. | M / OWN | ok. Changes quickstart defaults. Status text only from registry and HARDWARE-BENCHMARKS.md. |

### 3.6 RF and fleet (8 proposals, 2 dropped, 3 revised)

| ID | Proposal | Effort / needs | Status and notes |
|---|---|---|---|
| rf-and-fleet-1 | Add-node window with one-time pairing code. | L / OWN | ok. Duplicate of onboarding-2; plan it once. |
| rf-and-fleet-2 | One-click rotate/revoke that pushes new credentials over the command channel. | M / OWN | **dropped**: ADR-0010 lists credentials as not pushable. A descoped version (revoke, ACL removal, expiry warning, out-of-band delivery) lives in onboarding-7. |
| rf-and-fleet-3 | Needs-attention panel grouped by node. | M / SW | ok. Duplicate of health-ops-1. |
| rf-and-fleet-4 | Guided SDR first run: probe, safe-rate pick, calibration. | M / HW | revised: the wizard writes the node-local config; it does not push rate or gain remotely. "Uncalibrated" clears only when a reference level is entered. Experimental. |
| rf-and-fleet-5 | Learned RF baseline with plain-language unusual cards. | M / SW | revised: NN/g citation removed (does not describe those features); design judgement. |
| rf-and-fleet-6 | GPS zero-config and clock quality. | M / HW | ok. Experimental until PI-CHECKLIST B7 is measured; rounding precision needs an ADR line. |
| rf-and-fleet-7 | Per-node push results with longer queue and rollback. | M / OWN | **dropped**: ESPHome claim false; longer queue lengthens the replay window and needs an ADR amendment. The safe part is health-ops-6. |
| rf-and-fleet-8 | Preflight in the join flow; faster node-conflict detection. | S / SW | revised: only the preflight part kept. Reject-at-connect would amend ADR-0016 and is dropped; it is not specified well enough to judge. |

### 3.7 Dropped (5) at a glance

camera-setup-2 (needs ADR-0010 amendment), camera-setup-6 (source wrong, new feedback store), privacy-consent-1 (remote start of collection), rf-and-fleet-2 (credential push), rf-and-fleet-7 (source wrong, replay window). Each can return if the owner approves the stated ADR change.

## 4. Prioritised plan for the remaining roadmap

Ordering is by (user friction removed) / effort. Friction is judged from the repo's current state (README-level setup path in DEPLOYMENT.md, bare health words, pull-only analytics). These are judgements, not measurements. Overlapping proposals are merged into workstreams (W).

### 4.1 Software-only, now

Status: W2 built (2026-12-17, branch feature/w2-simulated-first-run; see BACKLOG.md for what was verified and how).

| Rank | Workstream | Merges | Effort | Friction removed | Depends on |
|---|---|---|---|---|---|
| 1 | W1 Needs-attention panel with closed cause codes, debounce, node-level grouping | health-ops-1, -2, onboarding-6, rf-and-fleet-3 | M | High: replaces log reading for every failure | New closed `cause` key in `privacy.py` with a test and EVENT-SCHEMA.md |
| 2 | W2 Simulated-first first run and learning-progress card | onboarding-5, analytics-alerts-3 | S | High: data in minutes; explains empty analytics | None |
| 3 | W3 Server `init` command and read-only preflight | onboarding-1, health-ops-9, rf-and-fleet-8 (preflight only), camera-setup-9 | M | High: replaces the 5-stage manual path | Compose smoke scripts |
| 4 | W4 Maintenance and off-by-hand mode | health-ops-5 | S | Medium: removes self-inflicted alert storms | W1 |
| 5 | W5 Zone presets and walk test | camera-setup-4, -1, -7 | S to M | Medium to high for camera users | W1 for card text |
| 6 | W6 Render hour-of-week baseline, digest, outage-aware anomalies | analytics-alerts-2, -1, -5 | M each | Medium | W2 |
| 7 | W7 Privacy surface: banner, retention levels, expiring consent, forget | privacy-consent-3, -4, -2, -6 | M each | Medium: transparency without decisions | None |
| 8 | W8 Saved setup profile | onboarding-8 | S | Medium | W3 |
| 9 | W9 Per-node push results and revert | health-ops-6 | M | Medium | ADR note on replay |
| 10 | W10 Live overlay, suggested zones | camera-setup-5, -3 | M, L | Medium, experimental | W5 |
| 11 | W11 Metrics, HA bundle, drift warning, learned RF baseline, restart supervisor | analytics-alerts-7, -8, rf-and-fleet-5, health-ops-3, -8 | M | Lower | W1 |

### 4.2 Needs hardware

- Pi installer with probing and systemd unit (onboarding-4): needs a real Pi run.
- Guided SDR first run (rf-and-fleet-4): needs a radio; stays experimental, known bladeRF caveats apply (AGENTS.md).
- GPS zero-config (rf-and-fleet-6): needs a receiver; gpsd adapter has never met one.
- Camera-moved check (camera-setup-8): needs a real camera to tune the threshold.
- Any "works on the Pi" statement from the above needs a recorded entry in research/HARDWARE-BENCHMARKS.md before it is called proven.

### 4.3 Needs owner decision

| Decision | Items | Why |
|---|---|---|
| Pairing and enrolment trust model (ADR) | onboarding-2 (= rf-and-fleet-1), onboarding-7 | New trust step and privileged API power |
| mDNS advertisement allowed, opt-out | onboarding-3 | New broadcast surface |
| Notification delivery: LAN only, or any cloud push | health-ops-4, analytics-alerts-4 | Default is no external calls |
| Feedback storage and retention; ADR-0010 vocabulary | analytics-alerts-6, health-ops-10, and the dropped camera-setup-2 and -6 | New stored data and wider push surface |
| Update strategy and arm64 | health-ops-7 | Arm64 image only built in CI under QEMU, never run |
| Unauthenticated notice route; first-run defaults | privacy-consent-5, -7 | Changes access and out-of-box defaults |

### 4.4 First three things to build

1. **W1, the Needs-attention panel** with closed cause codes, debounce and node grouping. Highest friction removed (every failure currently needs a log), needs no hardware or decision, and W4, W5 and notifications reuse it.
2. **W2, simulated-first first run plus the learning-progress card.** Smallest effort; a new operator sees data in minutes and knows whether analytics is working. Keep every simulated event `provenance.synthetic = true` and badged.
3. **W3, server `init` command with preflight.** Removes the largest setup cost. It must pass the compose smoke scripts, and the first admin credential is printed to the operator's terminal, not buried in container logs.

### 4.5 Dependencies in brief
W1 before W4, W5 card text, W11. W3 before W8. W2 before W6. Owner decisions on notification delivery gate the notifier shared by health-ops-4 and analytics-alerts-4. Hardware items wait for the Pi bring-up (see the Pi checklist).

## 5. Risks and open questions

- Sources: many cited pages were seen only as titles or snippets, so complaint details may differ. The market pass for RF returned nothing.
- Scope creep through merging: three proposals describe the same panel and two the same enrolment window; building them separately would duplicate work.
- Closed-list discipline: every new cause code, state and reason must be a fixed list with a test in `privacy.py` and EVENT-SCHEMA.md; free-text reasons would break the metadata rule.
- Trust boundaries: the dropped proposals all touched ADR-0010 (remote commands cannot start collection or move credentials). Any future version needs an explicit ADR and owner approval.
- Defaults vs honesty: simulated-first onboarding risks operators believing the system is sensing for real; the badge and a plain "now enable the radio" step must be unmissable.
- Auto-restart and learned thresholds are our own designs without shipped precedent in the sources; mark experimental.
- Dashboard work needs `tests/dashboard_smoke.py` runs (Playwright), and compose or two-host tests after transport or secrets changes.
- Open: Is mDNS acceptable? Is any cloud push ever allowed? Should the pairing window exist at all, or is a CLI-only token enough for one to few nodes? Who should be allowed to delete household presence history? Is a notice page acceptable as an unauthenticated route?
- Not evidenced anywhere: measured time-to-first-data, alert fatigue rates, digest cadence, quiet-hours defaults. Choose defaults, then measure on the owner's own site.

## Proposed update to ROADMAP.md (not applied)

Replaced by the roadmap of 2026-12-23. Most of this table has been built since.

Add a "Friction removal" track after the phase table:

| Item | Status | Needs |
|---|---|---|
| Needs-attention panel with closed cause codes, debounce, node grouping | Next | Software |
| Simulated-first first run; learning-progress card | Next | Software |
| Server `init` command and preflight | Next | Software |
| Maintenance mode, zone presets, walk test, baseline render and weekly digest | Planned | Software |
| Privacy surface (banner, retention levels, expiring consent, forget) | Planned | Software |
| Pi installer, SDR first run, GPS zero-config, camera-moved check | Planned | Hardware |
| Pairing window, mDNS, notifications, update strategy | Blocked | Owner decision |

Also amend Phase 1 to say device discovery and udev rules fold into the Pi installer, and Phase 4 to say seasonality rendering is software work that does not wait for hardware.
