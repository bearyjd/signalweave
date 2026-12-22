-- A core database written by the code of commit 78a4267 (before the schema marker), as `.iterdump()`. Synthetic data.
BEGIN TRANSACTION;
CREATE TABLE attention_forgotten (
  node_id TEXT PRIMARY KEY, actor TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE attention_ignored (
  issue_id TEXT PRIMARY KEY, actor TEXT NOT NULL, at TEXT NOT NULL, expires TEXT NOT NULL);
CREATE TABLE attention_issues (
  issue_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, sensor_id TEXT NOT NULL, cause TEXT NOT NULL,
  severity TEXT NOT NULL, first_seen TEXT NOT NULL, clear_since TEXT);
CREATE TABLE attention_maintenance (
  node_id TEXT NOT NULL, sensor_id TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL, expires TEXT NOT NULL,
  PRIMARY KEY (node_id, sensor_id));
CREATE TABLE audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL,
  detail TEXT NOT NULL, hash TEXT NOT NULL);
INSERT INTO "audit" VALUES(1,'2026-01-06T00:00:00Z','retention.changed','{"by": "admin", "days": {"audit": 365, "ephemeral": 1, "long": 730, "short": 7, "standard": 77}}','4f4a323548c169047648638f7868aae28053256d9a2bd735697690ce32528f9f');
CREATE TABLE events (
  event_id TEXT NOT NULL, ts TEXT NOT NULL, node_id TEXT NOT NULL, sensor_id TEXT NOT NULL,
  event_type TEXT NOT NULL, stage TEXT NOT NULL, zone TEXT, retention TEXT NOT NULL,
  privacy TEXT NOT NULL, synthetic INTEGER NOT NULL, received_at TEXT NOT NULL, body TEXT NOT NULL,
  PRIMARY KEY (node_id, event_id));
INSERT INTO "events" VALUES('2f1cc5a6a75247039779df87f1c97c22','2026-01-06T00:00:00.000000Z','node','wx','weather.observation','normalized',NULL,'standard','operational',1,'2026-01-06T00:00:00Z','{"event_id": "2f1cc5a6a75247039779df87f1c97c22", "sensor_id": "wx", "node_id": "node", "event_type": "weather.observation", "timestamp": "2026-01-06T00:00:00Z", "timestamp_uncertainty_ms": 50.0, "zone": null, "confidence": 1.0, "quality": {"score": 1.0, "flags": []}, "stage": "normalized", "retention_category": "standard", "privacy_class": "operational", "provenance": {"adapter": "test", "adapter_version": "0.0.1", "synthetic": true, "chain": ["test@0.0.1"]}, "metadata": {"temp_c": 0, "raining": false}, "schema_version": "1.0"}');
INSERT INTO "events" VALUES('ca84f4188052409f90fc6ae687dba5cb','2026-01-06T00:01:00.000000Z','node','wx','weather.observation','normalized',NULL,'standard','operational',1,'2026-01-06T00:01:00Z','{"event_id": "ca84f4188052409f90fc6ae687dba5cb", "sensor_id": "wx", "node_id": "node", "event_type": "weather.observation", "timestamp": "2026-01-06T00:01:00Z", "timestamp_uncertainty_ms": 50.0, "zone": null, "confidence": 1.0, "quality": {"score": 1.0, "flags": []}, "stage": "normalized", "retention_category": "standard", "privacy_class": "operational", "provenance": {"adapter": "test", "adapter_version": "0.0.1", "synthetic": true, "chain": ["test@0.0.1"]}, "metadata": {"temp_c": 1, "raining": true}, "schema_version": "1.0"}');
INSERT INTO "events" VALUES('a4fe7406d7df454599d292de2ae1e13d','2026-01-06T00:02:00.000000Z','node','wx','weather.observation','normalized',NULL,'standard','operational',1,'2026-01-06T00:02:00Z','{"event_id": "a4fe7406d7df454599d292de2ae1e13d", "sensor_id": "wx", "node_id": "node", "event_type": "weather.observation", "timestamp": "2026-01-06T00:02:00Z", "timestamp_uncertainty_ms": 50.0, "zone": null, "confidence": 1.0, "quality": {"score": 1.0, "flags": []}, "stage": "normalized", "retention_category": "standard", "privacy_class": "operational", "provenance": {"adapter": "test", "adapter_version": "0.0.1", "synthetic": true, "chain": ["test@0.0.1"]}, "metadata": {"temp_c": 2, "raining": false}, "schema_version": "1.0"}');
CREATE TABLE node_command_meta (
  node_id TEXT NOT NULL, seq INTEGER NOT NULL, previous TEXT, reverts INTEGER, PRIMARY KEY (node_id, seq));
CREATE TABLE node_commands (
  seq INTEGER NOT NULL, node_id TEXT NOT NULL, settings TEXT NOT NULL, issued TEXT NOT NULL,
  expires TEXT NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, published_at TEXT,
  PRIMARY KEY (node_id, seq));
CREATE TABLE presence_withdrawals (
  node_id TEXT NOT NULL, ref TEXT NOT NULL, ts TEXT NOT NULL, PRIMARY KEY (node_id, ref));
CREATE TABLE rollup_weather (
  bucket TEXT PRIMARY KEY, observations INTEGER NOT NULL, raining INTEGER NOT NULL) WITHOUT ROWID;
INSERT INTO "rollup_weather" VALUES('2026-01-06T00:00:00.000000Z',3,1);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO "settings" VALUES('rollup_weather','1');
INSERT INTO "settings" VALUES('retention_days','{"ephemeral": 1, "short": 7, "standard": 77, "long": 730, "audit": 365}');
CREATE INDEX ix_events_ts ON events(ts);
CREATE INDEX ix_events_type_ts ON events(event_type, ts);
CREATE INDEX ix_events_type_ts_syn ON events(event_type, ts, synthetic);
CREATE INDEX ix_events_status ON events(node_id, sensor_id) WHERE event_type='node.status';
CREATE INDEX ix_events_health ON events(node_id, sensor_id) WHERE event_type='sensor.health';
CREATE TRIGGER rollup_weather_add AFTER INSERT ON events
WHEN NEW.event_type = 'weather.observation' AND (CASE WHEN json_valid(NEW.body) THEN json_extract(NEW.body, '$.metadata.raining') END) IS NOT NULL
BEGIN
  INSERT INTO rollup_weather VALUES ((substr(NEW.ts, 1, 14) || printf('%02d', (CAST(substr(NEW.ts, 15, 2) AS INTEGER) / 15) * 15) || ':00.000000Z'), 1, (CASE WHEN json_valid(NEW.body) THEN json_extract(NEW.body, '$.metadata.raining') END) NOT IN (0, ''))
  ON CONFLICT(bucket) DO UPDATE SET observations = observations + 1, raining = raining + excluded.raining;
END;
CREATE TRIGGER rollup_weather_remove AFTER DELETE ON events
WHEN OLD.event_type = 'weather.observation' AND (CASE WHEN json_valid(OLD.body) THEN json_extract(OLD.body, '$.metadata.raining') END) IS NOT NULL
BEGIN
  UPDATE rollup_weather SET observations = observations - 1, raining = raining - ((CASE WHEN json_valid(OLD.body) THEN json_extract(OLD.body, '$.metadata.raining') END) NOT IN (0, ''))
  WHERE bucket = (substr(OLD.ts, 1, 14) || printf('%02d', (CAST(substr(OLD.ts, 15, 2) AS INTEGER) / 15) * 15) || ':00.000000Z');
  DELETE FROM rollup_weather WHERE bucket = (substr(OLD.ts, 1, 14) || printf('%02d', (CAST(substr(OLD.ts, 15, 2) AS INTEGER) / 15) * 15) || ':00.000000Z') AND observations <= 0;
END;
CREATE INDEX ix_events_expiry ON events(retention, ts)
  WHERE event_type NOT IN ('sensor.health', 'node.status');
CREATE INDEX ix_events_report_expiry ON events(retention, substr(received_at, 1, 19))
  WHERE event_type IN ('sensor.health', 'node.status');
CREATE INDEX ix_events_received ON events(substr(received_at, 1, 19));
CREATE INDEX ix_events_sensor ON events(node_id, sensor_id);
CREATE INDEX ix_events_sensor_ts ON events(node_id, sensor_id, ts);
CREATE INDEX ix_camera_brief ON events(
  event_type, ts, event_id, synthetic, node_id, sensor_id, json_extract(body, '$.metadata.state'))
  WHERE event_type='sensor.health' AND lower(substr(sensor_id, -4))='-cam';
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('audit',1);
COMMIT;
