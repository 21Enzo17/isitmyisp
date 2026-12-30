"""The central panel (`isitmyisp hub`, #12): every site's monitor reports here, and the panel says
which ones have a problem and which ones went quiet. No web dependencies here.

  * each site has its own key; only its hash is kept, and a new one cancels the old one at once;
  * the sites' incidents are copied here as they happen, and alerted like any other;
  * a site that stops reporting opens an incident of its own. From here nobody can tell why (no
    internet, no power, the monitor unplugged), so it says so; when it comes back, its own record
    says what it was;
  * when every site goes quiet at once, the likely culprit is this panel's own connection: one alert
    about that, not one per site.
What a site sends is somebody else's data: it is checked and trimmed before it's stored.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from . import hours as hours_mod
from .alerts import Alerter
from .hubdetail import DetailError, Details, unpack
from .store import Incident, Store

SILENT_AFTER = 180         # three missed reports
HEARD_LATELY = 90          # "somebody is reporting right now"
CHECK_S = 10
MANY = 3                   # from this many sites, all of them quiet at once means it's the panel
CLOCK_SLACK = 30           # a site's clock further off than this is corrected
MAX_SITES = 500
MAX_INCIDENTS = 60
SILENT, OFFLINE = "silent", "hub_offline"
_CODE = re.compile(r"[a-z_0-9]{1,32}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_sites (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,            -- the business
    place TEXT NOT NULL DEFAULT '',-- which of its sites
    token_hash TEXT NOT NULL UNIQUE,
    created REAL NOT NULL,
    last_seen REAL,
    status TEXT,                   -- JSON: the last report, checked, without its incidents
    contact TEXT NOT NULL DEFAULT '',   -- who to talk to there
    phone TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',-- the customer number at their ISP, where the monitor is…
    seen TEXT                      -- JSON: who is on it, since when, and which incidents that covers
);
-- which of our incidents a site's own incident is (ids start over when a site's database is new: instance)
CREATE TABLE IF NOT EXISTS hub_incidents (
    site_id INTEGER NOT NULL,
    instance TEXT NOT NULL,
    remote_id INTEGER NOT NULL,
    incident_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, instance, remote_id)
);
"""


class SiteError(ValueError):
    pass


class ReportError(ValueError):
    pass


@dataclass
class Site:
    id: int
    name: str
    place: str
    created: float
    last_seen: float | None
    status: dict = field(default_factory=dict)
    contact: str = ""
    phone: str = ""
    notes: str = ""
    seen: dict = field(default_factory=dict)

    @property
    def who(self) -> str:
        return ", ".join(v for v in (self.contact, self.phone) if v)

    def seen_by(self, active: list[Incident]) -> dict | None:
        """{"by", "at"} if somebody said they're on it. A new incident there is news again."""
        ids = set(self.seen.get("ids", ()))
        return self.seen if active and ids and all(i.id in ids for i in active) else None

    @property
    def label(self) -> str:
        return f"{self.name} ({self.place})" if self.place else self.name

    def closed_now(self, now: float) -> bool:
        """Outside the opening hours the site reported (it only sends them if it wants quiet then)."""
        cfg = self.hours
        return cfg is not None and not hours_mod.is_open(cfg, now)

    @property
    def hours(self) -> dict | None:
        days = self.status.get("hours")
        return {"enabled": True, "days": days} if days else None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _names(name: str, place: str) -> tuple[str, str]:
    name, place = (" ".join((v or "").split()) for v in (name, place))
    if not name or len(name) > 60 or len(place) > 60:
        raise SiteError("the business needs a name, of up to 60 letters")
    return name, place


def _phone(v: str) -> str:
    v = " ".join((v or "").split())
    if v and not (len(v) <= 40 and re.fullmatch(r"\+?[\d ()./-]{4,}", v)):
        raise SiteError("the phone can only have digits, spaces and + ( ) - . /")
    return v


# ------------------------------------------------------------------ what a site sends

def _num(v, lo: float, hi: float) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v) if lo <= v <= hi else None


def _text(v, limit: int) -> str:
    return "".join(c for c in v if c.isprintable())[:limit] if isinstance(v, str) else ""


def _ruled(v) -> dict:
    """What an ISP-side incident rules out, as the monitor's own details have it. Anything odd is dropped."""
    if not isinstance(v, dict):
        return {}
    codes = {k: [c for c in v[k][:10] if isinstance(c, str) and _CODE.fullmatch(c)]
             for k in ("ruled_out", "not_ruled_out") if isinstance(v.get(k), list)}
    if not any(codes.values()):
        return {}
    link = v.get("link") if isinstance(v.get("link"), dict) else {}
    nums = {k: _num(link.get(k), 0, 1e6) for k in ("down_mbps", "up_mbps", "down_pct", "up_pct", "cpu_pct")}
    return codes | {"link": nums if nums["down_mbps"] is not None and nums["up_mbps"] is not None else None}


def clean(raw, now: float) -> tuple[dict, list[dict]]:
    """(status, incidents) of a report, checked. Times are moved to this machine's clock when the
    site's is off (a Raspberry Pi without internet at boot can be days behind)."""
    if not isinstance(raw, dict) or raw.get("v") != 1:
        raise ReportError("unknown report format")
    instance, sent = _text(raw.get("instance"), 32), _num(raw.get("sent"), 0, 1e11)
    if not instance or sent is None or not isinstance(raw.get("incidents"), list):
        raise ReportError("incomplete report")
    shift = now - sent if abs(now - sent) > CLOCK_SLACK else 0.0
    try:
        days = hours_mod.validate({"enabled": True, "days": raw["hours"]})["days"] if raw.get("hours") else None
    except (hours_mod.HoursError, AttributeError, TypeError, ValueError):
        days = None
    status = {"instance": instance, "version": _text(raw.get("version"), 20), "isp": _text(raw.get("isp"), 80),
              "stale": bool(raw.get("stale")), "uptime": _num(raw.get("uptime"), 0, 1e10),
              "availability_24h": _num(raw.get("availability_24h"), 0, 100),
              "latency_ms": _num(raw.get("latency_ms"), 0, 1e5), "hours": days, "clock_off": round(shift),
              "detail": raw["detail"] if isinstance(raw.get("detail"), bool) else None}   # None: from before it could
    incs = []
    for i in raw["incidents"][:MAX_INCIDENTS]:
        if not isinstance(i, dict):
            continue
        rid, opened = i.get("id"), _num(i.get("opened"), 0, 1e11)
        code, scope = i.get("code"), _text(i.get("scope"), 80)
        if isinstance(rid, bool) or not isinstance(rid, int) or not 0 < rid < 2**62 or opened is None or not scope \
                or not isinstance(code, str) or not _CODE.fullmatch(code):
            continue
        closed = _num(i.get("closed"), 0, 1e11)
        opened = min(opened + shift, now)
        closed = None if closed is None else max(opened, min(closed + shift, now))
        ev = i.get("evidence") if isinstance(i.get("evidence"), list) else []
        incs.append({"id": rid, "scope": scope, "code": code, "opened": opened, "closed": closed,
                     "evidence": [t for t in (_text(e, 200) for e in ev[:3]) if t],
                     "intermittent": bool(i.get("intermittent")), "ruled": _ruled(i.get("ruled"))})
    return status, incs


# ------------------------------------------------------------------ the sites

class Sites:
    def __init__(self, store: Store):
        self.store = store
        self.db, self.lock = store.db, store._lock
        self.details = Details(store.path.parent / "sites")
        with self.lock:
            self.db.executescript(SCHEMA)
            have = {r[1] for r in self.db.execute("PRAGMA table_info(hub_sites)")}
            for col in ("contact", "phone", "notes"):
                if col not in have:
                    self.db.execute(f"ALTER TABLE hub_sites ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            if "seen" not in have:
                self.db.execute("ALTER TABLE hub_sites ADD COLUMN seen TEXT")
            self.db.commit()

    # -- reads

    _COLS = "id, name, place, created, last_seen, status, contact, phone, notes, seen"

    @staticmethod
    def _row(r) -> Site:
        return Site(r[0], r[1], r[2], r[3], r[4], json.loads(r[5]) if r[5] else {}, r[6], r[7], r[8],
                    json.loads(r[9]) if r[9] else {})

    def all(self) -> list[Site]:
        with self.lock:
            rows = self.db.execute(f"SELECT {self._COLS} FROM hub_sites ORDER BY name COLLATE NOCASE, place").fetchall()
        return [self._row(r) for r in rows]

    def get(self, site_id: int) -> Site | None:
        with self.lock:
            r = self.db.execute(f"SELECT {self._COLS} FROM hub_sites WHERE id = ?", (site_id,)).fetchone()
        return self._row(r) if r else None

    def by_token(self, auth_header: str | None) -> Site | None:
        """The site whose key this Authorization header carries. Looked up by hash, never compared as text."""
        scheme, _, token = (auth_header or "").partition(" ")
        if scheme != "Bearer" or not token.strip():
            return None
        with self.lock:
            r = self.db.execute(f"SELECT {self._COLS} FROM hub_sites WHERE token_hash = ?",
                                (_hash(token.strip()),)).fetchone()
        return self._row(r) if r else None

    def incidents(self, site_id: int, since: float, limit: int = 200) -> list[Incident]:
        """Newest first, with the scope as the site itself knows it ('internet', 'service:…', 'silent')."""
        with self.lock:
            rows = self.db.execute("SELECT id, opened, closed, code, evidence, peak_loss, scope, details FROM incidents"
                                   " WHERE scope >= ? AND scope < ? AND (closed IS NULL OR closed >= ?)"
                                   " ORDER BY opened DESC, id DESC LIMIT ?",
                                   (f"site:{site_id}:", f"site:{site_id};", since, limit)).fetchall()
        return [Incident(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5], r[6].split(":", 2)[2],
                         json.loads(r[7]) if r[7] else None) for r in rows]

    def active(self) -> dict[int, list[Incident]]:
        out: dict[int, list[Incident]] = {}
        for i in self.store.active_incidents():
            if i.scope.startswith("site:"):
                _, sid, inner = i.scope.split(":", 2)
                out.setdefault(int(sid), []).append(dataclasses.replace(i, scope=inner))
        return out

    def offline(self) -> Incident | None:
        return next((i for i in self.store.active_incidents() if i.scope == "hub"), None)

    # -- changes

    def add(self, name: str, place: str = "") -> tuple[int, str]:
        """(id, key). The key is shown once: only its hash is kept."""
        name, place = _names(name, place)
        token = secrets.token_urlsafe(32)
        with self.lock:
            if self.db.execute("SELECT COUNT(*) FROM hub_sites").fetchone()[0] >= MAX_SITES:
                raise SiteError(f"at most {MAX_SITES} sites")
            self._unique(name, place, 0)
            cur = self.db.execute("INSERT INTO hub_sites (name, place, token_hash, created) VALUES (?,?,?,?)",
                                  (name, place, _hash(token), time.time()))
            self.db.commit()
        self.details.forget(int(cur.lastrowid))       # ids are reused: never the measurements of a site that was here
        return int(cur.lastrowid), token

    def _unique(self, name: str, place: str, but: int) -> None:
        if self.db.execute("SELECT 1 FROM hub_sites WHERE name = ? COLLATE NOCASE AND place = ? COLLATE NOCASE"
                           " AND id != ?", (name, place, but)).fetchone():
            raise SiteError("there is already a site with that name")

    def rename(self, site_id: int, name: str, place: str) -> None:
        name, place = _names(name, place)
        with self.lock:
            self._unique(name, place, site_id)
            self.db.execute("UPDATE hub_sites SET name = ?, place = ? WHERE id = ?", (name, place, site_id))
            self.db.commit()

    def set_contact(self, site_id: int, contact: str, phone: str, notes: str) -> None:
        contact, phone = " ".join((contact or "").split()), _phone(phone)
        notes = "\n".join(line.rstrip() for line in (notes or "").strip().splitlines())
        if len(contact) > 60 or len(notes) > 600:
            raise SiteError("the contact can have up to 60 letters and the notes up to 600")
        with self.lock:
            self.db.execute("UPDATE hub_sites SET contact = ?, phone = ?, notes = ? WHERE id = ?",
                            (contact, phone, notes, site_id))
            self.db.commit()

    def set_seen(self, site_id: int, by: str | None, now: float | None = None) -> None:
        """`by` is on what's open there now; None: nobody is."""
        ids = [i.id for i in self.active().get(site_id, [])]
        seen = json.dumps({"by": by, "at": now or time.time(), "ids": ids}) if by and ids else None
        with self.lock:
            self.db.execute("UPDATE hub_sites SET seen = ? WHERE id = ?", (seen, site_id))
            self.db.commit()

    def new_key(self, site_id: int) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.db.execute("UPDATE hub_sites SET token_hash = ? WHERE id = ?", (_hash(token), site_id))
            self.db.commit()
        return token

    def delete(self, site_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM incidents WHERE scope >= ? AND scope < ?",
                            (f"site:{site_id}:", f"site:{site_id};"))
            self.db.execute("DELETE FROM hub_incidents WHERE site_id = ?", (site_id,))
            self.db.execute("DELETE FROM hub_sites WHERE id = ?", (site_id,))
            self.db.commit()
        self.details.forget(site_id)

    def prune(self, now: float) -> None:
        self.store.prune(now=now)
        with self.lock:
            self.db.execute("DELETE FROM hub_incidents WHERE incident_id NOT IN (SELECT id FROM incidents)")
            self.db.commit()
        self.details.prune(now)

    # -- a report comes in

    def record(self, site_id: int, raw, now: float | None = None) -> dict | None:
        """Returns how far its measurements have got, if it sends them: the monitor goes on from there."""
        now = now or time.time()
        status, incs = clean(raw, now)
        with self.lock:
            site = self.get(site_id)
            if site is None:        # removed while its report was on the way
                return None
            self._mirror(site, status["instance"], incs, now)
            for quiet in (i for i in self.active().get(site_id, []) if i.scope == SILENT):
                self.store.set_incident_details(quiet.id, {**(quiet.details or {}),
                                                           "during": self._what_it_was(site_id, quiet, status, now)})
                self.store.close_incident(quiet.id, now)
            self.db.execute("UPDATE hub_sites SET last_seen = ?, status = ? WHERE id = ?",
                            (now, json.dumps(status), site_id))
            self.db.commit()
        if status["detail"] is False and site_id in self.details:
            self.details.forget(site_id)              # they said "only the summary": what was here goes too
        # its clock is off: times that don't match these would only make a mess of the charts
        return self.details.have(site_id) if status["detail"] and not status["clock_off"] else None

    def add_detail(self, site_id: int, body: bytes, now: float | None = None) -> dict:
        """One batch of measurements (hubdetail.py). Returns how far they have got."""
        data = unpack(body)
        site = self.get(site_id)
        if site is None or not site.status.get("detail"):
            raise DetailError("this site only sends its summary")
        return self.details.add(site_id, data, now)

    def _mirror(self, site: Site, instance: str, incs: list[dict], now: float) -> None:
        known = {rid: iid for rid, iid in self.db.execute(
            "SELECT remote_id, incident_id FROM hub_incidents WHERE site_id = ? AND instance = ?", (site.id, instance))}
        still_open = set()
        for i in incs:
            iid = known.get(i["id"])
            details = {"site": site.label, "contact": site.who, **i["ruled"],
                       **({"intermittent": True} if i["intermittent"] else {})}
            if iid is None:
                iid = self.store.open_incident(i["code"], i["evidence"], ts=i["opened"], scope=f"site:{site.id}:{i['scope']}")
                self.store.set_incident_details(iid, details)
                self.db.execute("INSERT INTO hub_incidents VALUES (?,?,?,?)", (site.id, instance, i["id"], iid))
            else:
                r = self.db.execute("SELECT closed FROM incidents WHERE id = ?", (iid,)).fetchone()
                if r is None or r[0] is not None:
                    continue                                   # over, here and there
                self.store.update_incident(iid, i["code"], i["evidence"])
                self.store.set_incident_details(iid, details)
            if i["closed"] is None:
                still_open.add(iid)
            else:
                self.store.close_incident(iid, i["closed"])
        # open here, but the site doesn't list it any more (its database is new, or it was too long ago)
        for i in self.active().get(site.id, []):
            if i.scope != SILENT and i.id not in still_open:
                self.store.close_incident(i.id, now)

    def _what_it_was(self, site_id: int, quiet: Incident, status: dict, now: float) -> str | None:
        """Why the site was quiet, now that its own record is here: the cause it measured meanwhile,
        "reboot" if the machine started in between, or None when neither explains it."""
        from .report import is_cut
        if status["uptime"] is not None and now - status["uptime"] > quiet.opened + 5:
            return "reboot"
        for i in self.incidents(site_id, quiet.opened - 60):
            if i.scope == "internet" and is_cut(i.code) and i.opened <= now:
                return i.code
        return None


# ------------------------------------------------------------------ who went quiet

class Watcher:
    """Opens an incident for each site that stops reporting; record() closes it when it's back."""

    def __init__(self, sites: Sites, started: float | None = None):
        self.sites = sites
        self.grace_from = time.time() if started is None else started       # just started: give everyone time to report
        self._last_check: float | None = None

    def check(self, now: float | None = None) -> None:
        now = now or time.time()
        if self._last_check is not None and not 0 <= now - self._last_check <= HEARD_LATELY:
            self.grace_from = now                      # this machine was asleep, or its clock jumped
        self._last_check = now
        store, active = self.sites.store, self.sites.active()
        watched = []
        for s in self.sites.all():
            if s.last_seen is None or s.closed_now(now) or any(i.scope == SILENT for i in active.get(s.id, [])):
                continue
            since = s.last_seen
            if s.hours:                                # opened a minute ago: its machine is still starting
                since = max(since, hours_mod.current_open_start(s.hours, now) or 0)
            watched.append((s, since))
        late = [(s, since) for s, since in watched if now - max(since, self.grace_from) > SILENT_AFTER]
        offline = self.sites.offline()
        if offline:
            if not any(now - s.last_seen <= HEARD_LATELY for s in self.sites.all() if s.last_seen):
                return
            store.close_incident(offline.id, now)
            self.grace_from = now
            return
        if late and len(watched) >= MANY and all(now - s.last_seen > HEARD_LATELY for s, _ in watched):
            store.open_incident(OFFLINE, [], ts=max(s.last_seen for s, _ in watched), scope="hub")
            return
        for s, since in late:
            iid = store.open_incident(SILENT, [], ts=since, scope=f"site:{s.id}:{SILENT}")
            store.set_incident_details(iid, {"site": s.label, "contact": s.who})
        store.commit()


class HubAlerter(Alerter):
    """The monitor's alerter, holding back what happens at a site while it's closed."""

    def __init__(self, sites: Sites, lang_getter, **kw):
        super().__init__(sites.store, lang_getter, **kw)
        self.sites = sites

    def held(self, inc: Incident, now: float) -> bool:
        if not inc.scope.startswith("site:"):
            return False
        site = self.sites.get(int(inc.scope.split(":", 2)[1]))
        return site is not None and site.closed_now(now)


class Loop:
    """The panel's own thread: who went quiet, what to alert, and once a day what to forget."""

    def __init__(self, sites: Sites, lang_getter):
        self.sites = sites
        self.watcher, self.alerter = Watcher(sites), HubAlerter(sites, lang_getter)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="hub-loop")
        self._pruned = 0.0

    def start(self) -> Loop:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.wait(CHECK_S):
            try:
                now = time.time()
                self.watcher.check(now)
                self.alerter.tick(now)
                if now - self._pruned > 86400:
                    self._pruned = now
                    self.sites.prune(now)
            except Exception as exc:      # noqa: BLE001  one bad round must not leave every site unwatched
                if not self._stop.is_set():
                    print(f"hub: {type(exc).__name__}: {exc}")
