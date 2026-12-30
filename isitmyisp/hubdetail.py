"""The full panel of each site, inside the central one (#12): the measurements a monitor sends along
with its report, and the small database per site the panel keeps them in.

The panel says how far it has got ("until", and a fingerprint of the rest), the monitor sends what
comes next, in batches: after a cut, or for a panel that starts from nothing, it catches up by
itself. Two kinds of thing travel:
  * what grows: measurement windows, samples and link use, by time;
  * what changes: incidents, path changes, speed tests, the networks seen and the part of the
    settings the pages need. That goes whole, only when it's different.
What a site sends is somebody else's data: it's checked before it's stored. And what leaves the site
is a list of what may leave (never the settings as they are, with their passwords). Standard library only.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import threading
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from . import hours as hours_mod
from . import settings as settings_mod
from .speedtest import DEFAULTS as SPEED_DEFAULTS
from .store import Store

PATH = "/api/hub/detail"
SAMPLE_DAYS = 7            # per-destination samples: the bulk (some 6 MB a day)
WINDOW_DAYS = 31           # verdicts, incidents and the rest: small, and the 30-day card needs them
SETTLED_S = 5              # a window younger than this may still be half written
RECENT_BATCH, OLD_BATCH = 120, 2880      # windows a batch: an hour with its samples, or a day without them
BATCHES = 20               # per turn, so a long catch-up never holds back the news of an incident
MAX_BODY = 1024 * 1024     # compressed
MAX_RAW = 12 * 1024 * 1024
MAX_FILE = 400 * 1024 * 1024
MAX_BLOB = 64 * 1024       # one path trace, one speed test…
LIMITS = {"incidents": 1000, "networks": 60, "speedtests": 150, "route_events": 400, "captures": 150, "doctor_runs": 1}
DOCS = "_hub_docs"
_CODE = re.compile(r"[a-z_0-9]{1,32}")
_URL = re.compile(r"\b(https?://)(?:[^\s/?#@]*@)?([^\s?#]*)(?:[?#]\S*)?")


def scrub(text: str) -> str:
    """A web address without what may be a password in it: user:key@, ?token=…"""
    return _URL.sub(r"\1\2", text) if "://" in text else text


# ------------------------------------------------------------------ the monitor's side

def _shared_settings(store: Store, s) -> dict:
    """What the pages need to know about how this monitor is set up. Written out one by one on purpose:
    no router community, no alert channels, no users, nothing somebody adds to the settings tomorrow."""
    bh = hours_mod.load(store)
    return {
        "anchors": s.anchors, "interval": s.interval, "window": s.window, "voip_target": s.voip_target,
        "static_ip": s.static_ip, "dns": s.dns,
        "tunnels": [{"name": t.name, "underlay": t.underlay, "overlay": t.overlay, "type": t.type} for t in s.tunnels],
        "services": [{"name": x.name, "kind": x.kind, "target": scrub(x.target)} for x in s.services],
        "devices": [{"name": x.name, "kind": x.kind, "target": x.target, "port": x.port} for x in s.devices],
        "link": {k: s.link.get(k) for k in ("enabled", "down_mbps", "up_mbps")},
        "speedtest": {k: v for k, v in s.speedtest.items() if k in SPEED_DEFAULTS and k != "servers"},
        "business_hours": {k: bh.get(k) for k in ("enabled", "quiet_alerts", "days")},
        "primary_isp": store.get_setting("primary_isp"),
        "demo": bool(store.get_setting("_demo")),
    }


def documents(store: Store, s=None, now: float | None = None) -> dict:
    """Everything that isn't a time series, newest first and with a limit each."""
    now, s = now or time.time(), s or settings_mod.load(store)
    since = now - WINDOW_DAYS * 86400

    def rows(table: str, cols: str, where: str, args: tuple, order: str = "ts") -> list[list]:
        with store._lock:
            return [list(r) for r in store.db.execute(f"SELECT {cols} FROM {table} WHERE {where} ORDER BY {order} DESC LIMIT ?",
                                                      (*args, LIMITS[table]))]
    incidents = rows("incidents", "id, opened, closed, code, evidence, peak_loss, scope, details",
                     "closed IS NULL OR closed >= ?", (since,), "closed IS NULL DESC, opened")
    for r in incidents:
        r[4] = json.dumps([scrub(str(e)) for e in json.loads(r[4])], ensure_ascii=False)
    return {
        "settings": _shared_settings(store, s), "incidents": incidents,
        "networks": rows("networks", "ts, data", "ts >= ? OR ts = (SELECT MAX(ts) FROM networks)", (since,)),
        "speedtests": rows("speedtests", "ts, data", "ts >= ?", (since,)),
        "route_events": rows("route_events", "id, ts, target, grp, kind, data, incident_id", "ts >= ?", (since,)),
        "captures": rows("captures", "id, incident_id, ts, kind, target, data", "ts >= ?", (now - SAMPLE_DAYS * 86400,)),
        "doctor_runs": rows("doctor_runs", "ts, data", "1", ()),
    }


def fingerprint(docs: dict) -> str:
    return hashlib.sha256(json.dumps(docs, sort_keys=True).encode()).hexdigest()[:16]


def series(store: Store, until: float | None, now: float) -> dict | None:
    """The next stretch after `until`, oldest first, or None when there's nothing new."""
    until = max(until or 0.0, now - WINDOW_DAYS * 86400)
    edge, settled = now - SAMPLE_DAYS * 86400, now - SETTLED_S
    with store._lock:
        def windows(end: float, limit: int) -> list[tuple]:
            return store.db.execute("SELECT ts, seconds, code, evidence FROM windows WHERE ts > ? AND ts <= ? ORDER BY ts LIMIT ?",
                                    (until, end, limit)).fetchall()
        wins = windows(edge, OLD_BATCH) if until < edge else []
        old = bool(wins)
        wins = wins or windows(settled, RECENT_BATCH)
        if not wins:
            return None
        span = (max(until, edge), wins[-1][0])
        samples = [] if old else store.db.execute(
            "SELECT ts, role, target, sent, received, rtt_min, rtt_avg, rtt_max, jitter, rtt_median FROM samples"
            " WHERE ts > ? AND ts <= ? ORDER BY ts", span).fetchall()
        link = [] if old else store.db.execute("SELECT ts, down_mbps, up_mbps, down_pct, up_pct, cpu_pct FROM link_usage"
                                               " WHERE ts > ? AND ts <= ? ORDER BY ts", span).fetchall()

    def short(vals: tuple) -> list:
        return [round(v, 3) if isinstance(v, float) else v for v in vals]
    return {"windows": [[ts, secs, code, [scrub(str(e)) for e in json.loads(ev)] if ev else None] for ts, secs, code, ev in wins],
            "samples": [[r[0], r[1], scrub(r[2]), *short(r[3:])] for r in samples],
            "link": [[r[0], *short(r[1:])] for r in link]}


def sync(store: Store, have: dict, post: Callable[[bytes], dict], settings=None, now: float | None = None,
         batches: int | None = BATCHES) -> dict | None:
    """Send the panel what it lacks. `have` is what it said it has; `post` sends one body and returns
    what it has after it. Returns where to go on from, or None when it's up to date."""
    now = now or time.time()
    docs = documents(store, settings, now)
    if len(json.dumps(docs)) > MAX_RAW // 2:
        docs["captures"] = []
    print_ = fingerprint(docs)
    if have.get("docs") != print_:
        have = post(pack({"v": 1, "docs": docs, "print": print_}))
    sent = 0
    while (part := series(store, have.get("until"), now)) is not None:
        if batches is not None and sent >= batches:
            return have
        after = post(pack({"v": 1, **part}))
        if (after.get("until") or 0) <= (have.get("until") or 0):
            return None                        # it took nothing: asking again would go on forever
        have, sent = after, sent + 1
    return None


def pack(data: dict) -> bytes:
    return gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), 6)


# ------------------------------------------------------------------ the panel's side

class DetailError(ValueError):
    pass


def unpack(body: bytes) -> dict:
    """The JSON of a compressed body, never more than MAX_RAW of it (a few KB can unpack to gigabytes)."""
    try:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = d.decompress(body, MAX_RAW)
        if d.unconsumed_tail or not d.eof:
            raise DetailError("too much data at once")
        data = json.loads(raw)
    except (zlib.error, ValueError, RecursionError) as exc:
        raise exc if isinstance(exc, DetailError) else DetailError("not a compressed JSON body") from None
    if not isinstance(data, dict) or data.get("v") != 1:
        raise DetailError("unknown format")
    return data


def _num(v, lo: float, hi: float) -> float | None:
    from .hub import _num as num
    return num(v, lo, hi)


def _text(v, limit: int) -> str:
    from .hub import _text as text
    return text(v, limit)


def _rows(v, width: int, limit: int) -> list[list]:
    return [r for r in v[:limit] if isinstance(r, list) and len(r) == width] if isinstance(v, list) else []


def _dicts(v, limit: int) -> list[dict]:
    return [d for d in v[:limit] if isinstance(d, dict)] if isinstance(v, list) else []


def _blob(v) -> str | None:
    """A JSON object kept as text, as the monitor stores it."""
    if not isinstance(v, str) or len(v) > MAX_BLOB:
        return None
    try:
        return v if isinstance(json.loads(v), dict) else None
    except (ValueError, RecursionError):
        return None


def _id(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 2**62 else None


def _clean_settings(raw) -> dict:
    """The settings the pages read, each one of the type they expect."""
    raw = raw if isinstance(raw, dict) else {}
    d = settings_mod.DEFAULTS

    def texts(v, limit: int) -> list[str]:
        return [t for t in (_text(x, 64) for x in v[:limit]) if t] if isinstance(v, list) else []

    def named(v, keys: tuple[str, ...], limit: int) -> list[dict]:
        out = [{k: _text(x.get(k), 300 if k == "target" else 80) for k in ("name", *keys)} for x in _dicts(v, limit)]
        return [x for x in out if x["name"]]
    devices = named(raw.get("devices"), ("kind", "target"), 60)
    ports = {_text(x.get("name"), 80): _num(x.get("port"), 1, 65535) for x in _dicts(raw.get("devices"), 60)}
    link = raw.get("link") if isinstance(raw.get("link"), dict) else {}
    speed = raw.get("speedtest") if isinstance(raw.get("speedtest"), dict) else {}
    isp = raw.get("primary_isp") if isinstance(raw.get("primary_isp"), dict) else {}
    try:
        hours = hours_mod.validate(raw.get("business_hours") or {})
    except (hours_mod.HoursError, AttributeError, TypeError, ValueError):
        hours = None
    return {
        "anchors": texts(raw.get("anchors"), 6) or d["anchors"], "dns": texts(raw.get("dns"), 3),
        "interval": _num(raw.get("interval"), .5, 10) or d["interval"], "window": int(_num(raw.get("window"), 10, 300) or d["window"]),
        "voip_target": _text(raw.get("voip_target"), 64), "static_ip": _text(raw.get("static_ip"), 64),
        "tunnels": named(raw.get("tunnels"), ("underlay", "overlay", "type"), 60),
        "services": named(raw.get("services"), ("kind", "target"), 60),
        "devices": [{**x, "port": int(ports[x["name"]]) if ports.get(x["name"]) else None} for x in devices],
        "link": {"enabled": bool(link.get("enabled")), **{k: _num(link.get(k), 0, 1e6) or 0 for k in ("down_mbps", "up_mbps")}},
        # each one of the type its default has; True is an int for Python, not for whoever reads it
        "speedtest": {k: speed[k] for k, v in SPEED_DEFAULTS.items() if k != "servers" and k in speed
                      and (isinstance(speed[k], bool) if isinstance(v, bool) else isinstance(speed[k], str) and len(speed[k]) < 20
                           if isinstance(v, str) else _num(speed[k], 0, 1e6) is not None)},
        "business_hours": hours, "primary_isp": {k: _text(isp.get(k), 80) or None for k in ("asn", "net16", "name", "hop")} if isp else None,
        "_demo": raw.get("demo") is True,
    }


class Details:
    """One database file per site, opened for as long as something reads or writes it."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._locks: dict[int, threading.Lock] = defaultdict(threading.Lock)

    def path(self, site_id: int) -> Path:
        return self.folder / f"{int(site_id)}.db"

    def __contains__(self, site_id: int) -> bool:
        return self.path(site_id).exists()

    @contextmanager
    def open(self, site_id: int) -> Iterator[Store]:
        if not self.folder.exists():
            self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        store = Store(self.path(site_id))
        try:
            yield store
        finally:
            store.close()

    def forget(self, site_id: int) -> None:
        with self._locks[site_id]:
            for suffix in ("", "-journal", "-wal", "-shm"):
                Path(f"{self.path(site_id)}{suffix}").unlink(missing_ok=True)

    def have(self, site_id: int) -> dict:
        """How far the panel has got: what the monitor needs to know what to send."""
        if site_id not in self:
            return {"until": None, "docs": None}
        with self.open(site_id) as store:
            return self._have(store)

    @staticmethod
    def _have(store: Store) -> dict:
        return {"until": store.first_and_last_window()[1], "docs": store.get_setting(DOCS)}

    def prune(self, now: float) -> None:
        for f in self.folder.glob("*.db"):
            if f.stem.isdigit():
                with self._locks[int(f.stem)], self.open(int(f.stem)) as store:
                    store.prune(SAMPLE_DAYS, WINDOW_DAYS + 1, now)

    def add(self, site_id: int, data: dict, now: float | None = None) -> dict:
        """One batch from a site. Returns what the panel has after it."""
        now = now or time.time()
        with self._locks[site_id]:
            if site_id in self and self.path(site_id).stat().st_size > MAX_FILE:
                raise DetailError("this site has sent more than the panel keeps")
            with self.open(site_id) as store, store._lock:
                try:
                    if "docs" in data:
                        self._documents(store, data["docs"], _text(data.get("print"), 32), now)
                    if "windows" in data:
                        self._series(store, data, now)
                    store.db.commit()
                except BaseException:
                    store.db.rollback()
                    raise
                return self._have(store)

    @staticmethod
    def _series(store: Store, data: dict, now: float) -> None:
        after = max(store.first_and_last_window()[1] or 0.0, now - (WINDOW_DAYS + 1) * 86400)     # sent twice: kept once
        lately = max(after, now - (SAMPLE_DAYS + 1) * 86400)

        def when(v, since: float) -> bool:
            return _num(v, 0, now + 60) is not None and v > since
        wins = []
        for ts, secs, code, ev in _rows(data["windows"], 4, OLD_BATCH):
            if when(ts, after) and _num(secs, 1, 3600) and isinstance(code, str) and _CODE.fullmatch(code):
                ev = [t for t in (_text(e, 300) for e in ev[:8]) if t] if isinstance(ev, list) else []
                wins.append((ts, secs, code, json.dumps(ev) if ev else None))
        samples = []
        for ts, role, target, sent, got, *rtts in _rows(data.get("samples"), 10, 30000):
            sent, got = _num(sent, 0, 1e5), _num(got, 0, 1e5)
            if when(ts, lately) and _text(role, 120) and sent is not None and got is not None and got <= sent:
                samples.append((ts, _text(role, 120), _text(target, 300), int(sent), int(got), *(_num(v, 0, 1e6) for v in rtts)))
        link = [(r[0], *(_num(v, 0, 1e6) for v in r[1:])) for r in _rows(data.get("link"), 6, OLD_BATCH) if when(r[0], lately)]
        store.db.executemany("INSERT INTO windows (ts, seconds, code, evidence) VALUES (?,?,?,?)", wins)
        store.db.executemany("INSERT INTO samples (ts, role, target, sent, received, rtt_min, rtt_avg, rtt_max, jitter, rtt_median)"
                             " VALUES (?,?,?,?,?,?,?,?,?,?)", samples)
        store.db.executemany("INSERT INTO link_usage VALUES (?,?,?,?,?,?)", link)

    @staticmethod
    def _documents(store: Store, docs, print_: str, now: float) -> None:
        if not isinstance(docs, dict) or not print_:
            raise DetailError("incomplete data")

        def when(v) -> bool:
            return _num(v, 0, now + 60) is not None

        def rows(table: str, width: int) -> list[list]:
            return _rows(docs.get(table), width, LIMITS[table])
        incidents = []
        for iid, opened, closed, code, ev, peak, scope, details in rows("incidents", 8):
            try:
                ev = json.loads(ev) if isinstance(ev, str) and len(ev) <= MAX_BLOB else []
            except (ValueError, RecursionError):
                ev = []
            ev = [t for t in (_text(e, 300) for e in ev[:20]) if t] if isinstance(ev, list) else []
            if _id(iid) and when(opened) and isinstance(code, str) and _CODE.fullmatch(code) and _text(scope, 120):
                closed = max(opened, closed) if when(closed) else None
                incidents.append((iid, opened, closed, code, json.dumps(ev), _num(peak, 0, 100) or 0, _text(scope, 120), _blob(details)))
        routes = [(r[0], r[1], _text(r[2], 200), _text(r[3], 120), r[4], r[5], _id(r[6])) for r in rows("route_events", 7)
                  if _id(r[0]) and when(r[1]) and isinstance(r[4], str) and _CODE.fullmatch(r[4]) and _blob(r[5])]
        captures = [(r[0], _id(r[1]), r[2], _text(r[3], 20), _text(r[4], 200), r[5]) for r in rows("captures", 6)
                    if _id(r[0]) and when(r[2]) and _blob(r[5])]
        new = {"incidents (id, opened, closed, code, evidence, peak_loss, scope, details)": incidents,
               "route_events (id, ts, target, grp, kind, data, incident_id)": routes,
               "captures (id, incident_id, ts, kind, target, data)": captures,
               **{f"{t} (ts, data)": [(r[0], r[1]) for r in rows(t, 2) if when(r[0]) and _blob(r[1])]
                  for t in ("networks", "speedtests", "doctor_runs")}}
        for table, values in new.items():
            store.db.execute(f"DELETE FROM {table.split()[0]}")
            if values:
                store.db.executemany(f"INSERT OR IGNORE INTO {table} VALUES ({','.join('?' * len(values[0]))})", values)
        for k, v in {**_clean_settings(docs.get("settings")), DOCS: print_}.items():
            store.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                             (k, json.dumps(v)))
