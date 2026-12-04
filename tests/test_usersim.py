"""The PC Link user simulator (tools/usersim): its pure helpers and its HTTP server, on any OS.

The Windows side (windows, input, screenshots, stand-in programs) is exercised by running it
(``usersim.py selftest --window``, and the ``smoke`` scenario against a real PC Link)."""
from __future__ import annotations

import importlib.util
import json
import os
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("usersim", os.path.join(ROOT, "tools", "usersim", "usersim.py"))
usersim = importlib.util.module_from_spec(_spec)
sys.modules["usersim"] = usersim   # dataclasses look their module up
_spec.loader.exec_module(usersim)


# -- values and names ---------------------------------------------------------------------
def test_parse_value_and_kv():
    assert usersim.parse_value("5") == 5
    assert usersim.parse_value("true") is True
    assert usersim.parse_value('{"a": [1]}') == {"a": [1]}
    assert usersim.parse_value("notepad.exe") == "notepad.exe"
    assert usersim.parse_value("0123") == "0123"
    assert usersim.parse_kv(["name=Roblox.exe", "fullscreen=true", "title=a=b"]) == {
        "name": "Roblox.exe", "fullscreen": True, "title": "a=b"}
    with pytest.raises(usersim.UsageError):
        usersim.parse_kv(["smoke"])
    with pytest.raises(usersim.UsageError):
        usersim.parse_kv(["=x"])


@pytest.mark.parametrize("name, expected", [
    ("RobloxPlayerBeta.exe", "RobloxPlayerBeta.exe"), ("minecraft", "minecraft.exe"), ("vlc.EXE", "vlc.EXE"),
    ("Amazon Video.exe", "Amazon Video.exe"),
])
def test_valid_exe_name(name, expected):
    assert usersim.valid_exe_name(name) == expected


@pytest.mark.parametrize("name", ["", ".exe", "..\\evil.exe", "a/b.exe", "c:x.exe", "con.exe", "NUL", "a*.exe",
                                  "x" * 130, "tab\there.exe", ".hidden.exe"])
def test_invalid_exe_name(name):
    with pytest.raises(usersim.UsageError):
        usersim.valid_exe_name(name)


def test_safe_subdir():
    assert usersim.safe_subdir("") == ""
    assert usersim.safe_subdir("steamapps\\common\\Game") == os.path.join("steamapps", "common", "Game")
    assert usersim.safe_subdir("./a//b/") == os.path.join("a", "b")
    for bad in ("..", "a/../../b", "C:\\Windows", "a/b?", "a/b."):
        with pytest.raises(usersim.UsageError):
            usersim.safe_subdir(bad)


def test_check_url():
    assert usersim.check_url("youtube.com") == "https://youtube.com"
    assert usersim.check_url("http://x.org/p?q=1") == "http://x.org/p?q=1"
    for bad in ("", "javascript:alert(1)", "file:///C:/x", "ms-settings:"):
        with pytest.raises(usersim.UsageError):
            usersim.check_url(bad)
    assert usersim.check_url("localhost:8080/x") == "https://localhost:8080/x"
    assert usersim.url_host("https://Docs.Google.com/x") == "docs.google.com"


def test_exit_meaning():
    assert "PC Link" in usersim.exit_meaning(15)
    assert "normally" in usersim.exit_meaning(0)
    assert usersim.exit_meaning(None) == "still running"
    assert "0xC000013A" in usersim.exit_meaning(0xC000013A)
    assert "log off" in usersim.exit_meaning(0x40010004)


def test_keys():
    assert usersim.parse_combo("ctrl+w") == [0x11, 0x57]
    assert usersim.parse_combo("Ctrl + Shift + T") == [0x11, 0x10, 0x54]
    assert usersim.parse_combo("f5") == [0x74]
    assert usersim.parse_combo("f24") == [0x87]
    assert usersim.parse_combo("win+d") == [0x5B, 0x44]
    assert usersim.key_code("0x7e") == 0x7E
    for bad in ("", "ctrl+nosuchkey", "f25", "0xzz"):
        with pytest.raises(usersim.UsageError):
            usersim.parse_combo(bad)


def test_browser_command():
    assert usersim.browser_command("edge", "e.exe", "https://a") == ["e.exe", "--new-window", "https://a"]
    assert usersim.browser_command("edge", "e.exe", "https://a", private=True) == ["e.exe", "--inprivate", "https://a"]
    assert usersim.browser_command("firefox", "f.exe", "https://a", private=True) == ["f.exe", "-private-window", "https://a"]
    assert usersim.browser_command("other", "x.exe", "https://a") == ["x.exe", "--new-window", "https://a"]
    assert usersim.browser_for_progid("MSEdgeHTM") == "edge"
    assert usersim.browser_for_progid("FirefoxURL-308046B0AF4A39CB") == "firefox"
    assert usersim.browser_for_progid("ChromeHTML") == "chrome"
    assert usersim.browser_for_progid("SomethingElse") is None


def test_page_core():
    zw = "\u200b"
    assert usersim.page_core(f"Example Domain and 1 more page - Profile 1 - Microsoft{zw} Edge") == "example domain"
    assert usersim.page_core("Example Domain and 3 more pages - Microsoft Edge") == "example domain"
    assert usersim.page_core("YouTube - Google Chrome") == "youtube"
    assert usersim.page_core("Example Domain \u2014 Mozilla Firefox") == "example domain"
    assert usersim.page_core("New tab - Profile 1 - Microsoft Edge") == ""
    assert usersim.page_core("") == ""


# -- events -------------------------------------------------------------------------------
def test_match_event():
    ev = {"kind": "process_exit", "id": "f1", "name": "Roblox.exe", "exit_code": 15, "text": ["OK", "5 minutes left"]}
    assert usersim.match_event(ev, {"kind": "process_exit", "id": "f1"})
    assert usersim.match_event(ev, {"name": "roblox.exe"})
    assert usersim.match_event(ev, {"kind": ["dialog", "process_exit"]})
    assert usersim.match_event(ev, {"text~": "minutes"})
    assert usersim.match_event(ev, {"text~": ["nope", "MINUTES"]})
    assert usersim.match_event(ev, {"exit_code>": 10, "exit_code<": 16})
    assert not usersim.match_event(ev, {"exit_code>": 15})
    assert not usersim.match_event(ev, {"id": "f2"})
    assert not usersim.match_event(ev, {"missing~": "x"})
    assert not usersim.match_event(ev, {"name>": 3})
    assert usersim.match_event(ev, {})


def test_event_log_persists_and_waits(tmp_path):
    path = str(tmp_path / "events.jsonl")
    log = usersim.EventLog(path)
    assert log.previous is None
    log.add("started", user="kid")
    ev = log.add("process_exit", id="f1", exit_code=15, kind="ignored", skipped=None)
    assert ev["kind"] == "process_exit" and "skipped" not in ev
    assert [e["seq"] for e in log.query(0)] == [1, 2]
    assert log.query(1, {"kind": "process_exit"})[0]["exit_code"] == 15

    def later():
        time.sleep(0.2)
        log.add("notification", title="PC Link", text="5 minutes left")

    threading.Thread(target=later).start()
    hits = log.wait(2, {"kind": "notification", "text~": "minutes"}, timeout=5)
    assert hits and hits[0]["seq"] == 3
    assert log.wait(3, {"kind": "nothing"}, timeout=0.1) == []
    log.close()
    again = usersim.EventLog(path)   # a new run: the timeline goes on
    assert again.seq == 3
    assert "without stopping" in again.previous["ended"]
    again.add("stopped")
    again.close()
    third = usersim.EventLog(path)
    assert third.previous["ended"] == "stopped normally"
    assert third.add("started")["seq"] == 5
    third.close()


def test_input_as_pclink_closes_a_window_is_not_taken_for_a_person(tmp_path):
    """ALIEN-17-R4: PC Link's Ctrl+W on a blocked site was reported as somebody using the PC."""
    log = usersim.EventLog(str(tmp_path / "events.jsonl"))
    seq0, now = log.seq, time.time()
    log.add("human_input", count=1, first_t=now - 0.2, last_t=now - 0.1)   # the agent's Ctrl+W
    log.add("window_closed", id="b1", name="chrome.exe", by_simulator=False)
    log.add("human_input", count=3, first_t=now - 60, last_t=now - 50)     # somebody, a minute before
    log.add("window_closed", id="f2", name="probe.exe", by_simulator=True)  # the simulator's own close
    notes = []
    run = type("Run", (), {"note": staticmethod(notes.append)})()
    holder = type("Sim", (), {"events": log})()
    humans = usersim.Simulator._humans_besides_pclink(holder, seq0, run)
    assert [e["count"] for e in humans] == [3]
    assert len(notes) == 1 and "chrome.exe" in notes[0] and "Ctrl+W" in notes[0]
    log.close()


def test_no_new_message_within_pclinks_30_seconds_is_not_a_warning(tmp_path):
    """PC Link shows the same rule's message at most every 30 s: a site opened again right after
    gets closed without one (ALIEN-17-R4: 3 of 4 runs in a row warned)."""
    log = usersim.EventLog(str(tmp_path / "events.jsonl"))
    log.add("notification", title="TikTok: not allowed now", text="tiktok.com is not allowed.")
    seq0, t0 = log.seq, time.time() + 1
    checks = []

    class Run:
        data: dict = {}

        def check(self, name, ok, detail="", severity="error"):
            checks.append((name, ok, detail))

        def sleep(self, seconds):
            pass

    sim = type("Sim", (), {"events": log})()
    assert usersim._user_feedback(sim, Run(), seq0, True, wait=0, t0=t0) == []
    assert checks[-1][1] is None and "every 30 s" in checks[-1][2]
    assert usersim._user_feedback(sim, Run(), seq0, True, wait=0, t0=t0 + 60) == []   # long before: a warning
    assert checks[-1][1] is False
    log.close()


def test_event_log_rotates(tmp_path):
    path = str(tmp_path / "events.jsonl")
    log = usersim.EventLog(path, max_bytes=2000)
    for i in range(50):
        log.add("tick", n=i)
    log.close()
    assert os.path.exists(path + ".1")
    assert log.query(0)[-1]["n"] == 49


# -- figures ------------------------------------------------------------------------------
def test_find_markers():
    doc = {"users": {"kid": {"activity_details": {"title": "Salary usersimab12title.xlsx", "url": None},
                             "top_sites": {"example.com": 1.0}},
                     "usersimab12key": 1},
           "events": [{"detail": "nothing"}, {"detail": "https://example.com/USERSIMAB12path"}]}
    hits = usersim.find_markers(doc, ["usersimab12"])
    paths = sorted(h["path"] for h in hits)
    assert paths == ["$.events[1].detail", "$.users.kid.activity_details.title", "$.users.usersimab12key"]
    assert usersim.find_markers(None, ["x"]) == []
    assert usersim.find_markers({"a": "b"}, [""]) == []


def test_dig():
    d = {"a": {"b": [10, {"c": 3}]}, "top_apps": {"chrome.exe": 4}}
    assert usersim.dig(d, "a.b.1.c") == 3
    assert usersim.dig(d, ["top_apps", "chrome.exe"]) == 4
    assert usersim.dig(d, "a.x", "default") == "default"
    assert usersim.dig(None, "a") is None


def test_counters_and_expectations():
    before = usersim.counter_snapshot({"used_minutes": 10, "remaining_minutes": 50, "work_details": {"idle_minutes": 1},
                                       "top_apps": {}}, (("top_apps[x]", ["top_apps", "x"]),
                                                         ("top_apps[y]", ["top_apps", "y"])))
    after = usersim.counter_snapshot({"used_minutes": 12.1, "remaining_minutes": 47.9, "work_details": {"idle_minutes": 1},
                                      "top_apps": {"x": 2.0}, "managed": True},
                                     (("top_apps[x]", ["top_apps", "x"]), ("top_apps[y]", ["top_apps", "y"])))
    deltas = usersim.counter_deltas(before, after)
    assert deltas == {"used_minutes": 2.1, "remaining_minutes": -2.1, "work_details.idle_minutes": 0.0,
                      "top_apps[x]": 2.0}
    assert usersim.judge(deltas, "used_minutes", "all", 2.0, 0.5)[0] is True
    assert usersim.judge(deltas, "remaining_minutes", "-all", 2.0, 0.5)[0] is True
    assert usersim.judge(deltas, "work_details.idle_minutes", "none", 2.0, 0.5)[0] is True
    assert usersim.judge(deltas, "used_minutes", 5, 2.0, 0.5)[0] is False
    assert usersim.judge(deltas, "used_minutes+top_apps[x]", "4.1", 2.0, 0.1)[0] is True
    ok, text = usersim.judge(deltas, "work_minutes", "all", 2.0, 0.5)
    assert ok is None and "not in" in text
    assert usersim.judge(deltas, "used_minutes", "lots", 2.0, 0.5)[0] is None


def test_redact_and_brief():
    assert usersim.redact({"pclink_token": "abc", "pin": "1234", "name": "x", "token": ""}) == {
        "pclink_token": "***", "pin": "***", "name": "x", "token": ""}
    assert usersim.brief({"ok": True, "id": "f1", "other": 1}) == "ok=True, id='f1'"
    assert usersim.as_list("a, b,,c") == ["a", "b", "c"]
    assert usersim.as_list(None, ["x"]) == ["x"]


# -- media ------------------------------------------------------------------------------
def test_png_from_bgra():
    # 2 x 2: red, green / blue, white (BGRA)
    bgra = bytes([0, 0, 255, 255, 0, 255, 0, 255, 255, 0, 0, 255, 255, 255, 255, 255])
    png = usersim.png_from_bgra(2, 2, bgra)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, depth, colour = struct.unpack(">IIBB", png[16:26])
    assert (width, height, depth, colour) == (2, 2, 8, 2)
    idat = png.index(b"IDAT")
    size = struct.unpack(">I", png[idat - 4:idat])[0]
    raw = zlib.decompress(png[idat + 4:idat + 4 + size])
    assert raw == b"\x00\xff\x00\x00\x00\xff\x00" + b"\x00\x00\x00\xff\xff\xff\xff"
    with pytest.raises(ValueError):
        usersim.png_from_bgra(3, 3, bgra)


def test_tone_wav():
    wav = usersim.tone_wav(1.0, 440, 0.5, rate=8000)
    assert wav[:4] == b"RIFF" and wav[8:16] == b"WAVEfmt "
    data_len = struct.unpack("<I", wav[40:44])[0]
    assert data_len == len(wav) - 44 and data_len % 2 == 0
    samples = struct.unpack(f"<{data_len // 2}h", wav[44:])
    assert max(samples) <= 16384 and min(samples) >= -16384 and max(samples) > 15000
    assert max(usersim.tone_wav(0.5, 440, 0.0)[44:]) == 0   # silent at volume 0


def test_toast_text_and_filetime():
    payload = ('<toast bannerOnly="true"><visual><binding template="ToastImageAndText02"><image id="1" src="x.png"/>'
               '<text id="1">PC Link</text><text id="2">5 minutes left</text></binding></visual></toast>').encode()
    assert usersim.toast_text(payload) == ["PC Link", "5 minutes left"]
    assert usersim.toast_text(b"\xef\xbb\xbf" + payload) == ["PC Link", "5 minutes left"]
    assert usersim.toast_text("not xml") == []
    assert usersim.toast_text(None) == []
    assert abs(usersim.filetime_to_epoch(134408352407387517) - 1796361640.7) < 1
    assert usersim.filetime_to_epoch(0) is None and usersim.filetime_to_epoch("x") is None


def test_notification_watcher_reads_new_toasts(tmp_path):
    import sqlite3

    db = tmp_path / "wpndatabase.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE NotificationHandler (RecordId INTEGER PRIMARY KEY, PrimaryId TEXT);"
                      "CREATE TABLE Notification ([Order] INTEGER PRIMARY KEY, Id INTEGER, HandlerId INTEGER, Type TEXT,"
                      " Payload BLOB, ArrivalTime INTEGER);"
                      "INSERT INTO NotificationHandler VALUES (1, 'NotifyIconGeneratedAumid_1'), (2, 'Some.App');"
                      "INSERT INTO Notification VALUES (1, 100, 2, 'toast', '<toast><text>old</text></toast>', 0);")
    con.commit()
    watcher = usersim.NotificationWatcher(str(db))
    assert watcher.poll() == []    # what was there before is not news
    con.execute("INSERT INTO Notification VALUES (2, 101, 1, 'toast', '<toast><text>PC Link</text><text>Time is up"
                "</text></toast>', 134408352407387517)")
    con.execute("INSERT INTO Notification VALUES (3, 102, 2, 'badge', '<badge/>', 0)")
    con.execute("DELETE FROM Notification WHERE Id = 100")
    con.commit()
    new = watcher.poll()
    assert [(n["id"], n["title"], n["text"], n["tray_balloon"]) for n in new] == [(101, "PC Link", "Time is up", True)]
    con.execute("INSERT INTO Notification VALUES (4, 99, 2, 'toast', '<toast><text>a lower id</text></toast>', 0)")
    con.commit()
    assert [n["title"] for n in watcher.poll()] == ["a lower id"]   # ids are not assumed to grow
    assert watcher.poll() == []
    con.close()
    assert usersim.NotificationWatcher(str(tmp_path / "none.db")).poll() == []


def test_tick_within_knows_its_own_input():
    assert usersim.tick_within(1000, 990, 1010)
    assert usersim.tick_within(950, 1000, 1010)            # within the slack
    assert not usersim.tick_within(900, 1000, 1010)
    assert not usersim.tick_within(1200, 1000, 1010)
    assert usersim.tick_within(5, 0xFFFFFFF0, 10)          # GetTickCount wrapped around
    assert not usersim.tick_within(0x7FFFFFFF, 0xFFFFFFF0, 10)


# -- access -------------------------------------------------------------------------------
def test_ip_allowed():
    assert usersim.ip_allowed("127.0.0.1")
    assert usersim.ip_allowed("::1")
    assert usersim.ip_allowed("192.168.1.55")
    assert usersim.ip_allowed("10.0.0.2")
    assert usersim.ip_allowed("::ffff:192.168.1.55")
    assert not usersim.ip_allowed("8.8.8.8")
    assert not usersim.ip_allowed("not an ip")
    assert usersim.ip_allowed("192.168.1.55", ["192.168.1.55/32"])
    assert not usersim.ip_allowed("192.168.1.56", ["192.168.1.55"])
    assert usersim.ip_allowed("127.0.0.1", ["192.168.1.55"])


def test_bearer_ok():
    assert usersim.bearer_ok("Bearer abc", None, "abc")
    assert usersim.bearer_ok("bearer abc ", None, "abc")
    assert usersim.bearer_ok(None, "abc", "abc")
    assert not usersim.bearer_ok("Bearer abd", None, "abc")
    assert not usersim.bearer_ok(None, None, "abc")
    assert not usersim.bearer_ok("Bearer ", None, "")
    assert not usersim.bearer_ok("Basic abc", None, "abc")


def test_build_request():
    assert usersim.build_request("ping", []) == ("GET", "/ping", None)
    assert usersim.build_request("status", []) == ("GET", "/status", None)
    method, path, body = usersim.build_request("events", ["since=4", "kind=dialog,notification"])
    assert method == "GET" and path.startswith("/events?") and "since=4" in path and "kind=dialog%2Cnotification" in path
    assert usersim.build_request("scenario", ["smoke", "wait=true"]) == ("POST", "/scenario", {"name": "smoke", "wait": True})
    assert usersim.build_request("result", ["s1", "wait=30"]) == ("GET", "/scenario?id=s1&wait=30", None)
    assert usersim.build_request("cancel", ["s1"]) == ("POST", "/scenario/cancel", {"id": "s1"})
    assert usersim.build_request("do", ["fake_app", "name=x.exe"]) == ("POST", "/do", {"action": "fake_app", "name": "x.exe"})
    assert usersim.build_request("fake_app", ["name=x.exe", "fullscreen=true"]) == (
        "POST", "/do", {"action": "fake_app", "name": "x.exe", "fullscreen": True})
    for verb, args in (("scenario", []), ("scenario", ["a=b"]), ("do", []), ("result", [])):
        with pytest.raises(usersim.UsageError):
            usersim.build_request(verb, args)


def test_every_action_and_scenario_is_documented():
    assert {"status", "fake_app", "open_url", "wait_for", "kill_agent", "screenshot"} <= set(usersim.ACTIONS)
    assert {"smoke", "classify", "measure", "presence", "blocked_app", "blocked_site", "time_up", "tamper_agent",
            "security", "workplace_privacy"} == set(usersim.SCENARIOS)
    for name, (_fn, doc, _logged) in usersim.ACTIONS.items():
        assert doc, name
    for name, (_fn, doc) in usersim.SCENARIOS.items():
        assert len(doc) > 40, name


# -- the HTTP server, with a stand-in for the simulator -------------------------------------
class _FakeSim:
    def __init__(self):
        self.calls = []
        self.scenarios = {}
        self.pclink = self

    def do(self, name, params):
        self.calls.append((name, dict(params)))
        return {"ok": True, "action": name, "params": params}

    def request(self, method, path, body=None):
        self.calls.append(("pclink", method, path, body))
        return 200, {"ok": True, "path": path}


@pytest.fixture()
def server():
    sim = _FakeSim()
    srv = usersim.bind_server(usersim.make_handler(sim, "s3cret", None), "127.0.0.1", 0, tries=1)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield sim, f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _call(url, method="GET", body=None, token="s3cret"):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_server_needs_the_token(server):
    sim, url = server
    assert _call(url + "/ping", token=None)[0] == 200
    assert _call(url + "/status", token=None)[0] == 401
    assert _call(url + "/status", token="wrong")[0] == 401
    assert _call(url + "/do", "POST", {"action": "lock"}, token=None)[0] == 401
    assert _call(url + "/status?token=s3cret", token=None)[0] == 200     # a GET may carry it in the query
    assert _call(url + "/do?token=s3cret", "POST", {"action": "lock"}, token=None)[0] == 401   # a POST may not
    assert not any(c[0] == "lock" for c in sim.calls)


def test_server_routes(server):
    sim, url = server
    status, body = _call(url + "/do", "POST", {"action": "fake_app", "name": "x.exe", "fullscreen": True})
    assert status == 200 and sim.calls[-1] == ("fake_app", {"name": "x.exe", "fullscreen": True})
    _call(url + "/do/wait_for?kind=process_exit&timeout=5")
    assert sim.calls[-1] == ("wait_for", {"kind": "process_exit", "timeout": 5})
    _call(url + "/events?since=3&kind=dialog")
    assert sim.calls[-1] == ("events", {"since": 3, "kind": "dialog"})
    _call(url + "/scenario", "POST", {"name": "smoke", "wait": True})
    assert sim.calls[-1] == ("scenario", {"name": "smoke", "wait": True})
    _call(url + "/scenario?id=s1")
    assert sim.calls[-1] == ("scenario_result", {"id": "s1"})
    status, body = _call(url + "/pclink/api/users?n=5")
    assert status == 200 and body["status"] == 200 and sim.calls[-1] == ("pclink", "GET", "/api/users?n=5", None)
    assert _call(url + "/do", "POST", {})[0] == 400
    assert _call(url + "/nothing")[0] == 404


def test_server_refuses_bad_bodies(server):
    _sim, url = server
    req = urllib.request.Request(url + "/do", data=b"not json", method="POST",
                                 headers={"Authorization": "Bearer s3cret", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with pytest.raises(urllib.error.HTTPError) as err:
        opener.open(req, timeout=10)
    assert err.value.code == 400
    assert _call(url + "/do", "POST", [1, 2])[0] == 400


def test_server_refuses_other_networks():
    sim = _FakeSim()
    srv = usersim.bind_server(usersim.make_handler(sim, "s3cret", ["10.9.9.9/32"]), "127.0.0.1", 0, tries=1)
    handler = srv.RequestHandlerClass
    assert handler is not None
    srv.server_close()
    assert usersim.ip_allowed("127.0.0.1", ["10.9.9.9/32"])          # this PC always
    assert not usersim.ip_allowed("192.168.1.20", ["10.9.9.9/32"])   # the rest only when allowed


def test_cli_without_windows_says_so(monkeypatch, capsys):
    monkeypatch.setattr(usersim, "IS_WIN", False)
    assert usersim.main(["serve"]) == 2
    assert "Windows" in capsys.readouterr().err
    assert usersim.main(["version"]) == 0
    assert usersim.VERSION in capsys.readouterr().out
    assert usersim.main(["nonsense"]) == 2


# -- PC Link's relay ------------------------------------------------------------------------
def test_tcp_owner_and_relay_url():
    rows = [("127.0.0.1", 47400, "127.0.0.1", 50123, 900), ("127.0.0.1", 50123, "127.0.0.1", 47400, 5996)]
    assert usersim.tcp_owner(rows, ("127.0.0.1", 50123), ("127.0.0.1", 47400)) == 5996
    assert usersim.tcp_owner(rows, ("127.0.0.1", 47400), ("127.0.0.1", 50123)) == 900
    assert usersim.tcp_owner(rows, ("127.0.0.1", 1), ("127.0.0.1", 47400)) is None
    assert usersim.relay_url("https://127.0.0.1:47392", "192.168.1.56", "Luca") == \
        "https://192.168.1.56:47392/api/usersim/luca"
    assert usersim.relay_url("http://127.0.0.1:8080", None, "anna b") == "http://127.0.0.1:8080/api/usersim/anna%20b"
    assert usersim.relay_url(None, "192.168.1.56", "luca") is None


def test_server_takes_the_relay_without_a_token():
    sim = _FakeSim()
    asked = []

    def relay(ip, port, server_port):
        asked.append((ip, server_port))
        return relay.answer

    relay.answer = True
    srv = usersim.bind_server(usersim.make_handler(sim, "s3cret", None, relay), "127.0.0.1", 0, tries=1)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert _call(url + "/status", token=None)[0] == 200
        assert asked[-1] == ("127.0.0.1", srv.server_address[1])
        relay.answer = False
        assert _call(url + "/status", token=None)[0] == 401
        assert _call(url + "/status")[0] == 200            # the token works whatever the relay says
        n = len(asked)
        assert _call(url + "/status")[0] == 200
        assert len(asked) == n                             # and the relay is not even asked then
    finally:
        srv.shutdown()
        srv.server_close()


def test_rank_ipv4s_puts_the_home_network_first():
    assert usersim.rank_ipv4s(["10.0.10.2", "192.168.1.55", "172.20.0.1"], "172.20.0.1") == [
        "192.168.1.55", "172.20.0.1", "10.0.10.2"]
    assert usersim.rank_ipv4s(["192.168.229.1", "192.168.1.55", "10.0.10.2"], "10.0.10.2")[0] == "192.168.1.55"
    assert usersim.rank_ipv4s(["10.0.0.5", "10.0.0.5"], None) == ["10.0.0.5"]
    assert usersim.rank_ipv4s([], None) == []
