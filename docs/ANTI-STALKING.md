# Anti-stalking detection and visualization tool suite

For somebody who wants to know whether they are being watched or tracked, and to keep a record they can hand over.
It is meant for trackers other than the ones that phones already warn about.

**SignalWeave does not detect trackers by itself.** The sweep helps you search, is experimental and was never tried with a
tracker.

**If you are in danger, call the emergency services.** A stalking or victim support service can help you plan for your
safety. Nothing here replaces them, and a finding of nothing does not mean that you are safe.

## If you find a tracker

It may still be telling somebody where it is, and so where you are.

- **Do not take it home, to a shelter, to an advocate or to any place that has to stay secret.** If you already drove
  there, tell the people there.
- If you feel unsafe, go to a police station or a busy public place first, and contact the police and a support service
  from there.
- Photograph it where it is. Ask the police before you remove or disable it: it can be evidence, and whoever placed it
  may notice.

## What it does not do

- It does not say who is following you.
- It does not recognise a phone, a car or a tracker that you did not register, however often it has been near. A bounded,
  inspectable review-window association probability from accepted selector observations is a separate experimental
  correlation rule ([North Star §7](NORTH-STAR.md#same-person-association-experimental), [ADR-0058](ARCHITECTURE.md#adr-0058)), not a persistent identity.
- It does not decide that anything is "following" you or "does not belong".
- It does not keep or send the identifiers of devices that are not registered as yours, and builds no history of any
  one of them. If you turn it on, it records when there were some, and how many. It takes no identifiers from another tool: known identifier fields, MAC addresses written with colons or
  dashes and numbers of 14 to 16 digits are refused. A value written another way can get through
  ([limits](PRIVACY.md)). The server's own audit log does keep the network (IP) address of whoever signs in, fails to
  sign in or uses an access token.

One thing does look at other devices: the sensor for your own devices reads the list of addresses on your local
network, compares each with your registered ones by a keyed hash, and discards the rest at once. If you turn it on, it keeps how
many there were.

The experimental association rule may link accepted selector observations with a person or vehicle
within a review window, but creates no persistent identity or identity graph and remains lab-first in
production profiles that retain no raw identifiers. It never states that a selector proves identity or
that anyone followed you.

The reason for these limits: a system that can follow other people's devices for a person who is followed can follow
anybody who passes by. The rules are in [AGENTS.md](../AGENTS.md) and [PRIVACY.md](PRIVACY.md).

## What it does

"Experimental" means built and not proven; "hardware-dependent" means it rests on the hardware you use.

| Part | What you get | State |
|---|---|---|
| Camera counts | People, vehicles and animals by zone and line | Experimental, hardware-dependent |
| Radio levels | How strong the bands are that the radio is set to (as the installer sets it up: only one narrow band at 915 MHz, so it does not cover Wi-Fi, Bluetooth or the mobile phone bands) | Experimental, hardware-dependent, not calibrated |
| "Louder than usual" | A comparison with earlier weeks, for an operator or a token through the programming interface; the dashboard does not show it. Needs 7 days of usable readings | Experimental |
| Your own devices | "Home" or "away" for devices that you registered, on your local network. A sleeping phone can read as away | Experimental |
| Unrecognized devices | When something that you did not register was on a node's network, how many at once, and where the node was; nothing about which ([how](DEPLOYMENT.md#devices-you-did-not-register-experimental)) | Experimental; tried with made-up tables only |
| Moving or standing | A box in a car notices that it moves and changes what its radio does ([how](DEPLOYMENT.md#a-node-in-a-car-experimental)) | Experimental, hardware-dependent; not tried on the road |
| Sweep | A signal strength meter to search your car and belongings for something that transmits ([how](DEPLOYMENT.md#sweep-search-your-car-and-belongings-experimental)) | Experimental, hardware-dependent; never tried with a tracker |
| Timeline | Movement, radio levels, counts and your devices side by side ([how](DEPLOYMENT.md#timeline-experimental)) | Experimental; tried with made-up data only |
| Records | CSV export, reports, and a handover bundle (admin: **Admin**, **Export or delete**, **Handover bundle (zip)**; [details](DEPLOYMENT.md#event-history-times-and-exports)) | Experimental |

"Planned" means that it is not there yet.

**To get the Scan button** (experimental): install the node with `--remote-settings`, then give the radio a fixed gain:

```sh
python3 scripts/pi_deploy.py sensor use sdr sdr --set gain_db=30 --host user@<pi>
```

This writes the radio's settings anew: bands, a driver or a `driver_root` that you set yourself have to be given again. Then open
**Radio**, choose your country and press **Scan**.

## What a sweep will and will not find

A sweep measures how strong the signal is, not what it says or who sends it.

- It hears only the bands listed for the country you pick, or those you set yourself. The list may be incomplete, and
  satellite, 315 MHz, 5 GHz and much else are not on it ([what is](DEPLOYMENT.md#sweep-search-your-car-and-belongings-experimental)).
- It can miss a short burst, or one that hops, between two readings.
- A tracker can be silent for hours and will not show while it is.
- A logger that records and never transmits does not show at all.
- Phones, car keys, tyre sensors and buildings nearby show too.

## Other ways you can be tracked

No radio sweep shows any of these:

- **Software on your phone** that reports to somebody else (stalkerware).
- **Shared accounts and location sharing:** your Apple or Google account, a family plan, shared photos or maps.
- **The app of your car's maker**, if somebody else has access to it.
- **SignalWeave itself.** It records who of the registered devices is home, what the cameras count and, if asked, where
  the box is, when devices that are not registered were on its network, and, if set up in a car, when the box travelled (a viewer can infer this from the radio readings). Any account can see what the
  cameras count; an operator or admin account, such as that of whoever set it up, also sees who is home and where the box
  is. Alerts, access tokens and a
  Home Assistant connection can pass things on to somebody who has no account.

**Talk to a support service before you remove software, stop sharing or change accounts:** the other person may notice,
and that can put you in more danger. If your phone may be watched, search for help from a device that they cannot reach.

## Other ways to look

- **Phone warnings.** Current iPhones and Android phones warn about some Bluetooth trackers that travel with you while
  away from their owner. They need Bluetooth, location and notifications on, can take hours, may say nothing about a
  tracker whose owner is near you, and never warn about a GPS tracker on the mobile network. **No warning does not mean
  no tracker.** You can also search: the open source app *AirGuard* (Android and iPhone) and Apple's *Tracker Detect*
  (Android, only for trackers of Apple's Find My network).
- **Look.** Wheel wells, bumpers, under seats, the boot, the diagnostic socket under the dashboard, the power outlets,
  and inside bags and gifts. A workshop can lift the car.

## Keep a record

Write down, the same day: date and time, place, what you saw, who else saw it, and keep photos unchanged. A pattern of
dated notes is often what a report needs. SignalWeave deletes its records by itself (by default events and GPS after
90 days, presence and coarse radio spectra after 7), and an admin can delete them sooner, so export early. Its records
do not identify who is following you.
