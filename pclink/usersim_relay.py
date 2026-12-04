"""The relay from the local API to the PC Link user simulator (``tools/usersim``).

The user simulator is a test tool: it runs in the session of a test account and does what a
person would do there (programs, websites, input, locking), told over HTTP.  Reached directly,
that is plain HTTP on a port of its own, with a token of its own.  Through this relay it is
reached over PC Link's API instead - its HTTPS, its admin token, no other port:

    GET  /api/usersim                     the simulators running in the sessions of this PC
    GET|POST /api/usersim/<user>/<path>   <path> of the simulator in <user>'s session

The relay is off unless it is switched on - the *User simulator relay* switch in Home
Assistant or the JSON command ``usersim_relay``, both admin level - and switches itself off
after ``hours`` (``DEFAULT_HOURS``).  It only forwards to 127.0.0.1, to a process that listens
on a simulator port in that user's session and answers ``/ping`` as the simulator.  No token is
passed on: the simulator accepts a connection that Windows says the PC Link service owns, so
the admin token never reaches the user's session.  In workplace mode no screenshot is passed on.

The decisions are pure functions (unit-tested on any OS); finding the simulators needs Windows
(``psutil`` for the listening sockets, ``ProcessIdToSessionId`` for their sessions).
"""
from __future__ import annotations

import http.client
import json
import logging
import sys
from typing import Any, Callable, Iterable, Optional
from urllib.parse import parse_qsl, unquote, urlencode

log = logging.getLogger(__name__)

SIMULATOR_PORTS = range(47400, 47410)   # the simulator takes the first free one of these
SIMULATOR_APP = "pclink-usersim"         # what its /ping says
DEFAULT_HOURS = 8.0
MAX_HOURS = 72.0
FORWARD_TIMEOUT = 620.0   # the longest a relayed request may take (a long-poll, a scenario waited for)
PROBE_TIMEOUT = 2.0
MAX_ANSWER = 64 * 1024 * 1024   # a screenshot of several monitors
RELAY_HEADER = "X-PCLink-Relay"
# actions that only read: a relayed one is not written to the event log (they are polled)
READ_ONLY_ACTIONS = frozenset({"status", "help", "events", "wait_for", "wait", "list", "windows", "processes",
                               "me", "scenario_result", "pclink"})


def wants_on(value: Any) -> bool:
    """Does a switch value mean "on"?  The API's admin check and the command agree on this."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value or "").strip().lower() in ("on", "true", "yes", "1")


def relay_until(stored: Any, now: float) -> Optional[float]:
    """When the relay switches itself off, from the stored setting; None when it is off."""
    if not isinstance(stored, dict):
        return None
    try:
        until = float(stored.get("until") or 0)
    except (TypeError, ValueError):
        return None
    return until if until == until and until > now else None


def hours_value(raw: Any) -> float:
    """How long the relay stays on: ``DEFAULT_HOURS`` when not given, at most ``MAX_HOURS``."""
    if raw is None or raw == "":
        return DEFAULT_HOURS
    if isinstance(raw, bool):
        raise ValueError("hours must be a number")
    try:
        hours = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"hours must be a number, not {raw!r}") from None
    if hours != hours or hours <= 0:
        raise ValueError("hours must be more than 0")
    return min(hours, MAX_HOURS)


def split_path(path: str) -> Optional[tuple[str, str]]:
    """``/api/usersim/<user>/<rest>`` -> ``(user, "/<rest>")``; ``("", "/")`` for ``/api/usersim``
    itself; None for anything else or a path that tries to leave the simulator's routes."""
    if path != "/api/usersim" and not path.startswith("/api/usersim/"):
        return None
    rest = path[len("/api/usersim"):].strip("/")
    if not rest:
        return "", "/"
    user, _, tail = rest.partition("/")
    user = unquote(user).strip().lower()
    tail = "/" + tail
    bad = ("\r", "\n", "\x00", "\\")
    if not user or "/" in user or any(c in user for c in bad) or any(c in tail for c in bad):
        return None
    if any(part in (".", "..") for part in unquote(tail).split("/")):
        return None
    return user, tail


def forwarded_query(query: str) -> str:
    """The query string passed on to the simulator: without the token PC Link was given there."""
    pairs = [(k, v) for k, v in parse_qsl(query or "", keep_blank_values=True) if k.lower() != "token"]
    return urlencode(pairs)


def _action(tail: str, body: Any) -> str:
    t = tail.rstrip("/").lower()
    if t.startswith("/do/"):
        return t[4:]
    if t == "/do" and isinstance(body, dict):
        return str(body.get("action") or "").strip().lower()
    return ""


def wants_screenshot(method: str, tail: str, body: Any) -> bool:
    """Would this request return a picture of the user's screen?"""
    return tail.rstrip("/").lower() == "/screenshot" or _action(tail, body) == "screenshot"


def logged(method: str, tail: str, body: Any) -> bool:
    """Is a relayed request written to PC Link's event log?  Everything that acts, and screenshots;
    not the reads a client polls (status, the timeline, a scenario's result)."""
    t = tail.rstrip("/").lower()
    if t == "/screenshot":
        return True
    if method.upper() == "POST":
        return _action(tail, body) not in READ_ONLY_ACTIONS if t == "/do" or t.startswith("/do/") else True
    return t.startswith("/do/") and _action(tail, body) not in READ_ONLY_ACTIONS


def describe(method: str, tail: str, body: Any) -> str:
    """The event log's line for a relayed request: ``POST /do fake_app``, ``POST /scenario smoke``."""
    t = tail.rstrip("/") or "/"
    what = _action(tail, body)
    if not what and isinstance(body, dict) and t == "/scenario":
        what = str(body.get("name") or "")
    text = f"{method.upper()} {t}" + (f" {what}" if what and not t.startswith("/do/") else "")
    return text[:200]


# -- Windows: which simulators run where -----------------------------------------------------
def session_of(pid: int) -> Optional[int]:
    """The Windows session of a process (None when it cannot be read)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = k32.ProcessIdToSessionId
    fn.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    fn.restype = wintypes.BOOL
    sid = wintypes.DWORD()
    return int(sid.value) if fn(int(pid), ctypes.byref(sid)) else None


def listeners() -> list[tuple[int, int]]:
    """``(port, pid)`` of every TCP socket listening on a simulator port on 127.0.0.1 or on every address."""
    try:
        import psutil
    except ImportError:
        return []
    out = []
    try:
        connections = psutil.net_connections(kind="tcp4")
    except (psutil.Error, OSError) as exc:
        log.warning("user simulator relay: the listening sockets cannot be read: %s", exc)
        return []
    for c in connections:
        if c.status == psutil.CONN_LISTEN and c.pid and c.laddr and c.laddr.port in SIMULATOR_PORTS \
                and c.laddr.ip in ("127.0.0.1", "0.0.0.0"):
            out.append((int(c.laddr.port), int(c.pid)))
    return out


def forward(port: int, method: str, target: str, body: Optional[bytes] = None,
            timeout: float = FORWARD_TIMEOUT) -> tuple[int, str, bytes]:
    """Send one request to the simulator on ``127.0.0.1:port``: ``(status, content type, body)``.
    Nothing of the original request's headers is passed on (no token)."""
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        headers = {RELAY_HEADER: "1", "Accept": "*/*"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method.upper(), target, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read(MAX_ANSWER + 1)
        if len(data) > MAX_ANSWER:
            raise OSError("the simulator's answer is too large")
        return resp.status, resp.getheader("Content-Type") or "application/octet-stream", data
    finally:
        conn.close()


def probe(port: int, timeout: float = PROBE_TIMEOUT) -> Optional[dict[str, Any]]:
    """What a simulator on ``port`` says about itself; None when it is no simulator."""
    try:
        status, _ctype, data = forward(port, "GET", "/ping", None, timeout)
        info = json.loads(data.decode("utf-8")) if status == 200 else None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    return info if isinstance(info, dict) and info.get("app") == SIMULATOR_APP else None


def find(sessions: Iterable[int], *, listeners_fn: Callable[[], list] = listeners,
         session_fn: Callable[[int], Optional[int]] = session_of,
         probe_fn: Callable[[int], Optional[dict]] = probe) -> list[dict[str, Any]]:
    """The simulators listening in these sessions: ``[{"port", "pid", "session", "version"}]``."""
    wanted = {int(s) for s in sessions}
    out = []
    for port, pid in sorted(set(listeners_fn())):
        sid = session_fn(pid)
        if sid is None or sid not in wanted:
            continue
        info = probe_fn(port)
        if info:
            out.append({"port": port, "pid": pid, "session": sid, "version": info.get("version")})
    return out
