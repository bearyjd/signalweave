"use strict";
// Times in a time zone, and the address of a view. Pure functions: no page, network or stored data.

const zoneFormats = new Map();
function zoneFormat(zone) {  // null: this browser does not know the zone, so its times are shown in UTC
  if (!zoneFormats.has(zone)) {
    let format = null;
    try {
      format = new Intl.DateTimeFormat("en-US", { timeZone: zone, hourCycle: "h23", year: "numeric", month: "2-digit",
        day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "longOffset" });
    } catch { /* unknown to this browser */ }
    zoneFormats.set(zone, format);
  }
  return zoneFormats.get(zone);
}

// "2026-03-29 03:15:00+02:00": with the offset, so that the hour that comes twice is not ambiguous. In UTC: "...Z".
function timeIn(t, zone) {
  const at = typeof t === "number" ? t : Date.parse(t);
  if (Number.isNaN(at)) return String(t);
  const format = zone === "UTC" ? null : zoneFormat(zone);
  if (!format) return new Date(at).toISOString().slice(0, 19).replace("T", " ") + "Z";
  const p = Object.fromEntries(format.formatToParts(at).map(({ type, value }) => [type, value]));
  return `${p.year.padStart(4, "0")}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}${p.timeZoneName.slice(3) || "+00:00"}`;
}

// The server's clock minus this device's, corrected by an answer: stamped `at` (to the second, by a stamp that may be a
// second old), read at `now` on this device, `waited` ms after it was asked for. It was stamped somewhere in that time,
// so an estimate that fits is kept: a slow answer does not move it, a clock that was really set does.
const skewAfter = (skew, at, now, waited) => Math.min(Math.max(skew, at - now), at + 2000 - (now - waited));

const dayIn = (t, zone) => timeIn(t, zone).slice(0, 10);
const realDay = (day) => /^\d{4}-\d\d-\d\d$/.test(day) && !Number.isNaN(Date.parse(day))
  && new Date(Date.parse(day)).toISOString().slice(0, 10) === day;
const addDays = (day, n) => new Date(Date.parse(day) + n * 86400000).toISOString().slice(0, 10);  // calendar days: no zone
// [first day, the day after the last]: the last 7 days, or the last 4 weeks (Monday to Sunday), that are over
const reportRange = (today, by) => {
  const until = by === "week" ? addDays(today, -((new Date(today).getUTCDay() + 6) % 7)) : today;
  return [addDays(until, by === "week" ? -28 : -7), until];
};
const dayName = (day) => new Date(Date.parse(day)).toLocaleDateString("en-GB",
  { timeZone: "UTC", weekday: "long", day: "numeric", month: "long", year: "numeric" });

// Fixed sentences from the server carry UTC times: the same sentence with the times in the zone shown.
const timesIn = (text, zone) => (zone === "UTC" ? text
  : text.replace(/\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?Z/g, (t) => timeIn(t, zone)));

// A view's address: "#/history?day=2026-03-03&zone=Porch". Only the names listed here are read back, and only values a
// person could have chosen; anything else in an address is ignored.
const clothingColors = ["black", "blue", "gray", "green", "orange", "purple", "red", "silver", "white", "yellow", "unknown"];
const FILTERS = ["day", "type", "zone", "node", "sensor", "source", "order", "upper_color", "lower_color"];
function addressOf(view, chosen, utc) {
  const q = new URLSearchParams();
  if (view === "History") for (const k of FILTERS) if (chosen[k]) q.set(k, chosen[k]);
  if (utc) q.set("tz", "utc");
  const text = q.toString();
  return `#/${view.toLowerCase()}${text ? `?${text}` : ""}`;
}
function placeOf(hash, views) {
  const [path, query] = hash.replace(/^#\/?/, "").split(/\?(.*)/s);
  const view = views.find((v) => v.toLowerCase() === path);
  if (!view) return null;
  const q = new URLSearchParams(query || ""), chosen = {};
  if (view === "History") {
    for (const k of FILTERS) {
      const v = q.get(k);
      const ok = k === "day" ? realDay(v || "") : k === "order" ? v === "desc" : k === "source" ? v === "real" || v === "simulated"
        : k === "upper_color" || k === "lower_color" ? clothingColors.includes(v)
        : v && v.length <= 128 && !/[\x00-\x1f\x7f]/.test(v);
      if (ok) chosen[k] = v;
    }
  }
  return { view, chosen, utc: q.get("tz") === "utc" };
}
