"use strict";
// Plain words for the internal names the server uses. Pure functions and fixed text: no page, network or stored data,
// and nothing a person typed. A name that is not here is shown as it is, as text.
// The table is JSON (tests/test_dashboard_names.py reads it, and fails when a registered event type, retention
// category, audit action or preset radio band has no words here).
const NAMES = {
  "event": {
    "gps.fix": "GPS position",
    "rf.band_power": "Radio level",
    "rf.spectrum": "Radio spectrum",
    "rf.sweep": "Radio sweep",
    "weather.observation": "Weather reading",
    "contact.state": "Door or window",
    "presence.enrolled_device": "Household presence",
    "presence.unrecognized": "Unregistered device",
    "vision.motion.detected": "Motion seen",
    "vision.vehicle.entered": "Vehicle arrived",
    "vision.vehicle.exited": "Vehicle left",
    "vision.person.detected": "Person seen",
    "vision.person.entered": "Person arrived",
    "vision.person.exited": "Person left",
    "vision.animal.entered": "Animal arrived",
    "vision.animal.exited": "Animal left",
    "vision.person.crossed_in": "Person crossed in",
    "vision.person.crossed_out": "Person crossed out",
    "vision.vehicle.crossed_in": "Vehicle crossed in",
    "vision.vehicle.crossed_out": "Vehicle crossed out",
    "vision.animal.crossed_in": "Animal crossed in",
    "vision.animal.crossed_out": "Animal crossed out",
    "vision.package.entered": "Package appeared",
    "vision.package.exited": "Package gone",
    "sensor.health": "Sensor check",
    "sensor.adapter": "Sensor description",
    "sensor.zones": "Camera zone",
    "sensor.lines": "Camera line or zone count",
    "sensor.view": "Camera view check",
    "sensor.option": "Choice for a sensor",
    "node.command": "Answer to a settings change",
    "node.status": "Node report",
    "node.software": "Versions on a node",
    "audit.privacy_drop": "Dropped by the privacy filter",
    "wireless.identifier_observed": "Wireless identifier"
  },
  "view": {
    "ok": "nothing found",
    "learning": "learning what it looks like",
    "not_checked": "cannot be checked",
    "dark": "too dark",
    "blocked": "looks blocked",
    "moved": "looks moved",
    "other_view": "looks different"
  },
  "category": {
    "ephemeral": "Very short-lived data",
    "short": "Short-term data",
    "standard": "Standard data",
    "long": "Long-term data",
    "audit": "The audit log of changes"
  },
  "band": {
    "wifi_2g4": "2.4 GHz band (WiFi, Bluetooth)",
    "ism_433": "433 MHz band (remotes, home sensors)",
    "ism_915": "915 MHz band (meters, home sensors)"
  },
  "level": {
    "minimal": "Shortest (minimal)",
    "standard": "Normal (standard)",
    "extended": "Longest (extended)"
  },
  "state": {
    "ok": "working",
    "recovered": "working again",
    "degraded": "failing some readings",
    "failed": "failed",
    "disabled": "switched off",
    "silent": "nothing heard",
    "unknown": "unknown"
  },
  "verdict": {
    "anomaly_high": "busier than usual",
    "anomaly_low": "quieter than usual",
    "unusual_high": "busier than usual",
    "unusual_low": "quieter than usual",
    "suppressed_incomplete_data": "not judged: data missing that day"
  },
  "audit": {
    "alert.delivery_changed": "Changed where alerts are sent",
    "alert.delivery_removed": "Removed the address alerts are sent to",
    "alert.mail_changed": "Changed how alerts are mailed",
    "alert.mail_removed": "Removed the mail server for alerts",
    "alert.mail_rule": "Chose whether an alert rule is mailed",
    "alert.mail_test": "Asked for a test mail",
    "account.added": "Made an account",
    "account.deleted": "Deleted an account",
    "account.limited": "Limited an account to the places it is given",
    "account.only_admin": "Made one account the only one that can sign in",
    "account.password": "Gave an account a new password",
    "account.places": "Changed the places that an account sees",
    "account.role": "Gave an account another role",
    "account.signed_out": "Signed an account out on every device",
    "account.unlimited": "Took the limit to places away from an account",
    "alert.delivery_rule": "Chose whether an alert rule is sent",
    "alert.delivery_test": "Asked for a test alert",
    "alert.quiet_changed": "Changed the quiet hours of alerts",
    "alert.rule_added": "Added an alert rule",
    "alert.rule_changed": "Changed an alert rule",
    "alert.rule_removed": "Deleted an alert rule",
    "attention.ignored": "Ignored an attention item",
    "attention.maintenance_ended": "Ended maintenance",
    "attention.maintenance_started": "Started maintenance",
    "attention.unignored": "Stopped ignoring an attention item",
    "audit.pruned": "Removed audit records past their age limit",
    "auth.code_asked": "Right password, and a code was asked for",
    "auth.code_failed": "Wrong code of a second step",
    "auth.confirm_failed": "Wrong password when asked again",
    "auth.failed": "Failed sign-in",
    "auth.shut": "Sign-in refused: this account is shut since an older version set its password, or its file is damaged",
    "auth.login": "Signed in",
    "auth.new_password_asked": "Right password that an admin gave, and one of their own was asked for",
    "auth.password_changed": "Changed the own password",
    "auth.password_chosen": "Chose a password in place of the one that an admin gave",
    "auth.recovery_made": "Made new recovery codes",
    "auth.recovery_used": "Used a recovery code",
    "auth.second_step_off": "Turned off the own second step",
    "auth.second_step_on": "Turned on a second step",
    "auth.second_step_reset": "Took away the second step of an account",
    "auth.second_step_rule": "Changed who needs a second step",
    "auth.signed_out_everywhere": "Signed out everywhere",
    "camera.removed": "Noted that a camera was removed",
    "consent.cleared": "Removed a consent deadline",
    "consent.expired": "Consent ended",
    "consent.granted": "Set a consent deadline",
    "consent.renewed": "Renewed consent",
    "consent.restarted": "Sensor was running again after consent ended",
    "consent.stopped": "Sensor stopped because consent ended",
    "data.deleted": "Deleted events",
    "data.export_started": "Started an export",
    "data.exported": "Finished an export",
    "data.handover": "Made a handover bundle",
    "data.report": "Downloaded a report",
    "defer.future_timestamp": "Held back an event stamped in the future",
    "defer.rate_limit": "Held back events from a node that sends too fast",
    "node.command.queued": "Sent a settings change",
    "node.command.result": "Result of a settings change",
    "node.conflict": "Two installs use one node name",
    "node.forgotten": "Forgot a node",
    "node.restored": "Listed a forgotten node again",
    "node.returned": "A forgotten node reported again",
    "presence.withdrawn": "Erased a withdrawn device",
    "privacy.forgotten": "Forgot data",
    "reject.consent_ended": "Refused an event: consent has ended",
    "reject.identifier_blocked": "Refused an event: it held a device or person identifier",
    "reject.invalid": "Refused an event: it could not be handled",
    "reject.invalid_label": "Refused an event: a name in it is not allowed",
    "reject.node_mismatch": "Refused an event: sent under another node's name",
    "reject.oversized": "Refused an event: too large",
    "reject.schema_invalid": "Refused an event: wrong format",
    "reject.unparseable": "Refused an event: unreadable",
    "reject.unregistered_event_type": "Refused an event: unknown kind",
    "reject.unregistered_metadata": "Refused an event: unknown content",
    "reject.withdrawn": "Refused an event from before a device was withdrawn",
    "retention.changed": "Changed how long data is kept",
    "retention.level": "Chose a retention level",
    "retention.shortened": "Confirmed keeping data for less time",
    "retention.sweep": "Removed data past its age limit",
    "restore.carried": "Took over events stored since the backup",
    "server.request": "Asked the helper on the server for something",
    "server.result": "What the helper on the server did",
    "sensor.setup": "A camera's zones, software or choice changed",
    "countcheck.started": "Started a count check",
    "countcheck.stopped": "Stopped a count check",
    "countcheck.deleted": "Deleted a count check",
    "token.created": "Made an API token",
    "token.refused": "Refused an API token",
    "token.revoked": "Revoked an API token",
    "token.used": "First use of an API token that day",
    "metrics.used": "First use of the metrics token that day",
    "walktest.started": "Started a walk test",
    "walktest.stopped": "Stopped a walk test"
  },
  "drop": {
    "identifier_blocked": "it held a device or person identifier",
    "unregistered_event_type": "unknown kind of event",
    "unregistered_metadata": "unknown content",
    "invalid_label": "a name in it is not allowed"
  },
  "key": {
    "accounts": "other accounts, which need a new password",
    "adapter": "type",
    "added": "given",
    "after": "after",
    "adapters": "sensors",
    "at": "at",
    "area_fraction": "part of the picture",
    "by": "by",
    "bandwidth_hz": "bandwidth (Hz)",
    "categories": "categories",
    "cause": "about",
    "center_hz": "frequency (Hz)",
    "clock_offset_ms": "clock difference (ms)",
    "commands_refused": "refused commands",
    "complete": "complete",
    "consecutive_failures": "failures in a row",
    "cooldown": "minutes between banners",
    "day": "day",
    "days": "days",
    "dropped_event_type": "kind of event",
    "dwell_s": "stayed (s)",
    "enabled": "switched on",
    "end": "until",
    "ends": "ends",
    "error": "error",
    "events_lost": "events lost since it was installed",
    "event_id": "event",
    "event_type": "kind of event",
    "fields": "fields",
    "fix": "position",
    "format": "format",
    "from": "from address",
    "guti": "GUTI",
    "hours": "hours",
    "humidity_pct": "humidity (%)",
    "id": "id",
    "imei": "IMEI",
    "imsi": "IMSI",
    "kind": "about",
    "lat": "latitude",
    "level": "level",
    "mac": "MAC address",
    "given": "has to choose another password at the next sign-in",
    "limited": "sees only places it is given",
    "lon": "longitude",
    "lowers": "keeps data for less time",
    "minutes": "minutes",
    "moving": "node was moving",
    "node": "node",
    "occupancy": "part of the band busy (0 to 1)",
    "period": "one row for each",
    "poll_ms": "reading time (ms)",
    "power_dbm": "level (dBm)",
    "pps": "exact time signal",
    "prefix": "kind of event",
    "privacy_dropped": "dropped by the privacy filter",
    "quiet": "quiet hours",
    "reason": "reason",
    "refused_bad_format": "refused: bad format",
    "refused_bad_signature": "refused: bad signature",
    "refused_replay": "refused: sent twice",
    "refused_wrong_node": "refused: for another node",
    "remote_settings": "takes settings from the server",
    "removed": "removed",
    "reports": "could remove health reports",
    "requires_hardware": "needs a device",
    "restart_backoff_s": "waiting before a restart (s)",
    "rssi_dbm": "signal (dBm)",
    "restarts_recent": "recent restarts",
    "result": "result",
    "reverts": "puts back change",
    "rows": "events",
    "satellites": "satellites",
    "sensor": "sensor",
    "seq": "number",
    "session_takeovers": "connections taken over",
    "simulated_only": "simulated events only",
    "views_only": "only what cameras said of their view",
    "crossings_only": "only passages at lines",
    "since": "from",
    "source": "source",
    "spool_damaged": "damaged stores replaced",
    "spool_fault": "own disk",
    "tpms_id": "TPMS ID",
    "spool_held": "events held in memory",
    "spool_backlog": "events waiting to be sent",
    "spool_evicted": "events lost from a full store",
    "start": "from",
    "started": "just started",
    "state": "state",
    "suci": "SUCI",
    "synthetic": "simulated",
    "taken": "taken away",
    "timestamp_precision_ms": "time precision (ms)",
    "timezone": "time zone",
    "tmsi": "TMSI",
    "to_delete": "records to delete",
    "type": "kind of event",
    "until": "until",
    "user": "user",
    "vehicle_events": "sees vehicles",
    "version": "version",
    "vision_events": "sees motion or objects",
    "was": "before",
    "withdrawn": "withdrawn",
    "zone": "zone",
    "zones": "zones"
  }
};
const plainName = (kind, name) => (Object.hasOwn(NAMES[kind], name) ? NAMES[kind][name] : String(name));
const eventName = (type) => plainName("event", type);
const spaced = (word) => String(word).replaceAll("_", " ");

const clockTime = (minute) => [Math.floor(minute / 60), minute % 60].map((n) => String(n).padStart(2, "0")).join(":");
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

// One value in words. Values of events and audit records are numbers, booleans, words of fixed lists and labels.
function plainValue(key, v) {
  if (v === null || v === undefined) return "none";
  if (key === "prefix") return v === true ? "some (which is not recorded)" : v ? eventName(v) : "all";  // of a deletion
  if (key === "adapters") return Object.entries(v).map(([k, x]) => `${k} ${x === true ? "on" : x === false ? "off" : plainValue("", x)}`).join(", ");
  if (v === true) return "yes";
  if (v === false) return "no";
  if (key === "event_type" || key === "dropped_event_type" || key === "type") return eventName(v);
  if (key === "cause" || key === "result") return spaced(v);
  if (key === "was") return `(${facts(v)})`;  // of a camera's setup
  if (key === "level") return plainName("level", v);
  if (key === "categories") return v.map((c) => plainName("category", c)).join(", ");
  if (key === "start" || key === "end") return typeof v === "number" ? clockTime(v) : String(v);  // of an alert rule
  if (key === "quiet") return v.map(clockTime).join(" to ");
  if (key === "days" && Array.isArray(v)) return v.map((d) => WEEKDAYS[d] ?? String(d)).join(" ");
  if (key === "state") return plainName("state", v);
  if (key === "reason") return plainName("drop", v) === String(v) ? spaced(v) : plainName("drop", v);
  if (Array.isArray(v)) return v.map((x) => plainValue("", x)).join(", ") || "none";
  if (typeof v === "object") return Object.entries(v).map(([k, x]) => (Object.hasOwn(NAMES.category, k)
    ? `${plainName("category", k)} ${x}` : `${k}: ${plainValue("", x)}`)).join(", ");
  return String(v);
}
// "node: porch, removed: 5": every entry of an event's or a record's data, in words. `skip`: keys left out. An empty
// group says nothing: a settings change that touches only the zones has no sensors to name.
const emptyGroup = (v) => v === null || (typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length);
const facts = (data, skip = []) => Object.entries(data).filter(([k, v]) => !emptyGroup(v) && !skip.includes(k))
  .map(([k, v]) => `${plainName("key", k) === k ? spaced(k) : plainName("key", k)}: ${plainValue(k, v)}`).join(", ");

// A fixed "what to do" sentence of the server without the shell commands in it, for someone who cannot run them.
const withoutCommands = (text) => text.replace(/ \([^()]*\b(?:podman|journalctl|df)\b[^()]*\)/g, "")
  .replace(/On the server, run scripts\/\S+\.py [^.]*\./g, "An admin can renew it on the server.");

// A choice for a sensor (ADR-0031) in words: {option, adapter, synthetic}.
const SENSOR_WORDS = { camera: "real camera", gpsd: "real GPS receiver", sdr: "real radio receiver", "sim-vision": "simulated camera",
  "sim-gps": "simulated GPS", "sim-sdr": "simulated radio", "sim-weather": "simulated weather" };
function choiceName(o) {
  if (o.option === "absent") return "no sensor";
  const what = Object.hasOwn(SENSOR_WORDS, o.adapter || "") ? SENSOR_WORDS[o.adapter] : o.synthetic ? "simulated" : "real";
  return o.option === "installed" ? `as installed (${what})` : `${o.option} (${what})`;
}

const stay = (s) => (typeof s === "number" ? `stayed ${s < 90 ? `${Math.round(s)} s` : `${Math.round(s / 60)} min`}` : "");
const joined = (...parts) => parts.filter(Boolean).join(", ");
const known = (word) => (word && word !== "unknown" ? word : "");
const moving = (m) => (known(m.direction) ? (m.direction === "stationary" ? "standing still" : `moving ${m.direction}`) : "");
const SAY = {
  "gps.fix": (m) => (m.fix === "none" ? joined("no position", facts(m, ["fix"])) : facts(m)),
  "rf.band_power": (m) => joined(plainName("band", m.band), `${Math.round(m.power_dbm)} dBm`,
    `${Math.round(m.occupancy * 100)} % of the band busy`),
  "rf.sweep": (m) => joined(plainName("band", m.band), `${Math.round(m.power_dbm)} dBm`),
  "rf.spectrum": (m) => joined(plainName("band", m.band), `${m.bins_dbm.length} points`),
  "weather.observation": (m) => joined(`${m.temp_c} °C`, m.raining && "rain",
    typeof m.humidity_pct === "number" && `humidity ${m.humidity_pct} %`),
  "vision.motion.detected": (m) => joined(typeof m.area_fraction === "number"
    && `${m.area_fraction < 0.01 ? "under 1" : Math.round(m.area_fraction * 100)} % of the picture`),
  "contact.state": (m) => `${m.name}: ${m.open ? "open" : "closed"}`,
  "presence.enrolled_device": (m) => `${m.enrollment_ref}: ${m.withdrawn ? "withdrawn" : m.present ? "home" : "away"}`,
  "presence.unrecognized": (m) => (m.present ? "something not registered is here" : "nothing unregistered noticed"),
  "sensor.health": (m) => joined(plainName("state", m.state), m.started && "just started", m.error && `error ${m.error}`),
  "sensor.adapter": (m) => joined(`${m.adapter}${m.version ? ` ${m.version}` : ""}`, m.synthetic ? "simulated" : "real"),
  "sensor.view": (m) => joined(plainName("view", m.view), stay(m.for_s).replace("stayed", "for"),
    m.learned && ({ person: "learned anew because somebody changed the camera's settings", error: "learned anew after the check had failed" }[m.learned] ?? "learned at the start")),
  "sensor.zones": (m) => `${m.polygon.length / 2} corners`,
  "sensor.lines": (m) => (typeof m.count === "number" ? `counts at ${m.count} line${m.count === 1 ? "" : "s"}`
    : typeof m.zones === "number" ? `has ${m.zones} zone${m.zones === 1 ? "" : "s"}` : "where a line is"),
  "sensor.option": (m) => joined(choiceName(m), m.chosen && "in use", m.fallback && "given up"),
  "node.software": (m) => joined(m.active ? `runs ${m.active}` : "runs a version with its own name",
    m.last_switch && m.last_switch !== "none" && `last switch: ${spaced(m.last_switch)}`, m.reason && spaced(m.reason)),
  "node.command": (m) => joined(`change ${m.seq}: ${m.result === "applied" ? "applied" : "refused"}`, m.reason && spaced(m.reason)),
  "audit.privacy_drop": (m) => joined(plainName("drop", m.reason), m.dropped_event_type && eventName(m.dropped_event_type)),
  "wireless.identifier_observed": (m) => joined(m.kind, m.mac || m.imsi || m.imei || m.tpms_id,
    typeof m.rssi_dbm === "number" && `${Math.round(m.rssi_dbm)} dBm`),
};
const sayObject = (m) => joined(m.upper_color && "Upper clothing " + m.upper_color, m.lower_color && "Lower clothing " + m.lower_color,
  [known(m.color), known(m.category)].filter(Boolean).join(" "), moving(m), stay(m.dwell_s));
// What an event says, in words. The random id of a visit and lists of numbers are never shown.
function sayEvent(e) {
  const m = e.metadata, own = Object.hasOwn(SAY, e.event_type) ? SAY[e.event_type] : e.event_type.startsWith("vision.") ? sayObject : null;
  try { if (own) return own(m); } catch { /* the lab stores events of any shape: what they hold is listed below */ }
  return facts(Object.fromEntries(Object.entries(m).filter(([, v]) => !Array.isArray(v))), ["track_id", "instance", "boot", "seq"]);
}
