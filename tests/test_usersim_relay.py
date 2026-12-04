"""The relay from the local API to the user simulator (pclink/usersim_relay.py): its decisions, the
API endpoint end to end (with the real simulator's HTTP handler on the other side), the switch,
the command and its admin level, and - on Windows - who the simulator trusts."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pclink import usersim_relay as relay
from pclink.api import ApiServer, is_admin_command
from pclink.config import ApiConfig
from tests.test_orchestrator import build, session

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("usersim", os.path.join(ROOT, "tools", "usersim", "usersim.py"))
usersim = sys.modules.get("usersim") or importlib.util.module_from_spec(_spec)
if "usersim" not in sys.modules:
    sys.modules["usersim"] = usersim
    _spec.loader.exec_module(usersim)


# -- decisions ------------------------------------------------------------------------------
def test_wants_on_is_strict():
    for on in (True, 1, "ON", "on", " true ", "yes", "1"):
        assert relay.wants_on(on), on
    for off in (False, 0, 2, "OFF", "off", "", None, "maybe", "0"):
        assert not relay.wants_on(off), off


def test_relay_until_and_hours():
    assert relay.relay_until({"until": 200.0}, 100.0) == 200.0
    assert relay.relay_until({"until": 100.0}, 100.0) is None
    for bad in (None, "x", {}, {"until": "soon"}, {"until": float("nan")}):
        assert relay.relay_until(bad, 100.0) is None
    assert relay.hours_value(None) == relay.DEFAULT_HOURS == relay.hours_value("")
    assert relay.hours_value("2.5") == 2.5
    assert relay.hours_value(1000) == relay.MAX_HOURS
    for bad in (0, -1, "x", True, float("nan")):
        with pytest.raises(ValueError):
            relay.hours_value(bad)


def test_split_path():
    assert relay.split_path("/api/usersim") == ("", "/")
    assert relay.split_path("/api/usersim/") == ("", "/")
    assert relay.split_path("/api/usersim/Kevin") == ("kevin", "/")
    assert relay.split_path("/api/usersim/kevin/do/fake_app") == ("kevin", "/do/fake_app")
    assert relay.split_path("/api/usersim/anna%20b/status") == ("anna b", "/status")
    for bad in ("/api/users", "/api/usersimx", "/api/usersim/kevin/../x", "/api/usersim/kevin/%2e%2e/x",
                "/api/usersim/a%2fb/status", "/api/usersim/kevin/a\\b", "/api/usersim/%0d%0a/x"):
        assert relay.split_path(bad) is None, bad


def test_forwarded_query_drops_the_token():
    assert relay.forwarded_query("since=4&token=ADMIN&kind=dialog") == "since=4&kind=dialog"
    assert relay.forwarded_query("TOKEN=x") == ""
    assert relay.forwarded_query("") == ""


def test_screenshots_and_what_is_logged():
    assert relay.wants_screenshot("GET", "/screenshot", None)
    assert relay.wants_screenshot("GET", "/do/screenshot", None)
    assert relay.wants_screenshot("POST", "/do", {"action": "Screenshot"})
    assert not relay.wants_screenshot("POST", "/do", {"action": "status"})
    assert not relay.wants_screenshot("GET", "/status", None)
    assert relay.logged("POST", "/do", {"action": "fake_app"})
    assert relay.logged("POST", "/scenario", {"name": "smoke"})
    assert relay.logged("GET", "/do/lock", None)
    assert relay.logged("GET", "/screenshot", None)
    assert not relay.logged("POST", "/do", {"action": "status"})
    assert not relay.logged("GET", "/events", None)
    assert not relay.logged("GET", "/do/events", None)
    assert not relay.logged("GET", "/status", None)
    assert relay.describe("POST", "/do", {"action": "fake_app", "name": "x.exe"}) == "POST /do fake_app"
    assert relay.describe("POST", "/scenario", {"name": "smoke"}) == "POST /scenario smoke"
    assert relay.describe("GET", "/do/lock", None) == "GET /do/lock"
    assert len(relay.describe("POST", "/do", {"action": "x" * 500})) <= 200


def test_find_keeps_simulators_of_the_sessions_asked_for():
    listening = [(47400, 10), (47401, 11), (47402, 12), (47400, 10)]
    sessions = {10: 2, 11: 3, 12: 2}
    found = relay.find([2], listeners_fn=lambda: listening, session_fn=sessions.get,
                       probe_fn=lambda port: {"app": "pclink-usersim", "version": "1"} if port != 47402 else None)
    assert found == [{"port": 47400, "pid": 10, "session": 2, "version": "1"}]
    assert relay.find([], listeners_fn=lambda: listening, session_fn=sessions.get, probe_fn=lambda p: {}) == []


class _Echo(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def _answer(self, body: bytes = b""):
        _Echo.seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body})
        if self.path == "/ping":
            data, ctype = json.dumps({"app": "pclink-usersim", "version": "9"}).encode(), "application/json"
        elif self.path == "/screenshot":
            data, ctype = b"\x89PNG-fake", "image/png"
        else:
            data, ctype = json.dumps({"ok": True, "path": self.path, "body": body.decode() or None}).encode(), \
                "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):   # noqa: N802
        self._answer()

    def do_POST(self):   # noqa: N802
        self._answer(self.rfile.read(int(self.headers.get("Content-Length") or 0)))


@pytest.fixture()
def echo():
    _Echo.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def test_forward_and_probe(echo):
    status, ctype, data = relay.forward(echo, "POST", "/do?x=1", b'{"action": "lock"}')
    assert status == 200 and "json" in ctype and json.loads(data)["path"] == "/do?x=1"
    seen = _Echo.seen[-1]
    assert seen["headers"].get(relay.RELAY_HEADER) == "1" and "Authorization" not in seen["headers"]
    assert relay.probe(echo) == {"app": "pclink-usersim", "version": "9"}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)   # answers 501: no simulator
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert relay.probe(srv.server_address[1]) is None
    finally:
        srv.shutdown()
        srv.server_close()


# -- the API endpoint ----------------------------------------------------------------------
class RelayBackend:
    def __init__(self):
        self.on, self.workplace = True, False
        self.sessions = {"kevin": [2], "anna": [3]}
        self.logged = []

    def api_usersim(self, user):
        users = [user] if user else list(self.sessions)
        sessions = [sid for u in users for sid in self.sessions.get(u, [])]
        return {"on": self.on, "until": "2026-12-04T18:00:00" if self.on else None, "workplace": self.workplace,
                "sessions": sessions, "users": {sid: u for u in users for sid in self.sessions.get(u, [])}}

    def api_usersim_log(self, user, what):
        self.logged.append((user, what))

    def api_command(self, data):
        return {"ok": True}

    def api_health(self):
        return {"ok": True}


class _RecordingSim:
    """The simulator's side: its real HTTP handler, with a relay check that trusts the test."""

    def __init__(self):
        self.calls, self.scenarios = [], {}
        self.pclink = self

    def do(self, name, params):
        self.calls.append((name, dict(params)))
        return {"ok": True, "action": name, "params": params}


@pytest.fixture()
def relayed(monkeypatch):
    sim = _RecordingSim()
    seen_auth = []

    def trust(ip, port, server_port):
        return ip == "127.0.0.1"

    handler = usersim.make_handler(sim, "simulator-token", None, trust)

    class Recording(handler):
        def parse_request(self):
            ok = super().parse_request()
            seen_auth.append(self.headers.get("Authorization"))
            return ok

    sim_srv = usersim.bind_server(Recording, "127.0.0.1", 0, tries=1)
    threading.Thread(target=sim_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    sim_port = sim_srv.server_address[1]
    sessions_of = {2: sim_port}   # kevin's session runs a simulator, anna's does not
    monkeypatch.setattr(relay, "find", lambda sessions: [{"port": sessions_of[s], "pid": 1, "session": s, "version": "1"}
                                                         for s in sessions if s in sessions_of])
    backend = RelayBackend()
    cfg = ApiConfig(enabled=True, host="127.0.0.1", port=0, token="everyday-token", admin_token="admin-token",
                    read_token="read-token")
    api = ApiServer(cfg, backend)
    api.start()
    yield api, backend, sim, seen_auth, sessions_of
    api.stop()
    sim_srv.shutdown()
    sim_srv.server_close()


def _call(api, method, path, body=None, token="admin-token"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{api.port}{path}", data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            raw, ctype = resp.read(), resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "json" in ctype else raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def test_relay_needs_the_admin_token(relayed):
    api, backend, sim, _auth, _s = relayed
    assert _call(api, "GET", "/api/usersim/kevin/status", token=None)[0] == 401
    assert _call(api, "GET", "/api/usersim/kevin/status", token="read-token")[0] == 403
    assert _call(api, "GET", "/api/usersim/kevin/status", token="everyday-token")[0] == 403
    assert _call(api, "POST", "/api/usersim/kevin/do", {"action": "lock"}, token="everyday-token")[0] == 403
    assert sim.calls == []


def test_relay_off_passes_nothing(relayed):
    api, backend, sim, _auth, _s = relayed
    backend.on = False
    status, body = _call(api, "GET", "/api/usersim/kevin/status")
    assert status == 403 and "off" in body["error"]
    assert _call(api, "GET", "/api/usersim")[0] == 403
    assert sim.calls == []


def test_relay_forwards_without_any_token(relayed):
    api, backend, sim, seen_auth, _s = relayed
    status, body = _call(api, "GET", "/api/usersim/kevin/status")
    assert status == 200 and body["action"] == "status"
    status, body = _call(api, "GET", "/api/usersim/Kevin/events?since=5&token=admin-token")
    assert status == 200 and sim.calls[-1] == ("events", {"since": 5})
    status, body = _call(api, "POST", "/api/usersim/kevin/do", {"action": "fake_app", "name": "x.exe"})
    assert status == 200 and sim.calls[-1] == ("fake_app", {"name": "x.exe"})
    assert all(a is None for a in seen_auth)                 # neither the header ...
    assert backend.logged == [("kevin", "POST /do fake_app")]   # ... and only what acts is logged
    status, body = _call(api, "POST", "/api/usersim/kevin/scenario", {"name": "smoke", "wait": True})
    assert status == 200 and sim.calls[-1] == ("scenario", {"name": "smoke", "wait": True})
    assert backend.logged[-1] == ("kevin", "POST /scenario smoke")


def test_relay_lists_and_says_what_is_missing(relayed):
    api, backend, sim, _auth, sessions_of = relayed
    status, body = _call(api, "GET", "/api/usersim")
    assert status == 200 and [(s["user"], s["session"]) for s in body["simulators"]] == [("kevin", 2)]
    status, body = _call(api, "GET", "/api/usersim/anna/status")
    assert status == 404 and "no user simulator" in body["error"]
    status, body = _call(api, "GET", "/api/usersim/nobody/status")
    assert status == 404 and "no session" in body["error"]
    assert _call(api, "GET", "/api/usersim/kevin/../../api/config")[0] == 404
    sessions_of[2] = 1   # the simulator went away: nothing listens there any more
    status, body = _call(api, "GET", "/api/usersim/kevin/status")
    assert status == 502 and "did not answer" in body["error"]


def test_relay_passes_no_screenshot_in_workplace_mode(relayed, monkeypatch):
    api, backend, sim, _auth, _s = relayed
    monkeypatch.setattr(usersim, "screenshot_png", lambda scale=1.0: (b"\x89PNG-shot", 1, 1))
    status, body = _call(api, "GET", "/api/usersim/kevin/screenshot")
    assert status == 200 and body == b"\x89PNG-shot"
    backend.workplace = True
    for method, path, payload in (("GET", "/api/usersim/kevin/screenshot", None),
                                  ("GET", "/api/usersim/kevin/do/screenshot", None),
                                  ("POST", "/api/usersim/kevin/do", {"action": "screenshot"})):
        status, body = _call(api, method, path, payload)
        assert status == 403 and "workplace" in body["error"], path
    assert not any(c[0] == "screenshot" for c in sim.calls)
    assert _call(api, "GET", "/api/usersim/kevin/status")[0] == 200   # the rest goes on


def test_switching_the_relay_on_is_admin_level():
    assert is_admin_command({"action": "set", "entity": "usersim_relay", "value": "ON"})
    assert is_admin_command({"action": "set", "entity": "usersim_relay", "value": True})
    assert not is_admin_command({"action": "set", "entity": "usersim_relay", "value": "OFF"})
    assert is_admin_command({"action": "usersim_relay"})
    assert is_admin_command({"action": "usersim_relay", "on": "true", "hours": 2})
    assert not is_admin_command({"action": "usersim_relay", "on": False})


# -- the service side: switch, command, expiry ------------------------------------------------
def _entity(orch, key):
    return next((e for e in orch.api_entities()["entities"] if e["key"] == key), None)


def test_switch_command_and_expiry():
    orch, sessions, _blocker, api = build(datetime(2026, 12, 4, 10, 0, 0))
    sessions.sessions = [session("kevin", 2)]
    orch.tick()
    switch = _entity(orch, "usersim_relay")
    assert switch["platform"] == "switch" and switch["enabled"] is False and switch["category"] == "config"
    assert switch["attributes"] == "usersim_relay_details" and switch["command"] == "usersim_relay"
    assert api.pc["usersim_relay"] is False and orch.api_usersim("kevin")["on"] is False
    result = orch.api_command({"action": "set", "entity": "usersim_relay", "value": "ON"})
    assert result["ok"] and result["on"]
    orch.tick()
    assert api.pc["usersim_relay"] is True
    assert api.pc["usersim_relay_details"]["until"].startswith("2026-12-04T18:00")
    state = orch.api_usersim("kevin")
    assert state["on"] and state["sessions"] == [2] and state["users"] == {2: "kevin"} and not state["workplace"]
    assert orch.api_usersim("nobody")["sessions"] == []
    orch.api_usersim_log("kevin", "POST /do fake_app")
    orch._holder["now"] += timedelta(hours=8, seconds=1)   # its time is up
    orch.tick()
    assert api.pc["usersim_relay"] is False
    kinds = [(e["kind"], e["detail"]) for e in orch.api_events(20, None)]
    assert ("usersim_relay", "off: its time was up") in kinds
    assert ("usersim", "POST /do fake_app") in kinds
    assert any(k == "usersim_relay" and d.startswith("on for 8 h") for k, d in kinds)


def test_json_command_hours_and_off():
    orch, sessions, _blocker, api = build(datetime(2026, 12, 4, 10, 0, 0))
    result = orch.api_command({"action": "usersim_relay", "on": True, "hours": 2})
    assert result["ok"] and result["until"].startswith("2026-12-04T12:00")
    assert orch.api_command({"action": "usersim_relay", "hours": "lots"})["ok"] is False
    assert orch.api_command({"action": "usersim_relay", "on": False}) == {"ok": True, "on": False}
    orch.tick()
    assert api.pc["usersim_relay"] is False
    assert orch.api_command({"action": "set", "entity": "usersim_relay", "value": "OFF"})["ok"]   # off when off: fine


def test_relay_switch_in_workplace_mode_too():
    orch, sessions, _blocker, api = build(datetime(2026, 12, 4, 10, 0, 0), yaml_text="""
        device: {name: Office}
        telemetry: {interval_seconds: 0}
        mode: workplace
        workplace: {work_apps: [excel.exe]}
    """)
    assert _entity(orch, "usersim_relay") is not None
    assert orch.api_command({"action": "usersim_relay", "on": True})["ok"]
    assert orch.api_usersim(None)["workplace"] is True


# -- on Windows: whom the simulator trusts without a token --------------------------------------
@pytest.mark.skipif(sys.platform != "win32", reason="the TCP owner table is Windows'")
def test_simulator_trusts_only_the_relay_process():
    trust = usersim.RelayTrust(extra_pids=(os.getpid(),))
    sim = _RecordingSim()
    # on a simulator port, so that the relay's finder looks at it
    srv = usersim.bind_server(usersim.make_handler(sim, "simulator-token", None, trust), "127.0.0.1",
                              relay.SIMULATOR_PORTS[0], tries=len(relay.SIMULATOR_PORTS))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = srv.server_address[1]
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/status", timeout=10) as resp:   # this process: the "relay"
            assert resp.status == 200
        code = ("import urllib.request as u, urllib.error as e\n"
                f"try:\n    print(u.build_opener(u.ProxyHandler({{}})).open('http://127.0.0.1:{port}/status', timeout=10).status)\n"
                "except e.HTTPError as x:\n    print(x.code)\n")
        other = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        assert other.stdout.strip() == "401"   # any other process needs the simulator's token
        assert not usersim.RelayTrust(enabled=False, extra_pids=(os.getpid(),))("127.0.0.1", 1, port)
        found = relay.find([usersim.my_session()])
        assert any(f["port"] == port for f in found)
    finally:
        srv.shutdown()
        srv.server_close()
