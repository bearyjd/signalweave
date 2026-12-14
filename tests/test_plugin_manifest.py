"""`plugin.toml` (docs/PLUGIN-SDK.md): a closed, bounded file that can only narrow what a plugin may be."""
import os
from datetime import datetime, timezone

import pytest
from signalweave_edge.config import EdgeConfig, build_adapters
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport
from signalweave_sdk import manifest
from signalweave_sdk.isolated import IsolatedAdapter
from test_isolated_plugins import PLUGINS, needs_sandbox, run

NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
GOOD = {"name": '"probe"', "version": '"1.0"', "sdk": '"1"', "entry": '"probe_plugin:Probe"',
        "event_types": '["weather.observation"]', "requires_hardware": "false", "synthetic": "true"}


def write(tmp_path, **changes):
    """A manifest with these raw TOML values changed or added; None leaves a key out."""
    doc = {**GOOD, **changes}
    path = tmp_path / "plugin.toml"
    path.write_text("".join(f"{k} = {v}\n" for k, v in doc.items() if v is not None))
    return str(path)


def make(path, **cfg):
    return IsolatedAdapter("n-probe", "n", {"manifest": path, "read_paths": [PLUGINS], **cfg})


def refused(adapter, why):
    """It never starts a process, and says why in words of ours."""
    adapter.start()
    with pytest.raises(RuntimeError) as info:
        adapter.poll(NOW)
    assert adapter._proc is None and str(info.value) == f"plugin manifest: {why}"
    adapter.stop()


def test_the_manifest_of_the_test_plugin_loads():
    m = manifest.load(os.path.join(PLUGINS, "plugin.toml"))
    assert (m.name, m.version, m.sdk, m.entry, m.synthetic, m.requires_hardware, m.devices, m.read_paths) == \
        ("probe", "1.0", "1", "probe_plugin:Probe", True, False, (), ())
    a = make(os.path.join(PLUGINS, "plugin.toml"))
    assert a.entry == "probe_plugin:Probe" and a.synthetic is True


@pytest.mark.parametrize("changes, why", [
    ({"extra": "1"}, "has an unknown key"),
    ({"signature": '"abc"'}, "has an unknown key"),
    ({"name": None}, "is missing a key"),
    ({"synthetic": None}, "is missing a key"),
    ({"name": '"Secret Name"'}, "name has the wrong shape"),
    ({"name": "7"}, "name has the wrong shape"),
    ({"version": '"one"'}, "version has the wrong shape"),
    ({"sdk": '"2"'}, "is for an SDK version this node does not support"),
    ({"entry": '"no-colon"'}, "entry has the wrong shape"),
    ({"event_types": '"weather.observation"'}, "event_types must be a short list of strings"),
    ({"event_types": "[]"}, "event_types is empty"),
    ({"event_types": "[1]"}, "event_types must be a short list of strings"),
    ({"event_types": '["weather.secret"]'}, "has an event type that is not registered"),
    ({"event_types": "[" + '"gps.fix",' * 33 + "]"}, "event_types must be a short list of strings"),
    ({"requires_hardware": '"no"'}, "requires_hardware must be true or false"),
    ({"synthetic": "1"}, "synthetic must be true or false"),
    ({"devices": '["/etc/passwd"]'}, "devices has a path that is not allowed"),
    ({"devices": '["/dev/../etc/passwd"]'}, "devices has a path that is not allowed"),
    ({"read_paths": '["/"]'}, "read_paths has a path that is not allowed"),
    ({"read_paths": '["relative"]'}, "read_paths has a path that is not allowed"),
    ({"read_paths": f'["/{"a" * 300}"]'}, "read_paths has a path that is not allowed"),
    ({"read_paths": '["/a\\u0000b"]'}, "read_paths has a path that is not allowed"),
    ({"synthetic": "[" * 3000 + "]" * 3000}, "is not valid TOML"),
    ({"synthetic": "= secret words"}, "is not valid TOML"),
])
def test_a_bad_manifest_is_refused_with_a_fixed_message(tmp_path, changes, why):
    refused(make(write(tmp_path, **changes)), why)


def test_a_manifest_that_cannot_be_read_is_refused_without_hanging(tmp_path):
    refused(make(str(tmp_path / "absent.toml")), "cannot be read")
    refused(make(str(tmp_path)), "is not a regular file")
    refused(make("/dev/zero"), "is not a regular file")
    os.mkfifo(tmp_path / "pipe")
    refused(make(str(tmp_path / "pipe")), "is not a regular file")
    (tmp_path / "big.toml").write_bytes(b"#" * (manifest.MAX_BYTES + 1))
    refused(make(str(tmp_path / "big.toml")), "is too large")
    (tmp_path / "binary.toml").write_bytes(b"\xff\xfe")
    refused(make(str(tmp_path / "binary.toml")), "is not valid TOML")


def test_the_manifest_can_never_widen_what_the_configuration_grants(tmp_path):
    needs_device = write(tmp_path, devices='["/dev/ttyUSB1"]')
    refused(make(needs_device), "needs a device the configuration does not grant")
    refused(make(needs_device, devices=["/dev/ttyUSB0"]), "needs a device the configuration does not grant")
    assert make(needs_device, devices=["/dev/ttyUSB1"])._refusal is None

    for need in ("/opt/other", f"{PLUGINS}x", os.path.dirname(PLUGINS), f"{PLUGINS}/../secrets"):
        refused(make(write(tmp_path, read_paths=f'["{need}"]')), "needs a path the configuration does not grant")
    a = make(write(tmp_path, read_paths=f'["{PLUGINS}/data"]'), devices=["/dev/ttyUSB1"])
    assert a._refusal is None and a.read_paths == [PLUGINS] and a.devices == ["/dev/ttyUSB1"]  # config, untouched


def test_the_node_configuration_names_a_manifest_or_an_entry_not_both(tmp_path):
    for cfg in ({"manifest": write(tmp_path), "entry": "probe_plugin:Probe"}, {"manifest": 5}):
        with pytest.raises(ValueError, match="manifest must be"):
            IsolatedAdapter("n-probe", "n", cfg)


def test_a_refused_plugin_fails_alone_and_the_node_keeps_running(tmp_path):
    cfg = EdgeConfig(adapters=[
        {"type": "isolated", "id": "p", "manifest": write(tmp_path, extra="1"), "read_paths": [PLUGINS]},
        {"type": "sim-weather", "id": "wx"}])
    node = EdgeNode(cfg.node_id, build_adapters(cfg), PrivacyFilter(PrivacyPolicy("production", frozenset()), "n"),
                    Spool(":memory:"), MemoryTransport())
    node.start()
    for _ in range(6):
        node.tick(NOW)
    plugin, weather = node.status()["adapters"].values()
    assert plugin["state"] == "failed" and weather["state"] == "running"
    node.stop(NOW)


@needs_sandbox
def test_a_plugin_that_matches_its_manifest_runs():
    a = make(os.path.join(PLUGINS, "plugin.toml"))
    a.start()
    try:
        assert run(a) and a.adapter_name == "probe"
    finally:
        a.stop()


@needs_sandbox
@pytest.mark.parametrize("changes, why", [
    ({"name": '"other"'}, "name, version or SDK version differs"),
    ({"version": '"1.1"'}, "name, version or SDK version differs"),
    ({"synthetic": "false"}, "synthetic or requires_hardware differs"),
    ({"requires_hardware": "true"}, "synthetic or requires_hardware differs"),
    ({"event_types": '["gps.fix"]'}, "declares an event type the manifest does not list"),
])
def test_a_plugin_that_is_not_what_its_manifest_says_is_refused(tmp_path, changes, why):
    a = make(write(tmp_path, **changes))
    a.start()
    try:
        with pytest.raises(RuntimeError, match=why):
            run(a)
    finally:
        a.stop()
