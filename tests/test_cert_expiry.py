"""Certificate-expiry advisories (ADR-0024). Throwaway certificates made with openssl."""
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core.advisories import CERT_WARN_DAYS, cert_items

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")


def cert(tmp_path, name, days):
    out = tmp_path / f"{name}.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", str(tmp_path / f"{name}.key"), "-out", str(out), "-days", str(days), "-subj", "/CN=t"],
                   check=True, capture_output=True)
    return str(out)


def now():
    return datetime.now(timezone.utc)


def test_a_certificate_far_from_its_end_says_nothing(tmp_path):
    assert cert_items({"SW_WATCH_CERT_API": cert(tmp_path, "a", CERT_WARN_DAYS + 5)}, now()) == []


def test_one_close_to_its_end_and_one_past_it_each_say_which(tmp_path):
    env = {"SW_WATCH_CERT_CA": cert(tmp_path, "ca", 10), "SW_WATCH_CERT_BROKER": cert(tmp_path, "b", 400)}
    (item,) = cert_items(env, now())
    assert item["cause"] == "cert_expiring" and "CA certificate expires on 20" in item["text"]
    later = cert_items(env, now() + timedelta(days=500))
    assert sorted("expired on" in i["text"] for i in later) == [True, True]
    assert len({i["id"] for i in later}) == 2


def test_unset_missing_or_broken_files_say_nothing_and_do_not_raise(tmp_path):
    (tmp_path / "junk.crt").write_text("not a certificate")
    env = {"SW_WATCH_CERT_API": str(tmp_path / "junk.crt"), "SW_WATCH_CERT_CA": str(tmp_path / "absent")}
    assert cert_items(env, now()) == [] and cert_items({}, now()) == []


def test_an_unreadable_certificate_is_logged_once_until_it_reads_again(tmp_path, caplog, logged):
    path = tmp_path / "flaky.crt"
    path.write_text("not a certificate")
    env = {"SW_WATCH_CERT_API": str(path)}
    with caplog.at_level("WARNING", logger="signalweave.core"):
        for _ in range(3):
            cert_items(env, now())
        assert len(logged("signalweave.core")) == 1
        shutil.copy(cert(tmp_path, "good", 400), path)
        cert_items(env, now())
        path.write_text("broken again")
        cert_items(env, now())
        assert len(logged("signalweave.core")) == 2
