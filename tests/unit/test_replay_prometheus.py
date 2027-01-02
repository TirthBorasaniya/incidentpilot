"""Tests for the Prometheus that replays a recording as a program, without a container."""

import sys

import httpx
import pytest

from incidentpilot.replay import backend
from incidentpilot.replay.backend import load_recording, replay_prometheus
from tests.unit.test_sandbox_faults import write_recording

pytestmark = pytest.mark.unit

# answers like Prometheus when it is ready, and shows the flags and the data it was started with
PROGRAM = """#!{python}
import http.server, os, sys
flags = dict(argument.lstrip("-").split("=", 1) for argument in sys.argv[1:])
host, port = flags["web.listen-address"].split(":")
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(" ".join([host, *os.listdir(flags["storage.tsdb.path"])]).encode())
    def log_message(self, *arguments):
        pass
http.server.HTTPServer((host, int(port)), Handler).serve_forever()
"""


def test_a_program_replays_a_copy_of_the_recording_and_ends_with_it(tmp_path, monkeypatch):
    """No Docker is asked, only this machine can reach it, and the recording stays as it is."""
    write_recording(tmp_path / "recording", "2026-10-01T12:00:00+00:00")
    (tmp_path / "recording" / "tsdb" / "block").mkdir(parents=True)
    program = tmp_path / "prometheus"
    program.write_text(PROGRAM.format(python=sys.executable))
    program.chmod(0o755)
    monkeypatch.setenv("PROMETHEUS_BINARY", str(program))
    monkeypatch.setattr(backend, "REPLAY_WORK_DIR", tmp_path / "work")
    monkeypatch.setitem(sys.modules, "docker", None)

    with replay_prometheus(load_recording(tmp_path / "recording")) as prometheus_url:
        copies_list = list((tmp_path / "work").glob("*/data/block"))
        answer = httpx.get(f"{prometheus_url}/-/ready").text

    assert answer == "127.0.0.1 block" and len(copies_list) == 1
    assert not copies_list[0].exists() and (tmp_path / "recording" / "tsdb" / "block").exists()
    with pytest.raises(httpx.ConnectError):
        httpx.get(f"{prometheus_url}/-/ready")
