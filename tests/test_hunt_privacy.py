"""Deleted data must go everywhere core put it, and what guards a deletion must outlive it. Every event here is
synthetic (marked real where the code under test reads real events only)."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from signalweave_core import CoreService, homeassistant, privacy_surface
from signalweave_core.mqtt_ingest import acknowledged, publish_states
from signalweave_events import make_event

NOW = datetime(2026, 3, 10, 12, tzinfo=timezone.utc)
CONFIG = "homeassistant/binary_sensor/signalweave_presence_kitchen-tablet/config"
STATE = "signalweave/v1/state/presence/kitchen-tablet"


def put(core, kind, meta, when, eid, *, sensor="pres", zone=None, stage="normalized", expect="accepted"):
    e = make_event(sensor_id=sensor, node_id="n1", event_type=kind, when=when, adapter="synthetic", synthetic=False,
                   zone=zone, stage=stage, retention_category="short", event_id=eid, metadata=meta)
    assert core.ingest(json.dumps(e.to_dict()), NOW) == expect


def presence(core, when=NOW - timedelta(hours=1), eid="hp-presence", expect="accepted", **meta):
    put(core, "presence.enrolled_device", {"enrollment_ref": "kitchen-tablet", "present": True, **meta}, when, eid,
        expect=expect)


def sent(core, now=NOW):
    return dict(homeassistant.messages(core, now, ZoneInfo("UTC")))


def forget(core):
    privacy_surface.forget(core, NOW, "a", expect=1, sensor="pres")


def delete(core):
    core.delete_events(NOW, "a", since="2026-03-01T00:00:00Z", until="2026-03-11T00:00:00Z")


def retention(core):
    assert core.apply_retention(NOW + timedelta(days=9)) == 1


@pytest.mark.parametrize("erase", [forget, delete, retention])
def test_presence_that_was_deleted_is_removed_from_the_broker(tmp_path, erase):
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    presence(core)
    assert sent(core)[STATE] == "ON"
    erase(core)
    core.close()
    core = CoreService(str(tmp_path / "c.db"), profile="production")  # core was restarted in between
    after = sent(core)
    assert after[CONFIG] == "" and after[STATE] == ""
    assert sent(core)[STATE] == ""  # until the broker has said that it has it
    core.close()


class Info:
    def __init__(self, acked):
        self.rc, self.acked = 0, acked

    def is_published(self):
        return self.acked


class Client:
    def __init__(self, acked=True):
        self.acked = acked

    def publish(self, topic, body, qos, retain, properties=None):
        return Info(self.acked)


def test_the_label_is_kept_only_until_the_broker_has_the_removal():
    core = CoreService(profile="production")
    presence(core)
    publish_states(Client(), homeassistant.messages(core, NOW, ZoneInfo("UTC")))
    forget(core)

    def round_(client):
        return publish_states(client, homeassistant.messages(core, NOW, ZoneInfo("UTC")))

    def held():
        return [r[0] for r in core.db.execute("SELECT value FROM settings") if "kitchen-tablet" in r[0]]

    homeassistant.removed(core, acknowledged(round_(Client(acked=False))))
    assert held() and sent(core)[STATE] == ""
    homeassistant.removed(core, acknowledged(round_(Client())))
    assert not held() and STATE not in sent(core)
    core.close()


def test_a_delete_of_a_time_range_keeps_the_record_of_a_withdrawal():
    core = CoreService(profile="production")
    presence(core, eid="hp-notice", withdrawn=True)
    presence(core, NOW - timedelta(days=2), "hp-late-one", expect="rejected")
    core.delete_events(NOW, "a", since="2026-03-10T10:00:00Z", until="2026-03-10T12:00:00Z")
    presence(core, NOW - timedelta(days=2), "hp-late-two", expect="rejected")
    core.apply_retention(NOW + timedelta(days=9))
    assert core.db.execute("SELECT COUNT(*) FROM presence_withdrawals").fetchone() == (0,)
    core.close()


@pytest.mark.parametrize("what", [{"sensor": "cam"}, {"zone": "yard"},
                                  {"since": "2026-03-10T00:00:00Z", "until": "2026-03-11T00:00:00Z"}])
def test_forget_reaches_an_observation_that_says_its_stage_is_audit(what):
    core = CoreService(profile="production")
    put(core, "vision.person.entered", {"track_id": "a1"}, NOW, "hp-person", sensor="cam", zone="yard",
        stage="audit")
    assert privacy_surface.forget_count(core, **what) == {"count": 1, "by_type": {"vision.person.entered": 1}}
    assert privacy_surface.forget(core, NOW, "a", expect=1, **what) == 1
    core.close()
