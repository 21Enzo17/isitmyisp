"""Report this monitor's state to a central panel (`isitmyisp hub`, #12). Off until you connect it.

A thread of its own sends a compact status every minute, and right away when an incident opens or
closes: re-discovering the path or a slow window never looks like an outage from the panel. Nothing
here is needed to measure: with the panel down, the monitor keeps working and keeps its own data.
The connection always goes out from here, so the site needs no open port. Standard library only.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import statistics
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from urllib.parse import urlparse

from . import __version__, hubdetail
from .api import is_stale
from .store import Store

KEY = "hub"
LAST = "_hub_last"
EVERY_S = 60               # a report a minute...
RETRY_S = 15               # ...and sooner while it can't get through, so coming back is noticed early
POLL_S = 5                 # how often it looks for a change worth sending at once
KEEP_S = 7 * 86400         # closed incidents sent along, so a long cut still reaches the panel afterwards
MAX_INCIDENTS = 40
TIMEOUT = 15
PATH = "/api/hub/report"
LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".localhost")


class HubError(RuntimeError):
    pass


# ------------------------------------------------------------------ settings

def _may_be_plain(host: str) -> bool:
    """Whether http:// is acceptable: this machine, a private network or a VPN such as Tailscale.
    Over the internet the key would travel in the clear, so there it has to be https."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith(LOCAL_SUFFIXES)
    return ip.is_loopback or ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")


def parse_code(code: str) -> dict:
    """The connection code the panel shows, `https://panel.example.com#key`, as {"url", "token"}."""
    url, _, token = (code or "").strip().partition("#")
    try:
        parts = urlparse(url)
        host, _ = parts.hostname, parts.port        # .port raises on nonsense
    except ValueError:
        host = None
    if not host or parts.scheme not in ("http", "https") or parts.username or len(token) < 32 or not token.isascii() \
            or not all(c.isalnum() or c in "-_" for c in token):
        raise HubError("that's not a connection code: copy it whole from the panel")
    if parts.scheme == "http" and not _may_be_plain(host):
        raise HubError("the panel's address must start with https:// (http only works inside your network or VPN)")
    return {"url": f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}", "token": token}


def load(store: Store) -> dict:
    """`detail`: whether the measurements go along (the panel can then show this monitor's own dashboard)."""
    return {"url": "", "token": "", "detail": True, **(store.get_setting(KEY) or {})}


def save(store: Store, cfg: dict | None) -> None:
    store.set_settings({KEY: cfg or {}, LAST: None}, bump=False)   # the probes don't need to restart


def instance(store: Store) -> str:
    """Names this database: incident ids start over in a new one, and the panel must not mix them up."""
    value = store.get_setting("_hub_instance")
    if not value:
        value = secrets.token_hex(8)
        store.set_settings({"_hub_instance": value}, bump=False)
    return value


# ------------------------------------------------------------------ what is sent

def _uptime() -> float | None:
    """Seconds since this machine started: tells a power cut from an internet one once it's back."""
    try:
        with open("/proc/uptime", encoding="ascii") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def payload(store: Store, now: float | None = None, detail: bool = True) -> dict:
    from . import hours as hours_mod
    from .api import status_json
    from .report import ISP_CODES, UNMEASURED, availability
    now = now or time.time()
    st = status_json(store, now)
    incs = [i for i in store.incidents_between(now - KEEP_S, now, scope=None) if i.code not in UNMEASURED]
    incs.sort(key=lambda i: (i.closed is not None, -i.opened))        # the open ones always make it
    lats = [s["rtt_median"] for s in st["targets"] if s["role"] == "anchor" and s["rtt_median"] is not None]
    avail = availability(store.windows_between(now - 86400, now))
    bh = hours_mod.load(store)
    return {
        "v": 1, "instance": instance(store), "sent": now, "version": __version__, "uptime": _uptime(),
        "last_window": st["last_window"], "stale": st["stale"] or st["last_window"] is None,
        "isp": (store.network_at(now) or {}).get("isp_name"), "detail": detail,
        "availability_24h": round(avail, 2) if avail is not None else None,
        "latency_ms": round(statistics.median(lats), 1) if lats else None,
        # a shop that switches everything off at night isn't an outage, if it asked for no alerts then
        "hours": bh["days"] if bh.get("quiet_alerts") and hours_mod.active(bh) else None,
        "incidents": [{"id": i.id, "scope": i.scope, "code": i.code, "opened": i.opened, "closed": i.closed,
                       "evidence": [hubdetail.scrub(str(e))[:200] for e in i.evidence[:3]],
                       "intermittent": bool((i.details or {}).get("intermittent")),
                       # what the evidence rules out: whoever claims to the ISP from the panel needs it
                       "ruled": {k: (i.details or {}).get(k) for k in ("ruled_out", "not_ruled_out", "link")}
                       if i.code in ISP_CODES else None} for i in incs[:MAX_INCIDENTS]],
    }


# ------------------------------------------------------------------ sending

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None         # following one would hand the key to whatever address it names


_opener = urllib.request.build_opener(_NoRedirect)


def send(cfg: dict, data: dict) -> dict:
    """One report. Returns the panel's answer ({"site": name}) or raises HubError."""
    return _post(cfg, PATH, json.dumps(data, ensure_ascii=False).encode())


def _post(cfg: dict, path: str, body: bytes, **headers: str) -> dict:
    req = urllib.request.Request(cfg["url"] + path, data=body, headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {cfg['token']}",
        "User-Agent": f"isitmyisp/{__version__}", **{k.replace("_", "-"): v for k, v in headers.items()}})
    try:
        with _opener.open(req, timeout=TIMEOUT) as resp:
            answer = json.loads(resp.read(65536))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise HubError("the panel doesn't accept this key: copy a new code from it") from None
        raise HubError(f"the panel answered {exc.code}") from None
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None)
        raise HubError(f"panel unreachable: {type(reason if isinstance(reason, Exception) else exc).__name__}") from None
    if not isinstance(answer, dict) or not answer.get("ok"):
        raise HubError("that address answers, but it isn't an isitmyisp panel")
    return answer


def send_detail(cfg: dict, body: bytes) -> dict:
    """One batch of measurements. Returns how far the panel has got."""
    answer = _post(cfg, hubdetail.PATH, body, Content_Encoding="gzip").get("detail")
    if not isinstance(answer, dict):
        raise HubError("that address answers, but it isn't an isitmyisp panel")
    return answer


def report(store: Store, cfg: dict, now: float | None = None) -> str | None:
    """Send one report and remember how it went (for Settings). Returns the error, or None."""
    return _report(store, cfg, now)[0]


def _report(store: Store, cfg: dict, now: float | None = None) -> tuple[str | None, dict | None]:
    """(error, how far the panel has got with the measurements, if it wants them)."""
    now = now or time.time()
    last = store.get_setting(LAST) or {}
    try:
        answer = send(cfg, payload(store, now, bool(cfg.get("detail", True))))
    except HubError as exc:
        store.set_settings({LAST: {**last, "ts": now, "error": str(exc)}}, bump=False)
        return str(exc), None
    store.set_settings({LAST: {"ts": now, "ok": now, "error": None, "site": str(answer.get("site") or "")[:120]}},
                       bump=False)
    have = answer.get("detail")
    return None, have if cfg.get("detail", True) and isinstance(have, dict) else None


class Pusher:
    def __init__(self, store: Store, settings: Callable[[], object] | None = None):
        """`settings`: the monitor's, as it runs (its tunnels may come from a file)."""
        self.store, self.settings = store, settings
        self._have: dict | None = None         # measurements still to send, from here
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="hub-push")
        self._due = 0.0
        self._seen: object = None

    def start(self) -> Pusher:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def tick(self, mono: float) -> bool:
        """Send if it's time or something changed. Returns whether a report was attempted."""
        cfg = load(self.store)
        if not cfg["token"]:
            return False
        last = self.store.last_window()
        measuring = last is not None and not is_stale(last, time.time())     # just started, or just stuck
        state = (cfg["token"], measuring, tuple((i.id, i.code) for i in self.store.active_incidents()))
        if mono < self._due and state == self._seen:
            self._send_detail(cfg)             # a long catch-up goes on between reports
            return False
        failed, self._have = _report(self.store, cfg)
        self._seen, self._due = state, mono + (RETRY_S if failed else EVERY_S)
        self._send_detail(cfg)
        return True

    def _send_detail(self, cfg: dict) -> None:
        """The report matters more: if this fails, it's said in the log and the next report starts over."""
        if self._have is None:
            return
        have, self._have = self._have, None
        try:
            self._have = hubdetail.sync(self.store, have, lambda body: send_detail(cfg, body),
                                        self.settings() if self.settings else None)
        except HubError as exc:
            print(f"hub: measurements not sent: {exc}")

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            try:
                self.tick(time.monotonic())
            except Exception as exc:   # noqa: BLE001  whatever happens here, the next minute tries again
                if not self._stop.is_set():
                    print(f"hub: {type(exc).__name__}: {exc}")
