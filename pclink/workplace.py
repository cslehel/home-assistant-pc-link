"""Workplace mode: what counts as work, when activity is recorded, what an agent report
may keep, and the links employees open their own figures with (pure logic; unit-tested).

See docs/WORKPLACE.md.  In workplace mode a report keeps the program name and the
website (domain / host) in front - never a window title, a page address or the
title of what is playing - and time is booked per day as one of ``WORK_KINDS``.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import fields, replace
from datetime import datetime
from typing import Any, Callable, Optional

from .config import DAYS, ConfigError, WorkplaceConfig, parse_workplace
from .models import Activity, AgentReport, MediaInfo
from .util import domain_from_url, normalize_site

# How a recorded second is booked (``Store.add_work``): at a work program or website, at
# anything else, no input for a while, gone, screen locked, or at the PC without an agent
# that could say what was in front.
WORK_KINDS = ("work", "other", "idle", "away", "locked", "unknown")

#: What Home Assistant may change of ``workplace:`` (``set_workplace``, admin token): what
#: counts as work and when activity is recorded.  Stored on the PC over config.yaml.
OVERRIDABLE = ("work_apps", "work_sites", "work_categories", "work_hours")
MAX_WORK_ITEMS = 200               # programs, websites or categories in one list

MY_DATA_TTL_SECONDS = 8 * 3600     # a "My activity" link works this long
MY_DATA_LINKS_PER_USER = 4         # links that work at once per user; an older one stops
MY_DATA_PATH = "/me"


def norm_app(name: Optional[str]) -> str:
    """A program as the work list compares it: lower case, without ``.exe``."""
    n = (name or "").strip().lower()
    return n[:-4] if n.endswith(".exe") else n


def site_matches(host: Optional[str], sites: list[str]) -> bool:
    """Is ``host`` one of ``sites`` or a subdomain of one?"""
    if not host:
        return False
    h = host.lower().rstrip(".")
    return any(h == s or h.endswith("." + s) for s in (x.lower().lstrip("*.") for x in sites))


def _hosts(activity: Activity) -> list[str]:
    """The names a website is matched by: the reported domain and, when known, the full host."""
    hosts = [activity.domain] if activity.domain else []
    if activity.url:
        host = domain_from_url(activity.url, "host")
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def is_browser_page(activity: Activity) -> bool:
    """A browser window: judged by its website, not by the browser program (as in focus mode)."""
    return activity.domain is not None or activity.category not in ("gaming", "app")


def is_work(wp: WorkplaceConfig, activity: Activity) -> bool:
    """Does what is in front count as work?

    A browser is judged by the website: one of ``work_sites`` (or a subdomain), or a site
    whose category is one of ``work_categories``.  A web app window whose address could
    not be read counts as work only with ``unknown_sites_are_work``; a browser listed in
    ``work_apps`` covers only its windows without a page (a new tab, its settings).  Any
    other program counts as work when it is in ``work_apps`` - or a game, when ``gaming``
    is one of the work categories."""
    if not activity.is_active:
        return False
    app = norm_app(activity.app)
    apps = {norm_app(a) for a in wp.work_apps}
    categories = {c.lower() for c in wp.work_categories}
    if is_browser_page(activity):
        if activity.site_unknown:
            return bool(wp.unknown_sites_are_work)
        if any(site_matches(h, wp.work_sites) for h in _hosts(activity)):
            return True
        if activity.category in categories:
            return True
        if not activity.domain:
            return bool(wp.unknown_sites_are_work) or app in apps
        return False
    return app in apps or activity.category in categories


def work_kind(wp: WorkplaceConfig, activity: Activity, state: Optional[str]) -> str:
    """The ``WORK_KINDS`` a recorded moment is booked as; ``state`` is the seat's presence
    (or "locked")."""
    if activity.is_active:
        return "work" if is_work(wp, activity) else "other"
    if state in ("idle", "away", "locked"):
        return state
    if activity.category in ("idle", "away", "locked"):
        return activity.category
    return "unknown"


def in_work_hours(wp: WorkplaceConfig, now: datetime) -> bool:
    """Is ``now`` within the work hours?  Without ``work_hours`` it always is."""
    if not wp.has_work_hours:
        return True
    minute = now.hour * 60 + now.minute
    return any(start <= minute < end for start, end in wp.work_windows.get(now.weekday(), []))


def app_is_work(wp: WorkplaceConfig, name: str) -> bool:
    """A program of the statistics (stored without ``.exe``) on the work list?"""
    return norm_app(name) in {norm_app(a) for a in wp.work_apps}


def site_verdict(wp: WorkplaceConfig, domain: str, category: Optional[str] = None) -> str:
    """A website of the statistics: "work", "other" - or "partly" when only some of it is
    (``docs.google.com`` is work, the statistics only say ``google.com``)."""
    if site_matches(domain, wp.work_sites) or (category and category in {c.lower() for c in wp.work_categories}):
        return "work"
    d = (domain or "").lower()
    if d and any(s.lower().endswith("." + d) for s in wp.work_sites):
        return "partly"
    return "other"


# -- what Home Assistant may change (set_workplace) -------------------------------------------

def with_overrides(base: WorkplaceConfig, overrides: Optional[dict]) -> WorkplaceConfig:
    """``base`` (the section of config.yaml) with what was set from Home Assistant on top.
    ``ConfigError`` when the result is not a valid section."""
    if not overrides:
        return base
    raw = {f.name: getattr(base, f.name) for f in fields(WorkplaceConfig) if f.name != "work_windows"}
    for key in OVERRIDABLE:
        if key in overrides:
            raw[key] = overrides[key]
    return parse_workplace(raw)


def _items(value: Any, what: str) -> list[str]:
    """A list of names as a command gives it: a list, or one text with commas."""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return [v.strip() for v in value if v.strip()]
    raise ValueError(f"{what} must be a list of names")


def work_item(raw: Any) -> tuple[str, str]:
    """What ``add`` / ``remove`` name: a program (``code.exe``, or ``code``) -> ("work_apps",
    "code.exe"); a website (``https://www.github.com/x``) -> ("work_sites", "github.com")."""
    text = str(raw or "").strip().lower()
    if not text or len(text) > 200:
        raise ValueError("give a program (name.exe) or a website (example.com)")
    if text.endswith(".exe") or ("." not in text and "/" not in text and ":" not in text):
        name = text.replace("\\", "/").rsplit("/", 1)[-1]
        return "work_apps", name if name.endswith(".exe") else name + ".exe"
    site = normalize_site(text)
    if not site:
        raise ValueError(f"{str(raw)[:80]!r} is neither a program (name.exe) nor a website (example.com)")
    return "work_sites", site


def change_workplace(base: WorkplaceConfig, stored: Optional[dict], data: dict) -> tuple[dict, WorkplaceConfig]:
    """A ``set_workplace`` command applied to the overrides stored so far (pure).

    ``data`` may hold any of ``OVERRIDABLE`` (the whole new value; ``work_hours`` None or
    "always": no work hours, or one line such as "mon-fri 08:00-17:00; sat off"), ``add``
    and ``remove`` (programs and websites one by one) and ``reset`` (true: back to
    config.yaml; a field name or a list of them: those fields).  Returns the overrides to
    store and the section they make.  ``ValueError`` with the reason for anything that is not
    right - then nothing is changed at all.  An override that equals config.yaml is dropped,
    so a later change of the file applies again."""
    new = dict(stored) if isinstance(stored, dict) else {}
    reset = data.get("reset")
    if reset is True or (isinstance(reset, str) and reset.strip().lower() in ("all", "*", "true", "yes")):
        new = {}
    elif reset not in (None, False, "", []):
        for name in _items(reset, "reset"):
            if name not in OVERRIDABLE:
                raise ValueError(f"reset: {name!r} is not one of {', '.join(OVERRIDABLE)}")
            new.pop(name, None)
    for key in OVERRIDABLE:
        if key not in data:
            continue
        if key == "work_hours":
            if isinstance(data[key], str) and not data[key].strip():
                # (an emptied text field must not quietly mean "record at any hour")
                raise ValueError("work_hours: give the hours (mon-fri 08:00-17:00), or always")
            new[key] = data[key]
        else:
            new[key] = _items(data[key], key)   # a list, or one text with commas
    try:
        section = with_overrides(base, new)
        for verb in ("add", "remove"):
            for raw in _items(data.get(verb), verb):
                key, name = work_item(raw)
                names = list(getattr(section, key))
                if verb == "add" and name not in names:
                    names.append(name)
                elif verb == "remove":
                    if name not in names:
                        raise ValueError(f"{name} is not on the work list")
                    names.remove(name)
                new[key] = names
                section = with_overrides(base, new)
    except ConfigError as exc:
        raise ValueError(str(exc)) from None
    for key in ("work_apps", "work_sites", "work_categories"):
        if key in new:
            if len(getattr(section, key)) > MAX_WORK_ITEMS:
                raise ValueError(f"{key}: at most {MAX_WORK_ITEMS} entries")
            new[key] = list(getattr(section, key))   # as matched: lower case, sites without www. ...
            if new[key] == list(getattr(base, key)):
                del new[key]
    if "work_hours" in new:
        new["work_hours"] = section.work_hours
        if section.has_work_hours == base.has_work_hours and section.work_windows == base.work_windows:
            del new["work_hours"]
    return new, with_overrides(base, new)


def _hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def hours_summary(wp: WorkplaceConfig) -> str:
    """The work hours on one line, in the form ``config.hours_from_text`` reads back:
    "mon-fri 08:00-17:00; sat-sun off" - or "always" without work hours."""
    if not wp.has_work_hours:
        return "always"
    texts = [", ".join(f"{_hhmm(s)}-{_hhmm(e)}" for s, e in wp.work_windows.get(i, []) if e > s) or "off"
             for i in range(7)]
    parts, i = [], 0
    while i < 7:
        j = i
        while j + 1 < 7 and texts[j + 1] == texts[i]:
            j += 1
        parts.append(f"{DAYS[i] if i == j else DAYS[i] + '-' + DAYS[j]} {texts[i]}")
        i = j + 1
    return "; ".join(parts)


def redact_report(report: AgentReport) -> AgentReport:
    """A report as workplace mode keeps it: the program and the website, never the window
    title, the page address (its host is kept: work sites are matched on it) or the
    title of what is playing (whether something plays is kept: it tells watching from
    being away).  Used by the agent before sending and by the service on arrival."""
    fg = report.foreground
    host = report.host
    if report.url and not host:
        host = domain_from_url(report.url, "host")
    media = report.media
    return replace(
        report,
        foreground=replace(fg, title="") if fg is not None and fg.title else fg,
        url=None,
        host=host,
        media=MediaInfo(app=media.app, status=media.status, source=media.source) if media is not None else None,
    )


class MyDataLinks:
    """The links employees open their own figures with ("My activity" in the tray).

    The service makes one when the agent of the employee's own session asks for it (the
    agent connection is authenticated, see ``pclink/ipc.py``) and hands it to that agent
    only.  A link names no user: the service knows whose it is.  It works for
    ``MY_DATA_TTL_SECONDS``, a few per user at once, and none survives a restart.  Only
    a digest of each is kept, so a lookup takes the same time whatever is asked.  The
    service's main loop makes links and the "My activity" server's threads look them up:
    every access holds the lock."""

    def __init__(self, ttl: float = MY_DATA_TTL_SECONDS, per_user: int = MY_DATA_LINKS_PER_USER,
                 clock: Callable[[], float] = time.monotonic):
        self.ttl = float(ttl)
        self.per_user = max(1, int(per_user))
        self.clock = clock
        self._links: dict[str, tuple[str, float]] = {}   # digest -> (user, expires)
        self._lock = threading.Lock()

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()

    def issue(self, user: str) -> str:
        user = user.lower()
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._prune(now)
            mine = sorted((expires, d) for d, (u, expires) in self._links.items() if u == user)
            for _expires, digest in mine[: max(0, len(mine) - self.per_user + 1)]:
                del self._links[digest]
            self._links[self._digest(token)] = (user, now + self.ttl)
        return token

    def user(self, token: Optional[str]) -> Optional[str]:
        """Whose link this is; None when it is no link (any more)."""
        if not token or not isinstance(token, str) or len(token) > 200:
            return None
        digest = self._digest(token)
        with self._lock:
            found = self._links.get(digest)
            if found is None:
                return None
            if self.clock() >= found[1]:
                self._links.pop(digest, None)
                return None
            return found[0]

    def forget(self, user: Optional[str] = None) -> None:
        """End the links of ``user`` (None: everybody's)."""
        with self._lock:
            if user is None:
                self._links.clear()
                return
            for digest in [d for d, (u, _e) in self._links.items() if u == user.lower()]:
                del self._links[digest]

    def _prune(self, now: float) -> None:
        for digest in [d for d, (_u, expires) in self._links.items() if now >= expires]:
            del self._links[digest]

    def __len__(self) -> int:
        with self._lock:
            return len(self._links)
