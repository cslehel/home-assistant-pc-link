"""Workplace mode (docs/WORKPLACE.md): employee activity statistics instead of parental control.

What it must do: split time into work / other / idle / away / locked, record nothing of excluded
accounts or outside the work hours, keep no window title, page address or media title, take no
screenshots, show the tray indicator, let every employee see their own figures (and only theirs),
and lift the login blocks of parental mode on the switch.
"""
import json
import threading
import types
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

import pytest
import yaml

from pclink.agent import main as agent_main
from pclink.agent.tray import menu_entries
from pclink.api import ApiServer, is_admin_command
from pclink.config import ApiConfig, Config, ConfigError, WorkplaceConfig, parse_workplace, text_with_mode
from pclink.core import SETTING_MODE, Orchestrator
from pclink.models import Activity, AgentReport, ForegroundInfo, MediaInfo
from pclink.store import Store
from pclink.webui import MY_PAGE
from pclink.workplace import (MyDataLinks, in_work_hours, is_work, redact_report, site_verdict, work_kind)

from .test_orchestrator import FakeAgentServer, FakeApi, FakeBlocker, FakeSessions, attach, report, session

MONDAY = datetime(2026, 11, 30, 10, 0, 0)     # a Monday, within 08:00-17:00
SATURDAY = datetime(2026, 12, 5, 10, 0, 0)

WORKPLACE_YAML = """
device: {name: OfficePC}
telemetry: {interval_seconds: 0}
mode: workplace
activity:
  site_categories: {wikipedia.org: reference}
workplace:
  work_apps: [excel.exe, winword.exe]
  work_sites: [github.com, docs.google.com]
  work_categories: [reference]
  work_hours: {mon-fri: "08:00-17:00"}
  exclude_users: [admin]
time_limits:
  users:
    - {name: kevin, daily_limit_minutes: 60}
"""


@pytest.fixture(autouse=True)
def no_hidden_step_failures(monkeypatch):
    finish = Orchestrator._finish_tick

    def strict(self, now_ts):
        assert not self._failing_steps, self._failing_steps
        finish(self, now_ts)

    monkeypatch.setattr(Orchestrator, "_finish_tick", strict)


def config(text=WORKPLACE_YAML):
    return Config.from_dict(yaml.safe_load(text))


def build(now, text=WORKPLACE_YAML, store=None, blocker=None):
    cfg = config(text)
    cfg.api.enabled, cfg.api.push_interval_seconds = True, 0
    holder = {"now": now}
    sessions, api, agents = FakeSessions(), FakeApi(), FakeAgentServer()
    orch = Orchestrator(cfg, store=store or Store(":memory:"), sessions=sessions, blocker=blocker or FakeBlocker(),
                        api=api, clock=lambda: holder["now"], agent_server=agents)
    orch._holder = holder
    return orch, sessions, api, agents


def step(orch, sessions, seconds=30):
    orch._holder["now"] += timedelta(seconds=seconds)
    orch.tick()


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------

def test_workplace_mode_sets_parental_control_aside():
    cfg = config(WORKPLACE_YAML + "screenshots: {enabled: true}\nagent: {tray_icon: false}\n")
    assert cfg.workplace_mode and cfg.mode == "workplace"
    assert cfg.time_limits.users == [] and [p.name for p in cfg.parental_users] == ["kevin"]
    assert cfg.screenshots.enabled is False and cfg.agent.tray_icon is True
    assert not cfg.time_limits.manage_unknown_users
    wp = cfg.workplace
    assert wp.work_apps == ["excel.exe", "winword.exe"] and wp.work_sites == ["github.com", "docs.google.com"]
    assert wp.work_windows[0] == [(480, 1020)] and wp.work_windows[5] == [] and wp.has_work_hours


def test_parental_mode_is_the_default_and_keeps_its_users():
    cfg = config("time_limits: {users: [{name: kevin, daily_limit_minutes: 60}]}")
    assert cfg.mode == "parental" and not cfg.workplace_mode
    assert [p.name for p in cfg.time_limits.users] == ["kevin"] and cfg.parental_users == []


@pytest.mark.parametrize("text, message", [
    ("mode: office", "mode must be"),
    ("mode: workplace\nworkplace: {my_data_port: 47392}", "my_data_port"),
    ("workplace: {work_hours: {someday: '08:00-17:00'}}", "work_hours"),
    ("workplace: {work_hours: '17:00-17:00'}", "work_hours"),
    ("workplace: [excel.exe]", "workplace must be a mapping"),
])
def test_bad_workplace_settings_are_refused(text, message):
    with pytest.raises(ConfigError, match=message):
        config(text)


def test_work_hours_always_means_not_set_and_the_notice_is_cut():
    wp = parse_workplace({"work_hours": "always", "notice": "x" * 400})
    assert not wp.has_work_hours and len(wp.notice) == 255


# ---------------------------------------------------------------------------
# pure logic
# ---------------------------------------------------------------------------

def _wp(**kw):
    base = dict(work_apps=["excel.exe", "chrome.exe"], work_sites=["github.com", "docs.google.com"],
                work_categories=["reference"])
    base.update(kw)
    return WorkplaceConfig(**base)


def test_what_counts_as_work():
    wp = _wp()
    assert is_work(wp, Activity(category="app", app="EXCEL.EXE"))
    assert not is_work(wp, Activity(category="app", app="spotify.exe"))
    assert is_work(wp, Activity(category="browsing", app="chrome.exe", domain="github.com"))
    assert is_work(wp, Activity(category="browsing", app="msedge.exe", domain="gist.github.com"))
    # the statistics say google.com, the full address says docs.google.com
    assert is_work(wp, Activity(category="browsing", app="msedge.exe", domain="google.com", url="http://docs.google.com"))
    assert not is_work(wp, Activity(category="browsing", app="chrome.exe", domain="google.com", url="http://mail.google.com"))
    assert not is_work(wp, Activity(category="browsing", app="chrome.exe", domain="youtube.com"))
    assert is_work(wp, Activity(category="reference", app="msedge.exe", domain="wikipedia.org"))
    # a browser on the work list covers only its windows without a page
    assert is_work(wp, Activity(category="browsing", app="chrome.exe"))
    assert not is_work(wp, Activity(category="browsing", app="msedge.exe"))
    # a web app whose address could not be read
    unknown = Activity(category="browsing", app="chrome.exe", domain="github.com", site_unknown=True)
    assert not is_work(wp, unknown) and is_work(_wp(unknown_sites_are_work=True), unknown)
    assert not is_work(wp, Activity(category="gaming", app="game.exe"))
    assert is_work(_wp(work_categories=["gaming"]), Activity(category="gaming", app="game.exe"))
    assert not is_work(wp, Activity(category="idle", app="excel.exe"))


def test_how_a_moment_is_booked():
    wp = _wp()
    assert work_kind(wp, Activity(category="app", app="excel.exe"), "active") == "work"
    assert work_kind(wp, Activity(category="app", app="steam.exe"), "passive") == "other"
    assert work_kind(wp, Activity(category="idle"), "idle") == "idle"
    assert work_kind(wp, Activity(category="away"), "away") == "away"
    assert work_kind(wp, Activity(category="locked"), "locked") == "locked"
    assert work_kind(wp, Activity(category="none"), "active") == "unknown"


def test_work_hours():
    assert in_work_hours(WorkplaceConfig(), SATURDAY)   # not set: always
    wp = parse_workplace({"work_hours": {"mon-fri": "08:00-17:00", "sat": "22:00-02:00"}})
    assert in_work_hours(wp, MONDAY)
    assert not in_work_hours(wp, MONDAY.replace(hour=7, minute=59)) and not in_work_hours(wp, MONDAY.replace(hour=17))
    assert not in_work_hours(wp, SATURDAY)
    assert in_work_hours(wp, SATURDAY.replace(hour=23)) and in_work_hours(wp, SATURDAY.replace(day=6, hour=1))
    assert not in_work_hours(wp, SATURDAY.replace(day=6, hour=3))


def test_a_report_keeps_no_title_address_or_media_title():
    rep = AgentReport(session_id=2, ts=0.0, foreground=ForegroundInfo(pid=5, name="chrome.exe", title="Inbox (3) - private"),
                      url="https://mail.example.com/u/0/?q=secret#inbox", domain="example.com",
                      media=MediaInfo(title="Song", artist="Band", app="spotify.exe", status="playing", source="gsmtc"))
    out = redact_report(rep)
    assert out.foreground.title == "" and out.foreground.name == "chrome.exe"
    assert out.url is None and out.host == "mail.example.com" and out.domain == "example.com"
    assert out.media.title == "" and out.media.artist == "" and out.media.is_playing
    assert rep.foreground.title == "Inbox (3) - private"   # the original is left alone


def test_site_verdicts_of_the_statistics():
    wp = _wp()
    assert site_verdict(wp, "github.com") == "work"
    assert site_verdict(wp, "google.com") == "partly"    # docs.google.com is work, the rest is not
    assert site_verdict(wp, "youtube.com") == "other"
    assert site_verdict(wp, "wikipedia.org", "reference") == "work"


def test_my_data_links():
    clock = {"t": 0.0}
    links = MyDataLinks(ttl=100, per_user=2, clock=lambda: clock["t"])
    a1 = links.issue("Anna")
    assert links.user(a1) == "anna" and links.user("nope") is None and links.user(None) is None
    assert links.user("x" * 500) is None
    clock["t"] = 1.0
    a2 = links.issue("anna")
    clock["t"] = 2.0
    a3, b = links.issue("anna"), links.issue("bob")
    assert links.user(a1) is None and links.user(a2) == links.user(a3) == "anna"   # two at a time: the oldest went
    assert links.user(b) == "bob" and len(links) == 3
    clock["t"] = 101.0
    assert links.user(a2) is None and links.user(a3) == "anna"                      # each expires on its own
    clock["t"] = 102.0
    assert links.user(a3) is None and links.user(b) is None
    b = links.issue("bob")
    links.forget("bob")
    assert links.user(b) is None


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------

def test_work_figures_are_stored_and_purged(tmp_path):
    path = str(tmp_path / "pclink.db")
    store = Store(path)
    today = date(2026, 11, 30)
    store.add_work("Anna", today, "work", 60)
    store.add_work("anna", today, "work", 30)
    store.add_work("anna", today, "idle", 10)
    store.add_work("anna", today - timedelta(days=100), "other", 5)
    store.flush()
    store.close()
    store = Store(path)
    assert store.work_day("anna", today) == {"work": 90.0, "idle": 10.0}
    assert store.work_range("anna", today - timedelta(days=1), today)["work"] == 90.0
    store.purge(90, today)
    assert store.work_day("anna", today - timedelta(days=100)) == {}
    assert store.work_day("anna", today)["work"] == 90.0
    store.close()


# ---------------------------------------------------------------------------
# the service in workplace mode
# ---------------------------------------------------------------------------

def _seat(orch, sessions, user, sid, **rep):
    s = session(user=user, sid=sid)
    sessions.sessions = [x for x in sessions.sessions if x.session_id != sid] + [s]
    attach(orch, sessions, sid, report(sid=sid, **rep))
    return s


def test_time_is_split_into_work_other_and_idle_and_excluded_users_are_not_recorded():
    orch, sessions, api, agents = build(MONDAY)
    _seat(orch, sessions, "anna", 2, name="excel.exe")
    _seat(orch, sessions, "admin", 3, name="steam.exe")
    orch.tick()
    step(orch, sessions)                                                  # 30 s in Excel
    attach(orch, sessions, 2, report(sid=2, name="chrome.exe", domain="github.com"))
    step(orch, sessions)                                                  # 30 s on github.com
    attach(orch, sessions, 2, report(sid=2, name="chrome.exe", domain="youtube.com"))
    step(orch, sessions)                                                  # 30 s on youtube.com
    attach(orch, sessions, 2, report(sid=2, name="excel.exe", idle=400))
    step(orch, sessions)                                                  # 30 s idle
    kinds = orch.store.work_day("anna", MONDAY.date())
    assert kinds == {"work": 60.0, "other": 30.0, "idle": 30.0}
    assert orch.store.usage("anna", MONDAY.date()).active >= 90
    # the administrator is excluded: nothing at all, and not in Home Assistant
    assert orch.store.work_day("admin", MONDAY.date()) == {}
    assert orch.store.usage("admin", MONDAY.date()).active == 0 and orch.store.top_apps("admin", MONDAY.date()) == []
    assert "admin" not in api.users and "anna" in api.users
    payload = api.users["anna"]
    assert payload["work_minutes"] == 1.0 and payload["other_minutes"] == 0.5
    assert payload["work_details"]["idle_minutes"] == 0.5 and payload["work_details"]["recording"] is True
    assert payload["other_details"]["sites"] == {"youtube.com": 0.5} and "chrome" not in payload["other_details"]["apps"]
    assert payload["managed"] is False


def test_nothing_is_recorded_outside_the_work_hours():
    orch, sessions, api, agents = build(SATURDAY)
    agents.connected = {2}
    _seat(orch, sessions, "anna", 2, name="excel.exe")
    orch.tick()
    step(orch, sessions)
    step(orch, sessions)
    day = SATURDAY.date()
    assert orch.store.work_day("anna", day) == {} and orch.store.usage("anna", day).active == 0
    assert orch.store.top_apps("anna", day) == [] and orch.store.recent_usage("anna", SATURDAY - timedelta(hours=1)) == {}
    assert api.users["anna"]["work_details"]["recording"] is False
    status = agents.messages("status")[-1][1]
    assert status["recording"] is False and "outside work hours" in status["text"] and status["my_data"] is True
    # Monday morning it records again - from then on, not the weekend in between
    orch._holder["now"] = MONDAY
    orch.tick()
    step(orch, sessions)
    assert orch.store.work_day("anna", MONDAY.date()) == {"work": 30.0}
    assert agents.messages("status")[-1][1]["recording"] is True


def test_no_title_address_or_media_reaches_home_assistant():
    orch, sessions, api, agents = build(MONDAY)
    _seat(orch, sessions, "anna", 2, name="chrome.exe", domain="example.com", title="Payslip November - Anna",
          url="https://hr.example.com/payslips/2026-11?id=77",
          media=MediaInfo(title="Private song", artist="Band", status="playing"))
    orch.tick()
    step(orch, sessions)
    kept = orch._reports[2]
    assert kept.foreground.title == "" and kept.url is None and kept.host == "hr.example.com" and kept.media.title == ""
    text = json.dumps(api.users["anna"]) + json.dumps(api.pc)
    for secret in ("Payslip", "payslips", "id=77", "Private song", "Band"):
        assert secret not in text
    payload = api.users["anna"]
    assert payload["now_playing"] is None and payload["media"] == {}
    assert payload["activity_details"] == {"app": "chrome.exe", "domain": "example.com", "site_unknown": False,
                                           "work": False}
    assert payload["domain"] == "example.com" and api.pc["mode"] == "workplace"


def test_parental_controls_are_off_and_the_tray_says_activity_is_recorded():
    orch, sessions, api, agents = build(MONDAY)
    agents.connected = {2}
    _seat(orch, sessions, "anna", 2, name="excel.exe")
    orch.tick()
    keys = {e["key"] for e in orch.api_entities()["entities"]}
    assert {"mode", "user_anna_work_today", "user_anna_other_today"} <= keys
    for gone in ("parent_present", "time_limits_enabled", "user_anna_now_playing", "user_anna_screenshot",
                 "user_anna_screenshot_image", "user_anna_time_remaining"):
        assert gone not in keys
    assert not orch.screenshot_allowed("anna")
    assert orch.request_screenshot("anna")["ok"] is False
    for command in ({"action": "add_minutes", "user": "anna", "minutes": 30}, {"action": "block", "user": "anna"},
                    {"action": "screenshot", "user": "anna"}, {"action": "focus", "user": "anna"},
                    {"action": "set", "entity": "time_limits_enabled", "value": "OFF"}):
        assert orch.api_command(command)["ok"] is False, command
    assert orch.dispatch("user_anna_blocked", "ON")["ok"] is False
    assert orch.dispatch("parent_present", "ON")["ok"] is False
    assert orch.dispatch("user_anna_volume", "40")["ok"] is True         # the administrator's controls stay
    assert orch.timekeeper.bonus_seconds("anna", MONDAY.date()) == 0 and not orch.timekeeper.manually_blocked("anna")
    status = agents.messages("status")[-1][1]
    assert status["workplace"] is True and status["recording"] is True and status["my_data"] is True
    assert status["time_requests"] == [] and "recorded" in status["text"]


def test_an_employee_gets_a_link_to_their_own_figures_only():
    orch, sessions, api, agents = build(MONDAY)
    orch.my_data_server = types.SimpleNamespace(port=47393, stop=lambda: None)
    agents.connected = {2, 3, 4}
    _seat(orch, sessions, "anna", 2, name="excel.exe")
    _seat(orch, sessions, "bob", 3, name="chrome.exe", domain="youtube.com")
    _seat(orch, sessions, "admin", 4, name="mmc.exe")
    orch.tick()
    step(orch, sessions)
    for sid in (2, 3, 4):
        orch.on_agent_message(sid, {"type": "my_data", "user": "bob"})   # what the agent says names nobody
    orch.tick()
    replies = {sid: m for sid, m in agents.messages("my_data")}
    assert replies[4].get("error") and "url" not in replies[4]           # not recorded: no page
    anna_url, bob_url = replies[2]["url"], replies[3]["url"]
    assert anna_url.startswith("http://127.0.0.1:47393/me?t=") and anna_url != bob_url
    anna = orch.api_my_data(anna_url.split("t=", 1)[1])
    bob = orch.api_my_data(bob_url.split("t=", 1)[1])
    assert anna["user"] == "anna" and bob["user"] == "bob"
    assert anna["today"]["work_minutes"] == 0.5 and bob["today"]["other_minutes"] == 0.5
    assert [s["name"] for s in bob["sites"]] == ["youtube.com"] and bob["sites"][0]["verdict"] == "other"
    assert anna["declared"]["apps"] == ["excel.exe", "winword.exe"] and anna["work_hours"]["mon"] == "08:00-17:00"
    assert anna["work_hours"]["sat"] == "off" and len(anna["days"]) == 7 and anna["recording"] is True
    assert orch.api_my_data("forged") is None and orch.api_my_data(None) is None
    # without the page's server there is no link, and in parental mode none works
    orch.my_data_server = None
    orch.on_agent_message(2, {"type": "my_data"})
    orch.tick()
    assert "error" in agents.messages("my_data")[-1][1]


def test_the_switch_to_workplace_mode_gives_blocked_children_their_logins_back():
    store = Store(":memory:")
    store.set_setting(Store.GLOBAL, SETTING_MODE, "parental")
    store.set_setting("kevin", "logon_hours_saved", "ff" * 21)
    blocker = FakeBlocker()
    blocker.state = {"kevin": True}
    orch, sessions, api, agents = build(MONDAY, store=store, blocker=blocker)
    orch.tick()
    assert blocker.state["kevin"] is False
    assert store.get_setting(Store.GLOBAL, SETTING_MODE) == "workplace"
    assert ("pc", "mode_changed") in api.events
    assert any(e["kind"] == "mode" for e in store.recent_events(10))
    # once noted, a restart in the same mode touches no account
    blocker.state = {"kevin": True}
    orch2, *_ = build(MONDAY, store=store, blocker=blocker)
    orch2.tick()
    assert blocker.state["kevin"] is True


def test_reload_switches_the_mode_and_the_my_data_server(tmp_path):
    started, stopped = [], []

    class FakeServer:
        def __init__(self, cfg):
            self.cfg = types.SimpleNamespace(port=cfg.workplace.my_data_port)
            self.port = self.cfg.port

        def start(self):
            started.append(self.port)

        def stop(self):
            stopped.append(self.port)

    orch, sessions, api, agents = build(MONDAY, text="device: {name: PC}\ntelemetry: {interval_seconds: 0}\n")
    orch.my_data_factory = FakeServer
    orch._wire_my_data(orch.cfg)
    assert started == [] and orch.my_data_server is None
    assert orch.reload_config(config(WORKPLACE_YAML))["ok"]
    assert started == [47393] and orch.my_data_server is not None
    link = orch.my_data_links.issue("anna")
    moved = WORKPLACE_YAML.replace("exclude_users: [admin]", "exclude_users: [admin]\n  my_data_port: 47400")
    assert orch.reload_config(config(moved))["ok"]
    assert started == [47393, 47400] and stopped == [47393] and orch.my_data_server.port == 47400
    assert orch.my_data_links.user(link) == "anna"          # moving the page keeps the links
    assert orch.reload_config(config("device: {name: PC}\n"))["ok"]
    assert orch.my_data_server is None and stopped == [47393, 47400]
    assert orch.my_data_links.user(link) is None and orch.api_my_data(link) is None


@pytest.mark.parametrize("text, expected", [
    ("# PC Link\ndevice: {name: X}\nmode: parental    # set by hand\nmultiseat:\n  mode: auto\n",
     "# PC Link\ndevice: {name: X}\nmode: workplace    # set by hand\nmultiseat:\n  mode: auto\n"),
    ("mode: 'parental'\ndevice: {name: X}\n", "mode: workplace\ndevice: {name: X}\n"),
    ("mode:\ndevice: {name: X}\n", "mode: workplace\ndevice: {name: X}\n"),
    ("# header\n\n---\ndevice: {name: X}\n", "# header\n\n---\nmode: workplace\ndevice: {name: X}\n"),
    ("device: {name: X}", "mode: workplace\ndevice: {name: X}"),
    ("# nothing set yet\n", "# nothing set yet\nmode: workplace\n"),
])
def test_the_mode_line_is_changed_and_nothing_else(text, expected):
    assert text_with_mode(text, "Workplace") == expected


@pytest.mark.parametrize("text, mode, message", [
    ("mode: parental\nmode: parental\n", "workplace", "twice"),
    ("device: [1, 2\n", "workplace", "not valid YAML"),
    ("- a\n- b\n", "workplace", "mapping"),
    ("device: {name: X}\n", "office", "parental or workplace"),
])
def test_a_mode_that_cannot_be_set_safely_is_refused(text, mode, message):
    with pytest.raises(ConfigError, match=message):
        text_with_mode(text, mode)


def test_the_mode_is_switched_from_home_assistant_through_config_yaml(tmp_path):
    parental = WORKPLACE_YAML.replace("mode: workplace", "mode: parental   # the family PC")
    path = tmp_path / "config.yaml"
    path.write_text(parental, encoding="utf-8")
    store = Store(":memory:")
    orch, sessions, api, agents = build(MONDAY, text=parental, store=store)
    orch.cfg.source_path = str(path)
    orch._config_mtime = orch._stat_config()
    orch.tick()
    assert store.get_setting(Store.GLOBAL, SETTING_MODE) == "parental"
    select = next(e for e in orch.api_entities()["entities"] if e["key"] == "pclink_mode")
    assert select["platform"] == "select" and select["options"] == ["parental", "workplace"]
    assert select["enabled"] is False and select["value"] == "mode"   # enabled in Home Assistant first

    result = orch.dispatch("pclink_mode", "workplace")
    assert result["ok"] and result["changed"] and orch.cfg.workplace_mode
    written = path.read_text(encoding="utf-8")
    assert "mode: workplace   # the family PC" in written and "kevin" in written   # the rest as it was
    step(orch, sessions)
    assert ("pc", "mode_changed") in api.events and api.pc["mode"] == "workplace"
    assert any(e["kind"] == "mode_set" for e in store.recent_events(20))
    assert orch.dispatch("pclink_mode", "workplace") == {"ok": True, "mode": "workplace", "changed": False}

    back = orch.api_command({"action": "set_mode", "mode": "parental"})   # back again, from workplace mode
    assert back["ok"] and back["changed"] and not orch.cfg.workplace_mode
    assert "mode: parental   # the family PC" in path.read_text(encoding="utf-8")
    assert orch.api_command({"action": "set_mode", "mode": "office"})["ok"] is False


def test_the_mode_cannot_be_switched_without_a_file_or_with_a_broken_one(tmp_path):
    orch, *_ = build(MONDAY)
    orch.cfg.source_path = None
    assert "config file" in orch.dispatch("pclink_mode", "parental")["error"]
    path = tmp_path / "config.yaml"
    path.write_text("mode: workplace\nmode: workplace\n", encoding="utf-8")
    orch.cfg.source_path = str(path)
    refused = orch.dispatch("pclink_mode", "parental")
    assert refused["ok"] is False and "by hand" in refused["error"] and orch.cfg.workplace_mode
    assert path.read_text(encoding="utf-8") == "mode: workplace\nmode: workplace\n"


def test_the_recorded_employees_are_checked_for_being_administrators():
    orch, sessions, api, agents = build(MONDAY)
    asked = []
    orch.admin_probe = lambda names: asked.append(list(names)) or ["Anna"]
    sessions.sessions = [session("anna", 2), session("admin", 3)]
    step(orch, sessions)
    assert asked and "anna" in asked[0] and "admin" not in asked[0]   # exclude_users are not monitored
    assert api.pc["admin_account_details"]["accounts"] == ["anna"]


def test_switching_the_mode_needs_the_admin_token():
    assert is_admin_command({"action": "set_mode", "mode": "workplace"})
    assert is_admin_command({"action": "set", "entity": "pclink_mode", "value": "parental"})


def test_switching_back_to_parental_mode_restores_its_entities():
    orch, sessions, api, agents = build(MONDAY)
    _seat(orch, sessions, "kevin", 2, name="excel.exe")
    orch.tick()
    keys = {e["key"] for e in orch.api_entities()["entities"]}
    assert "user_kevin_time_remaining" not in keys and not orch.timekeeper.is_managed("kevin")
    parental = WORKPLACE_YAML.replace("mode: workplace", "mode: parental")
    assert orch.reload_config(config(parental))["ok"]
    orch.tick()
    keys = {e["key"] for e in orch.api_entities()["entities"]}
    assert "user_kevin_time_remaining" in keys and orch.timekeeper.is_managed("kevin")
    assert "user_kevin_work_today" not in keys


# ---------------------------------------------------------------------------
# the "My activity" server and the main API
# ---------------------------------------------------------------------------

class MeBackend:
    def __init__(self):
        self.links = {"good": {"user": "anna", "today": {"work_minutes": 5}}}

    def api_my_data(self, token):
        return self.links.get(token)

    def __getattr__(self, name):   # nothing else may ever be asked for
        raise AssertionError(f"the \"My activity\" server called {name}")


def _get(port, path, token=None, method="GET", body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=body)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.headers, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read().decode()


def test_my_data_server_serves_the_page_and_the_owners_figures_only():
    srv = ApiServer(ApiConfig(enabled=True, host="127.0.0.1", port=0), MeBackend(), me_html=MY_PAGE, me_only=True)
    srv.start()
    try:
        status, headers, text = _get(srv.port, "/me?t=good")
        assert status == 200 and "My activity" in text and "script-src 'sha256-" in headers["Content-Security-Policy"]
        assert _get(srv.port, "/api/me")[0] == 401
        assert _get(srv.port, "/api/me", token="bad")[0] == 401
        status, _h, text = _get(srv.port, "/api/me", token="good")
        assert status == 200 and json.loads(text)["user"] == "anna"
        for _ in range(15):   # a page that keeps refreshing is never locked out as "wrong tokens"
            assert _get(srv.port, "/api/me", token="good")[0] == 200
        for path in ("/", "/api/status", "/api/users", "/api/ws", "/api/config", "/api/entities"):
            assert _get(srv.port, path)[0] == 404, path
        assert _get(srv.port, "/api/command", method="POST", body=b"{}")[0] == 404
        assert _get(srv.port, "/api/config", method="PUT", body=b"x")[0] == 404
    finally:
        srv.stop()


def test_workplace_mode_ends_token_free_reads_on_the_main_api():
    from .test_api import FakeBackend

    srv = ApiServer(ApiConfig(enabled=True, host="127.0.0.1", port=0, token="s3cret"), FakeBackend())
    srv.start()
    try:
        assert _get(srv.port, "/api/users")[0] == 200
        srv.private_reads = True
        assert _get(srv.port, "/api/users")[0] == 401
        assert _get(srv.port, "/api/users", token="s3cret")[0] == 200
        # the employees' page is never on the Home Assistant API
        assert _get(srv.port, "/me", token="s3cret")[0] == 404 and _get(srv.port, "/api/me", token="s3cret")[0] == 404
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# the agent
# ---------------------------------------------------------------------------

def test_only_local_my_data_links_are_opened():
    ok = agent_main.my_data_url_ok
    assert ok("http://127.0.0.1:47393/me?t=abc") and ok("http://[::1]:47393/me?t=abc")
    for bad in ("https://127.0.0.1:47393/me?t=a", "http://evil.example/me?t=a", "http://127.0.0.1:47393/api/me",
                "http://127.0.0.1/me", "http://user:pw@127.0.0.1:47393/me", "file:///c:/x", None, 5,
                "http://127.0.0.1:99999/me", "http://127.0.0.1:47393/me?t=" + "a" * 500):
        assert not ok(bad), bad


def test_the_notice_is_shown_once_a_day_and_again_when_it_changes():
    due, record = agent_main.notice_due, agent_main.notice_record
    assert due(None, "Recorded.", "2026-12-04") and due("junk", "Recorded.", "2026-12-04")
    shown = record("Recorded.", "2026-12-04")
    assert not due(shown, "Recorded.", "2026-12-04")
    assert due(shown, "Recorded.", "2026-12-05") and due(shown, "Recorded and kept 90 days.", "2026-12-04")


def test_the_notice_waits_for_the_service_and_skips_excluded_accounts(tmp_path, monkeypatch):
    path = tmp_path / "notice.json"
    monkeypatch.setattr(agent_main.Agent, "_notice_file", staticmethod(lambda: str(path)))

    def fresh(status):
        agent = _agent()
        agent.workplace, agent.notice, agent._notice_pending = True, "Activity is recorded.", True
        shown = []
        agent.tray = types.SimpleNamespace(can_notify=True, notify=lambda t, m, level="info": shown.append(m) or True)
        agent._last_status = status
        return agent, shown

    agent, shown = fresh(None)
    agent._maybe_show_notice()
    assert shown == [] and agent._notice_pending            # not yet: is this account recorded at all?
    agent, shown = fresh({"recorded": False, "recording": False})
    agent._maybe_show_notice()
    assert shown == [] and not agent._notice_pending and not path.exists()
    agent, shown = fresh({"recorded": True, "recording": True})
    agent._maybe_show_notice()
    assert shown == ["Activity is recorded."] and path.exists()
    agent, shown = fresh({"recorded": True, "recording": True})
    agent._maybe_show_notice()
    assert shown == []                                       # once a day


def test_tray_menus_of_the_two_modes():
    assert menu_entries(False, [], False, False) == ["status"]
    assert menu_entries(False, [15], False, True) == ["status", "time_request", "quit"]
    assert menu_entries(True, [15], True, False) == ["my_data", "about"]
    assert menu_entries(True, [], False, False) == ["about"]


def _agent():
    import queue

    agent = agent_main.Agent.__new__(agent_main.Agent)
    agent.sent = []
    agent.client = types.SimpleNamespace(connected=threading.Event(), send=lambda m: agent.sent.append(m) or True)
    agent._stop = threading.Event()
    agent._shot_lock = threading.Lock()
    agent._commands = queue.Queue(maxsize=agent_main.MAX_QUEUED_COMMANDS)
    agent.tray = None
    agent._tray_connected, agent._last_status, agent._status_text = False, None, ""
    agent._last_signature, agent._last_report = ("old",), 123.0
    return agent


def test_the_agent_sends_no_title_address_or_media_title_in_workplace_mode():
    agent = _agent()
    agent.workplace = True
    agent.session_id = 2
    agent.client.connected.set()
    fg = ForegroundInfo(pid=7, name="chrome.exe", title="Bank statement - private")
    agent.activity = types.SimpleNamespace(is_locked=lambda: False, idle_seconds=lambda: 1.0, foreground=lambda: fg,
                                           last_hwnd=0, last_created=0.0)
    agent.audio = types.SimpleNamespace(active=lambda: True, volume=lambda: 30, muted=lambda: False)
    agent.presence = types.SimpleNamespace(sample=lambda *a, **k: None)
    agent.media = types.SimpleNamespace(read=lambda fg, audio: MediaInfo(title="Song", artist="Band", status="playing"))
    site = types.SimpleNamespace(url="https://bank.example.com/acct?id=1", domain="example.com", host=None,
                                 unknown=False, app_id=None)
    agent.urls = types.SimpleNamespace(site=lambda hwnd, title: site)
    agent.browsers = {"chrome.exe"}
    agent.want_audio = agent.volume_control = True
    agent.audio_poll = agent.media_poll = 0.0
    agent._last_audio_poll = agent._last_media_poll = 0.0
    agent._audio_active, agent._volume, agent._muted, agent._media = False, None, None, None
    agent.heartbeat = 15.0
    agent._sample_and_report()
    sent = json.dumps(agent.sent)
    for secret in ("Bank statement", "acct", "id=1", "Song", "Band"):
        assert secret not in sent
    rep = agent.sent[-1]
    assert rep["foreground"]["name"] == "chrome.exe" and rep["domain"] == "example.com"
    assert rep["host"] == "bank.example.com" and rep["url"] is None and rep["media"]["status"] == "playing"


def test_the_agent_refuses_screenshots_in_workplace_mode(monkeypatch):
    agent = _agent()
    agent.workplace = True
    taken = []
    monkeypatch.setattr(agent, "_start_screenshot", lambda msg: taken.append(msg), raising=False)
    agent._handle({"type": "screenshot", "id": "x1"})
    assert taken == [] and agent.sent[-1]["type"] == "screenshot" and "workplace" in agent.sent[-1]["error"]


def test_the_agent_opens_only_the_link_the_service_gives(monkeypatch):
    agent = _agent()
    agent.workplace = True
    notes, opened = [], []
    agent.tray = types.SimpleNamespace(notify=lambda title, text, level="info": notes.append(text) or True)
    monkeypatch.setattr(agent_main.os, "startfile", lambda url: opened.append(url), raising=False)
    monkeypatch.setattr(agent_main.sys, "platform", "win32")
    agent._handle({"type": "my_data", "url": "http://evil.example/me?t=x"})
    agent._handle({"type": "my_data", "error": "Your activity is not recorded on this PC."})
    agent._handle({"type": "my_data", "url": "http://127.0.0.1:47393/me?t=abc"})
    assert opened == ["http://127.0.0.1:47393/me?t=abc"] and notes == ["Your activity is not recorded on this PC."]


# ---------------------------------------------------------------------------
# what counts as work and the work hours, changed from Home Assistant (admin token)
# ---------------------------------------------------------------------------

def test_work_hours_on_one_line_and_back():
    from pclink.config import hours_from_text
    from pclink.workplace import hours_summary

    assert hours_from_text("Mon-Fri 08:00-12:00, 13:00-17:00; sat 09:00-12:00; sun off") == {
        "mon-fri": "08:00-12:00, 13:00-17:00", "sat": "09:00-12:00", "sun": "never"}
    wp = parse_workplace({"work_hours": "mon-fri 08:00-17:00; sat 09:00-12:00"})
    assert wp.work_windows[4] == [(480, 1020)] and wp.work_windows[5] == [(540, 720)] and wp.work_windows[6] == []
    assert hours_summary(wp) == "mon-fri 08:00-17:00; sat 09:00-12:00; sun off"
    assert hours_summary(WorkplaceConfig()) == "always"
    for text in ("mon-sun 22:00-06:00", "weekdays 07:30-16:00; sat-sun off", "mon 08:00-24:00; tue-sun off"):
        once = parse_workplace({"work_hours": text})
        again = parse_workplace({"work_hours": hours_summary(once)})
        assert again.work_windows == once.work_windows, text
    for bad in ("nine to five", "mon 09:00", "someday 08:00-17:00", "never"):
        with pytest.raises(ConfigError, match="work_hours"):
            parse_workplace({"work_hours": bad})


def test_a_change_applies_over_config_yaml_and_can_be_reset():
    from pclink.workplace import MAX_WORK_ITEMS, change_workplace

    base = parse_workplace({"work_apps": ["excel.exe"], "work_sites": ["github.com"], "work_hours": {"mon-fri": "08:00-17:00"}})
    stored, wp = change_workplace(base, None, {"add": ["Code", "https://www.GitLab.com/group/x"], "remove": "github.com"})
    assert stored == {"work_apps": ["excel.exe", "code.exe"], "work_sites": ["gitlab.com"]}
    assert wp.work_apps == ["excel.exe", "code.exe"] and wp.work_hours == {"mon-fri": "08:00-17:00"}
    stored, wp = change_workplace(base, stored, {"work_hours": "always", "work_categories": "education, reference"})
    assert stored["work_hours"] is None and not wp.has_work_hours and wp.work_categories == ["education", "reference"]
    stored, wp = change_workplace(base, stored, {"reset": ["work_hours", "work_apps"]})
    assert set(stored) == {"work_sites", "work_categories"} and wp.has_work_hours and wp.work_apps == ["excel.exe"]
    # what equals config.yaml is not kept: a later change of the file applies again
    stored, wp = change_workplace(base, stored, {"work_sites": ["GitHub.com"], "work_hours": "mon-fri 08:00-17:00"})
    assert stored == {"work_categories": ["education", "reference"]}
    assert change_workplace(base, stored, {"reset": True})[0] == {}
    for bad in ({"remove": "slack.exe"}, {"work_hours": " "}, {"work_hours": "office hours"}, {"reset": "everything"},
                {"work_apps": 5}, {"add": ["http://"]}, {"add": [1, 2]},
                {"work_sites": [f"site{i}.com" for i in range(MAX_WORK_ITEMS + 1)]}):
        with pytest.raises(ValueError):
            change_workplace(base, stored, bad)


def test_home_assistant_changes_what_counts_as_work_and_when():
    store = Store(":memory:")
    orch, sessions, api, agents = build(MONDAY, store=store)
    agents.connected = {2}
    _seat(orch, sessions, "anna", 2, name="chrome.exe", domain="youtube.com")
    orch.tick()
    step(orch, sessions)
    assert orch.store.work_day("anna", MONDAY.date()) == {"other": 30.0}
    result = orch.api_command({"action": "set_workplace", "add": ["youtube.com"], "work_hours": "mon-fri 09:00-17:00"})
    assert result["ok"] and result["changed"] == ["work_sites", "work_hours"]
    assert result["workplace"]["sites"] == ["github.com", "docs.google.com", "youtube.com"]
    assert result["workplace"]["work_hours"] == "mon-fri 09:00-17:00; sat-sun off"
    assert result["workplace"]["set_in_home_assistant"] == ["work_sites", "work_hours"]
    step(orch, sessions)
    assert orch.store.work_day("anna", MONDAY.date()) == {"other": 30.0, "work": 30.0}
    assert api.pc["workplace_hours"] == "mon-fri 09:00-17:00; sat-sun off" and api.pc["workplace_work_count"] == 6
    assert ("pc", "workplace_changed") in api.events
    audit = [e for e in orch.store.recent_events(20) if e["kind"] == "workplace_set"]
    assert audit and "youtube.com" in audit[0]["detail"] and "09:00" in audit[0]["detail"]
    assert agents.messages("status")[-1][1]["work_hours"] == "mon-fri 09:00-17:00; sat-sun off"
    # the employee's page shows what is in force now
    assert orch.my_data("anna", orch._holder["now"])["declared"]["sites"][-1] == "youtube.com"
    # kept on the PC: a restart has it
    orch2, *_ = build(MONDAY, store=store)
    assert orch2.wp.work_sites[-1] == "youtube.com" and orch2.wp.work_windows[0] == [(540, 1020)]
    # the PC's entities: hours as one line, add / remove one by one, back to config.yaml
    assert orch.dispatch("workplace_hours", "mon-fri 08:00-12:00")["ok"]
    assert not orch.records("anna", MONDAY.replace(hour=13))
    assert orch.dispatch("workplace_remove_work", "youtube.com")["ok"] and "youtube.com" not in orch.wp.work_sites
    assert orch.dispatch("workplace_add_work", "slack.exe, notion.so")["ok"]
    assert orch.wp.work_apps[-1] == "slack.exe" and orch.wp.work_sites[-1] == "notion.so"
    refused = orch.dispatch("workplace_hours", "")
    assert not refused["ok"] and "give the hours" in refused["error"]
    assert orch.dispatch("workplace_reset", "PRESS")["ok"]
    assert orch.workplace_overrides() == {} and orch.wp is orch.cfg.workplace
    assert orch.store.get_setting(Store.GLOBAL, "workplace") is None
    # a list changed in Home Assistant comes from there - also after config.yaml changed - until it is reset
    orch.api_command({"action": "set_workplace", "add": "figma.com"})
    assert orch.reload_config(config(WORKPLACE_YAML.replace("[github.com, docs.google.com]", "[gitlab.com]")))["ok"]
    assert orch.wp.work_sites == ["github.com", "docs.google.com", "figma.com"] and orch.wp.work_apps == ["excel.exe", "winword.exe"]
    assert orch.api_command({"action": "set_workplace", "reset": ["work_sites"]})["changed"] == ["work_sites"]
    assert orch.wp.work_sites == ["gitlab.com"]


def test_the_work_settings_entities_and_the_admin_level():
    from pclink.api import is_admin_command

    orch, sessions, api, agents = build(MONDAY)
    _seat(orch, sessions, "anna", 2, name="excel.exe")
    orch.tick()
    entries = {e["key"]: e for e in orch.api_entities()["entities"]}
    assert entries["work_definition"]["attributes"] == "workplace_details"
    assert entries["workplace_hours"]["platform"] == "text" and entries["workplace_hours"]["value"] == "workplace_hours"
    assert {"workplace_add_work", "workplace_remove_work", "workplace_reset"} <= set(entries)
    assert api.pc["workplace_details"]["work_hours"] == "mon-fri 08:00-17:00; sat-sun off"
    assert is_admin_command({"action": "set_workplace", "add": ["x.exe"]})
    for key in ("workplace_hours", "workplace_add_work", "workplace_remove_work", "workplace_reset"):
        assert is_admin_command({"action": "set", "entity": key, "value": "x"}), key
    parental, *_ = build(MONDAY, text="device: {name: PC}\ntelemetry: {interval_seconds: 0}\n")
    keys = {e["key"] for e in parental.api_entities()["entities"]}
    assert not keys & {"work_definition", "workplace_hours", "workplace_add_work", "workplace_reset"}


def test_only_the_admin_token_changes_the_work_settings():
    from .test_api import FakeBackend

    srv = ApiServer(ApiConfig(enabled=True, host="127.0.0.1", port=0, token="everyday-token", admin_token="admin-token"),
                    FakeBackend())
    srv.start()
    try:
        for body in ({"action": "set_workplace", "add": ["youtube.com"]},
                     {"action": "set", "entity": "workplace_hours", "value": "always"}):
            data = json.dumps(body).encode()
            assert _get(srv.port, "/api/command", token="everyday-token", method="POST", body=data)[0] == 403
            assert _get(srv.port, "/api/command", token="admin-token", method="POST", body=data)[0] == 200
    finally:
        srv.stop()


def test_the_employee_is_told_when_the_work_hours_change(tmp_path, monkeypatch):
    path = tmp_path / "notice.json"
    monkeypatch.setattr(agent_main.Agent, "_notice_file", staticmethod(lambda: str(path)))
    due = agent_main.notice_due
    shown_before = agent_main.notice_record("Recorded.", "2026-12-04", "mon-fri 08:00-17:00")
    assert due(shown_before, "Recorded.", "2026-12-04", "mon-fri 08:00-17:00") is None
    assert due(shown_before, "Recorded.", "2026-12-04", "mon-fri 09:00-17:00") == "hours"
    assert due(shown_before, "Recorded.", "2026-12-05", "mon-fri 09:00-17:00") == "notice"
    assert due({"day": "2026-12-04", "text": shown_before["text"]}, "Recorded.", "2026-12-04", "x") is None   # an older record

    agent = _agent()
    agent.workplace, agent.notice, agent._notice_pending = True, "Recorded.", True
    shown = []
    agent.tray = types.SimpleNamespace(can_notify=True, notify=lambda t, m, level="info": shown.append(m) or True,
                                       set_my_data=lambda offered: None, update=lambda *a, **k: None)
    agent._apply_status({"workplace": True, "recorded": True, "recording": True, "text": "Work activity is recorded",
                         "work_hours": "mon-fri 08:00-17:00"})
    agent._maybe_show_notice()
    agent._maybe_show_notice()
    assert shown == ["Recorded."]
    agent._apply_status({"workplace": True, "recorded": True, "recording": True, "text": "Work activity is recorded",
                         "work_hours": "mon-fri 09:00-17:00"})
    agent._maybe_show_notice()
    assert shown[-1] == "The hours your work activity is recorded in have changed: mon-fri 09:00-17:00." and len(shown) == 2
    agent._apply_status({"workplace": True, "recorded": True, "recording": True, "text": "Work activity is recorded",
                         "work_hours": "mon-fri 09:00-17:00"})
    agent._maybe_show_notice()
    assert len(shown) == 2
