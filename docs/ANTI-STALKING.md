# Anti-stalking detection and visualization tool suite

For somebody who wants to know whether they are being watched or tracked, and to keep a record they can hand over.
It is meant for trackers other than the ones that phones already warn about.

**If you are in danger, call the emergency services.** A stalking or victim support service can help you plan for your
safety. Nothing here replaces them, and a finding of nothing does not mean that you are safe.

## What it does not do

- It does not say who is following you.
- It does not recognise a phone, a car or a tracker that it has met before.
- It does not decide that anything is "following" you or "does not belong".
- It does not capture, store or compare IMSI, IMEI, MAC, Bluetooth or tyre sensor identifiers of devices that are not
  registered as yours, not even as hashes, and it does not accept them from another tool.

The reason: a system that can do those things for a person who is followed can do them to anybody who passes by. The
rules are in [AGENTS.md](../AGENTS.md) and [PRIVACY.md](PRIVACY.md), and are tested in the code.

## What it does

| Part | What you get | State |
|---|---|---|
| Activity | People, vehicles and animals counted by zone and line; how strong radio bands are, and when one is louder than usual | Built. The radio part is experimental and its accuracy is not measured |
| Your own devices | "Home" or "away" for devices that you registered | Built; only devices on your local network |
| Unrecognized device | "Something that is not registered is on your network", with nothing about it | Planned |
| Moving or standing | A box in a car notices that it moves and changes what its sensors do | Planned |
| Sweep | A signal strength meter to search your car and belongings for something that transmits | Planned, experimental |
| Timeline | Movement, radio activity, counts and your devices side by side | Planned |
| Handover | One file with the records of a period, checksums and notes in plain words | Planned. CSV export and reports are built |

"Planned" means that it is not there yet.

## What a sweep can and cannot find

A sweep measures how strong the signal is, not what it says or who sends it.

- A tracker can be silent for hours and will not show while it is.
- A logger that records and never transmits does not show at all.
- Phones, car keys, tyre sensors and buildings nearby show too.

## Other ways to look

- **Phone warnings.** Current iPhones and Android phones warn about some kinds of Bluetooth tracker. Apple's *Tracker
  Detect* and the open source app *AirGuard* let an Android phone search. They know the kinds they were made for only.
- **Look.** Wheel wells, bumpers, under seats, the boot, the diagnostic socket under the dashboard, the power outlets,
  and inside bags and gifts. A workshop can lift the car.
- **The police.** If you find a device, photograph it where it is and ask them before you touch or remove it: it can be
  evidence, and removing it can tell whoever placed it.

## Keep a record

Write down, the same day: date and time, place, what you saw, who else saw it, and keep photos unchanged. A pattern of
dated notes is often what a report needs.
