from pathlib import Path

import pytest


def test_only_preapproved_announcement(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import pi_discovery as discovery

    record = '=;eth0;IPv4;SignalWeave;_signalweave._tcp;local;broker.local;192.0.2.1;8883;"version=1"'
    assert discovery.advertised([record], "broker.local", 8883)
    for corrupted in [record[1:], record + ";extra", record.replace("broker", "other"),
                      record.replace("8883", "8884"), record.replace("version=1", "version=2"),
                      record.replace("_signalweave", "_other"), record.replace("=", "+", 1)]:
        assert not discovery.advertised([corrupted], "broker.local", 8883)
    for host in ["", ".local", "evil.example.org", "a.local\n", "a.local;"]:
        with pytest.raises(ValueError):
            discovery.advertised([record], host, 8883)
