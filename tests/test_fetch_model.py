"""scripts/fetch_model.py: a busy server or a lost connection gets two more tries, everything else none. The server is
a small one of this test, on this computer; nothing is downloaded."""
import hashlib
import io
import runpy
import ssl
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fetch_model as fm  # noqa: E402

BODY = b"the model"
SHA = hashlib.sha256(BODY).hexdigest()


@pytest.fixture
def site(monkeypatch):
    """A server that gives its `answers` in turn: a status, or "cut" for a body that ends early, or "gone" for none."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.headers["User-Agent"])
            answer = answers.pop(0)
            if answer != "gone":
                self.send_response(200 if answer == "cut" else answer)
                self.send_header("Content-Length", str(len(BODY)))
                self.end_headers()
                self.wfile.write(BODY[:3] if answer == "cut" else BODY)
            self.close_connection = True

        def log_message(self, *a):
            pass
    answers, asked, waited = [], [], []
    for name in ("no_proxy", "NO_PROXY"):  # read at each request, also by an opener that knows a proxy already
        monkeypatch.setenv(name, "*")
    monkeypatch.setattr(fm.time, "sleep", waited.append)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/m", answers, asked, waited
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("fault", [500, 502, 503, 504, "cut", "gone"])
def test_a_passing_fault_is_tried_again(site, tmp_path, capsys, fault):
    url, answers, asked, waited = site
    answers += [fault, fault, 200]
    fm.fetch(url, SHA, tmp_path / "m")
    assert (tmp_path / "m").read_bytes() == BODY and waited == [5, 15] and asked == ["signalweave"] * 3
    told = capsys.readouterr().err.splitlines()
    assert [line.rpartition(". ")[2] for line in told] == ["Trying again in 5 s", "Trying again in 15 s"]
    assert all(line.startswith(url) for line in told)


@pytest.mark.parametrize("fault", [503, "cut"])
def test_the_third_fault_is_the_last_and_names_the_address(site, tmp_path, fault):
    url, answers, asked, waited = site
    answers += [fault] * 3 + [200]
    with pytest.raises(OSError, match=f"^{url}: .*(503|IncompleteRead)"):
        fm.fetch(url, SHA, tmp_path / "m")
    assert len(asked) == 3 and waited == [5, 15] and not (tmp_path / "m").exists()


@pytest.mark.parametrize("fault", [403, 404, 501])
def test_a_refusal_is_not_tried_again(site, tmp_path, fault):
    url, answers, asked, waited = site
    answers += [fault, 200]
    with pytest.raises(OSError, match=f"^{url}: .*{fault}"):
        fm.fetch(url, SHA, tmp_path / "m")
    assert len(asked) == 1 and not waited


def test_a_wrong_file_is_not_tried_again(site, tmp_path):
    url, answers, asked, waited = site
    answers += [200, 200]
    with pytest.raises(ValueError, match="checksum mismatch"):
        fm.fetch(url, "0" * 64, tmp_path / "m")
    assert len(asked) == 1 and not waited and not (tmp_path / "m").exists()


@pytest.mark.parametrize("fault, tries", [(ssl.SSLCertVerificationError("certificate has expired"), 1),
                                          (ConnectionRefusedError("refused"), 3),
                                          (OSError("Tunnel connection failed: 407 refused"), 1),
                                          (OSError("Tunnel connection failed: 503 refused"), 3)])
def test_a_refused_certificate_or_proxy_password_stays_refused(monkeypatch, fault, tries):
    asked = []

    def urlopen(request, timeout):
        asked.append(timeout)
        raise urllib.error.URLError(fault)
    monkeypatch.setattr(fm.time, "sleep", lambda s: None)
    monkeypatch.setattr(fm.urllib.request, "urlopen", urlopen)
    with pytest.raises(OSError, match="^https://example.invalid/m: .*(expired|refused)"):
        fm.get("https://example.invalid/m")
    assert asked == [60] * tries


def test_the_command_says_what_failed_in_one_line(monkeypatch, tmp_path, site, capsys):
    url, answers, _, _ = site
    monkeypatch.setattr(fm, "URL", url)
    monkeypatch.setattr(sys, "argv", ["x", str(tmp_path / "new")])
    answers += [404, 200]
    with pytest.raises(SystemExit, match=f"^{url}: .*404"):
        fm.main()
    monkeypatch.setattr(fm, "SHA256", SHA)
    fm.main()
    assert (tmp_path / "new/yolox_nano.onnx").read_bytes() == BODY
    assert capsys.readouterr().out == f"{tmp_path / 'new/yolox_nano.onnx'}\n"


def test_run_as_a_program_it_writes_to_models(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["fetch_model.py"])
    monkeypatch.setattr(fm.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"another file"))
    with pytest.raises(SystemExit, match="checksum mismatch"):
        runpy.run_path(fm.__file__, run_name="__main__")
    assert (tmp_path / "models").is_dir()


def test_each_try_through_a_proxy_asks_for_the_same_tunnel(monkeypatch):
    asked = []

    class Busy(urllib.request.HTTPSHandler):
        def https_open(self, request):
            asked.append((request.type, request.host, request._tunnel_host))
            raise urllib.error.URLError(ConnectionResetError("reset"))
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(fm.time, "sleep", lambda s: None)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": "http://127.0.0.1:9"}), Busy()))
    with pytest.raises(OSError, match="reset"):
        fm.get("https://example.invalid/m")
    assert asked == [("https", "127.0.0.1:9", "example.invalid")] * 3
