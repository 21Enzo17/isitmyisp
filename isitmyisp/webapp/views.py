"""Data shaping for the web pages (no Flask here: easy to test)."""

from __future__ import annotations

import math
import statistics
import time
from dataclasses import dataclass, field

from .. import mos as mos_mod
from ..api import is_stale
from ..report import (
    UNMEASURED,
    _anchor_series,
    _midnight,
    availability,
    daily,
    fmt_duration,
    fmt_pct,
    is_cut,
)
from ..settings import Settings
from ..store import Incident, Store
from . import charts

ROLE_ORDER = {"home": 0, "isp": 1, "anchor": 2, "voip": 3, "tcp": 4, "dns": 5}
CAUSE_CLASS = {"ok": "ok", "local": "warn", "access": "bad", "isp": "bad", "remote": "info", "dns": "info", "device_down": "warn",
               "no_data": "muted", "stale": "muted", "silent": "bad", "hub_offline": "bad", "config": "warn", "path_local": "bad",
               "path_remote": "info", "unknown": "muted", "saturation": "warn", "loop": "warn", "speedtest": "muted",
               "route_slower": "bad", "public_ip": "bad", "unstable_rekey": "warn", "unstable_config": "warn",
               "unstable_path_local": "bad", "unstable_path_remote": "info", "unstable_unknown": "muted"}


@dataclass
class TargetCard:
    role: str
    target: str
    loss: float
    median: float | None
    status: str  # ok | warn | bad
    history: object = None       # charts.Plot: latency over the last 6 hours
    worst: float | None = None   # worst loss in those 6 hours (%)


@dataclass
class Point:
    """One row of "your network, point by point", grouped the way a technician reads it:
    each internet destination with its ping AND its TCP handshake, all DNS servers in one row."""
    kind: str                    # home | isp | internet | voip | dns
    target: str                  # address, or the list of DNS servers
    median: float | None         # ms (DNS: the slowest server)
    loss: float                  # % (DNS: the worst server)
    status: str                  # ok | warn | bad
    history: object = None       # charts.Plot, 6 h of latency
    worst: float | None = None   # worst loss in those 6 h
    tcp_ms: float | None = None  # internet destinations: TCP handshake to port 443
    tcp_loss: float | None = None
    count: int = 1               # DNS: how many servers


def _worse(a: str, b: str) -> str:
    order = {"ok": 0, "warn": 1, "bad": 2}
    return a if order.get(a, 0) >= order.get(b, 0) else b


def build_points(targets: list) -> list[Point]:
    tcp = {c.target[len("tcp://"):].rsplit(":", 1)[0]: c for c in targets if c.role == "tcp"}
    out: list[Point] = []
    for c in targets:
        if c.role in ("home", "isp", "voip"):
            out.append(Point(c.role, c.target, c.median, c.loss, c.status, c.history, c.worst))
        elif c.role == "anchor":
            t = tcp.get(c.target)
            status = _worse(c.status, t.status) if t else c.status
            out.append(Point("internet", c.target, c.median, c.loss, status, c.history, c.worst,
                             t.median if t else None, t.loss if t else None))
    dns = [c for c in targets if c.role == "dns"]
    if dns:
        slowest = max(dns, key=lambda c: (c.median is None, c.median or 0))
        status = "ok"
        for c in dns:
            status = _worse(status, c.status)
        out.append(Point("dns", ", ".join(c.target[len("dns://"):] for c in dns), slowest.median,
                         max(c.loss for c in dns), status, slowest.history,
                         max((c.worst or 0) for c in dns), count=len(dns)))
    return out


def fit(items: list, cap: int, state=lambda x: "good", tick: int = 0) -> tuple[list, dict, dict | None]:
    """At most `cap` lines for a fixed-size panel. Items that are down (then the ones that are degraded) are pinned (they never rotate
    away); the rest rotate one page per `tick` (the board refreshes every 30 s, so no JavaScript).
    Returns (shown in their original order, {"bad", "none", "good"} counts of what's hidden right now,
    rotation {"page", "pages", "shown", "total"} or None when everything fits)."""
    hidden = {"bad": 0, "none": 0, "good": 0}
    if len(items) <= cap:
        return items, hidden, None
    room = cap - 1                     # one line says what's going on
    pinned = ([i for i in items if state(i) == "bad"] + [i for i in items if state(i) == "warn"])[:room]
    pinned_ids = set(map(id, pinned))
    rest = [i for i in items if id(i) not in pinned_ids]
    slots = room - len(pinned)
    page, pages, window = 0, 1, []
    if slots > 0 and rest:
        pages = -(-len(rest) // slots)
        page = tick % pages
        # the last page wraps to the first items, so the panel keeps the same number of rows
        window = [rest[(page * slots + k) % len(rest)] for k in range(min(slots, len(rest)))]
    keep = pinned_ids | set(map(id, window))
    for i in items:
        if id(i) not in keep:
            hidden[state(i) if state(i) in hidden else "good"] += 1
    shown = [i for i in items if id(i) in keep]
    return shown, hidden, {"page": page + 1, "pages": pages, "shown": len(shown), "total": len(items)}


@dataclass
class Hop:
    """One node of the path shown in the hero: your network -> your ISP -> the internet."""
    key: str             # home | isp | internet
    name: str            # IP, ISP name...
    detail: str          # second line
    median: float | None
    loss: float | None
    state: str           # good | warn | bad | none
    blamed: bool = False  # the current verdict points here


BLAME = {"local": "home", "loop": "home", "saturation": "home", "access": "isp", "isp": "isp", "remote": "internet", "dns": "internet"}


@dataclass
class Dashboard:
    has_data: bool = False
    code: str = "no_data"
    css: str = "muted"
    group: str = "none"
    updated: float | None = None
    updated_ago: str = ""
    active: object = None
    active_for: str = ""
    healthy_pct: str = "—"
    kpi: dict = field(default_factory=dict)   # availability, time without outages, latency: value, delta, spark
    incidents_24h: int = 0
    worst_24h: str = "0.0%"
    timeline: object = None
    path: list[Hop] = field(default_factory=list)
    anchors: list[TargetCard] = field(default_factory=list)
    isp_name: str = ""
    day: dict = field(default_factory=dict)   # {"n", "dur", "by": {group: count}}
    targets: list[TargetCard] = field(default_factory=list)
    points: list = field(default_factory=list)   # build_points(targets)
    tunnels: list = field(default_factory=list)
    brief: list = field(default_factory=list)
    services: list = field(default_factory=list)
    devices: list = field(default_factory=list)
    link: dict | None = None
    link_enabled: bool = False
    recent: list = field(default_factory=list)
    routes: dict | None = None    # path changes of the last days (#97)
    failover: dict | None = None   # on the backup link right now
    calls: dict | None = None      # estimated call quality (E-model)
    speed: dict | None = None      # speed test state and last results
    month: dict | None = None      # availability day by day, the last 30 days (month_view)


def _sample_loss(s: dict) -> float:
    return 100.0 * (s["sent"] - s["received"]) / s["sent"] if s["sent"] else 0.0


def dashboard_data(store: Store, settings: Settings, now: float | None = None, lang: str | None = None) -> Dashboard:
    """`lang`: the page's language (?lang= wins over the saved one)."""
    now = now or time.time()
    lang = lang or settings.lang
    d = Dashboard()
    last = store.last_window()
    if not last:
        return d
    d.has_data = True
    d.updated = last[0]
    d.updated_ago = fmt_duration(max(0, now - last[0]))
    d.code = "stale" if is_stale(last, now) else last[2]
    d.group = charts.GROUP.get(d.code, "none")
    d.css = CAUSE_CLASS.get(d.code, "muted")

    active = [i for i in store.active_incidents() if i.scope == "internet"]
    if active:
        d.active, d.active_for = active[-1], fmt_duration(now - active[-1].opened)

    start = now - 86400
    windows = store.windows_between(start, now)
    if windows:
        start = max(start, windows[0][0] - windows[0][1])
        d.healthy_pct = fmt_pct(availability(windows))
        incs = [i for i in store.incidents_between(start, now) if i.code not in UNMEASURED]
        d.incidents_24h = len(incs)
        d.worst_24h = f"{max((i.peak_loss for i in incs), default=0.0):.1f}%"
        by: dict[str, int] = {}
        for i in incs:
            g = charts.GROUP.get(i.code, "other")
            by[g] = by.get(g, 0) + 1
        d.day = {"n": len(incs), "dur": fmt_duration(sum(i.duration(now) for i in incs)), "by": by, "hours": False}
        from .. import hours as hours_mod
        bh = hours_mod.load(store)
        if hours_mod.active(bh):
            # downtime that fell while the business was open (each incident clipped to the last 24 h)
            in_s = sum(hours_mod.in_hours(bh, max(i.opened, now - 86400), i.closed or now) for i in incs)
            d.day |= {"hours": True, "open_s": in_s, "open_dur": fmt_duration(in_s)}
        end = last[0]  # draw up to the last finished window: the one in progress isn't "missing data"
        series = _anchor_series(store.samples_between(start, end, role="anchor"))
        backup = [(i.opened, i.closed or now) for i in store.incidents_between(start, now, scope="failover")]
        d.calls = call_summary(store, settings, start, end)
        d.timeline = charts.timeline(windows, series, start, end, backup=backup,
                                     calls=d.calls["series"] if d.calls else None,
                                     routes=route_marks(store, start, end, lang),
                                     tcp=_tcp_series(store, start, end))
        d.brief = list(reversed(store.brief_events(start, end)))[:12]
        # stale: the KPIs are the last known state, as of the last window ("8 d without outages" stops growing)
        d.kpi = kpis(store, windows, series, start, d.updated if d.code == "stale" else now)
        d.month = month_view(store, now)

    # the latest measurement of every target (they make up the path in the hero), with 6 h of history
    h_start = now - 6 * 3600
    history: dict[str, list] = {}
    for row in store.samples_between(h_start, now):
        history.setdefault(row["target"], []).append(row)
    for s in sorted(store.latest_samples(), key=lambda s: (ROLE_ORDER.get(s["role"], 9), s["target"])):
        if s["role"].startswith(("tunnel_", "service:")):
            continue
        loss = _sample_loss(s)
        status = "bad" if loss >= 5 else "warn" if loss > 0 else "ok"
        rows = history.get(s["target"], [])
        d.targets.append(TargetCard(s["role"], s["target"], loss, s["rtt_median"], status,
                                    charts.plot([(r["ts"], r["rtt_median"]) for r in rows], h_start, now,
                                                unit=" ms", floor=5),
                                    max((_sample_loss(r) for r in rows), default=None)))
    d.anchors = [c for c in d.targets if c.role == "anchor"]
    d.points = build_points(d.targets)
    net = store.network_at(now) or {}
    d.isp_name = net.get("isp_name") or ""
    d.path = _path(d, net)
    d.recent = recent_incidents(store, now)
    d.routes = route_cards(store, settings, now=now, lang=lang)
    d.speed = speed_status(store, settings, now)
    fo = next((i for i in store.incidents_between(now - 400 * 86400, now, scope="failover") if i.closed is None), None)
    if fo:
        det = fo.details or {}
        d.failover = {"since": fo.opened, "for": fmt_duration(now - fo.opened),
                      "primary": (det.get("primary") or {}).get("name") or "",
                      "backup": (det.get("backup") or {}).get("name") or d.isp_name}
    d.tunnels = tunnel_cards(store, settings, now, lang)
    d.services = service_cards(store, settings, now)
    d.devices = device_cards(store, settings, now)
    d.link_enabled = bool(settings.link.get("enabled"))
    rows = store.link_usage_between(now - 3 * 3600, now)
    if rows:
        ts, down, up, dpct, upct, cpu = rows[-1]
        pct = dpct is not None
        d.link = {"down": down, "up": up, "down_pct": dpct, "up_pct": upct, "cpu": cpu, "pct": pct,
                  "plot": charts.plot([(r[0], r[3] if pct else r[1]) for r in rows], now - 3 * 3600, now,
                                      unit="%" if pct else " Mbps", ymax=100 if pct else None, floor=10,
                                      threshold=85 if pct else None),
                  "xticks": charts.xticks(now - 3 * 3600, now), "cols": _link_cols(rows, now - 3 * 3600, now)}
    return d


def _link_cols(rows: list[tuple], start: float, end: float, n: int = 36) -> list[dict]:
    """Hover columns for the link chart: peak download in each 5-minute slice."""
    size = (end - start) / n
    cols = [{"start": start + i * size, "end": start + (i + 1) * size, "down": None, "pct": None,
             "flip": i >= n * 2 / 3} for i in range(n)]
    for ts, down, _up, dpct, _upct, _cpu in rows:
        i = int((ts - start) / size)
        if 0 <= i < n and (cols[i]["down"] is None or down > cols[i]["down"]):
            cols[i]["down"], cols[i]["pct"] = down, dpct
    return cols


def _state(loss: float | None) -> str:
    return "none" if loss is None else "bad" if loss >= 5 else "warn" if loss > 0 else "good"


def _path(d: Dashboard, net: dict) -> list[Hop]:
    home = next((c for c in d.targets if c.role == "home"), None)
    isp = next((c for c in d.targets if c.role == "isp"), None)
    inet_loss = statistics.fmean(c.loss for c in d.anchors) if d.anchors else None
    meds = [c.median for c in d.anchors if c.median is not None]
    hops = [Hop("home", home.target if home else "—", "", home.median if home else None,
                home.loss if home else None, _state(home.loss if home else None)),
            Hop("isp", d.isp_name or (isp.target if isp else "—"), isp.target if isp and d.isp_name else "",
                isp.median if isp else None, isp.loss if isp else None, _state(isp.loss if isp else None)),
            Hop("internet", str(len(d.anchors)), "", statistics.median(meds) if meds else None,
                inet_loss, _state(inet_loss))]
    blamed = BLAME.get(d.code)
    for h in hops:
        h.blamed = h.key == blamed
        if d.code in ("stale", "no_data"):
            h.state = "none"
    return hops


@dataclass
class TunnelCard:
    name: str
    type: str
    underlay: str
    overlay: str
    state: str  # up | down | no_data
    cause: str | None
    css: str
    loss_inside: float | None
    loss_outside: float | None
    since: str = ""
    # unstable tunnel (#99): drops that don't make an outage each, but many of them
    unstable: str | None = None         # the open incident's code (unstable_<cause>)
    unstable_since: str = ""
    hourly: list[int] = field(default_factory=list)   # drops per hour, last 24 h, oldest first
    drops: int = 0                      # in the last 24 h
    micro: int = 0                      # of those, too short to open an outage
    every: str = ""                     # they repeat at this interval
    route_changed: bool = False         # the stretch started right after a path change


def tunnel_cards(store: Store, settings: Settings, now: float | None = None,
                 lang: str | None = None) -> list[TunnelCard]:
    now = now or time.time()
    lang = lang or settings.lang
    latest = {s["role"]: s for s in store.latest_samples() if s["role"].startswith("tunnel_")}
    from ..tunnels import fmt_every, hourly, instability
    act = store.active_incidents()
    active = {i.tunnel: i for i in act if i.tunnel}
    shaky = {i.scope.split(":", 2)[2]: i for i in act if i.scope.startswith("unstable:tunnel:")}
    cards = []
    for t in settings.tunnels:
        over, under = latest.get(f"tunnel_over:{t.name}"), latest.get(f"tunnel_under:{t.name}")
        inc = active.get(t.name)
        if inc:
            state, cause, css, since = "down", inc.code, CAUSE_CLASS.get(inc.code, "bad"), fmt_duration(now - inc.opened)
        elif over and over["sent"]:
            state, cause, css, since = "up", None, "ok", ""
        else:
            state, cause, css, since = "no_data", None, "muted", ""
        c = TunnelCard(t.name, t.type, t.underlay, t.overlay, state, cause, css,
                       _sample_loss(over) if over else None, _sample_loss(under) if under else None, since)
        ins = instability(store, t.name, now)
        day = [d for d in ins.drops if d.start >= now - 86400]
        c.hourly, c.drops, c.micro = hourly(ins.drops, now), len(day), sum(1 for d in day if d.windows < 2)
        u = shaky.get(t.name)
        if u is not None:
            c.unstable, c.unstable_since = u.code, fmt_duration(now - u.opened)
            every = (u.details or {}).get("every")
            c.every = fmt_every(every) if every else ""
            c.route_changed = bool((u.details or {}).get("route_event"))
            if state == "up":
                c.css = CAUSE_CLASS.get(u.code, "warn")
        cards.append(c)
    return cards


@dataclass
class IncidentRow:
    id: int
    details: dict | None
    scope: str
    code: str
    css: str
    opened: float
    closed: float | None
    duration: str
    evidence: list[str]
    drops: int = 0      # an intermittent one: how many times it dropped and came back
    summary: str = ""   # one plain sentence, for "only some destinations failed"
    path: list[str] = field(default_factory=list)   # what the route tracing says about it (#97)
    count: int = 1      # back-to-back repeats of the same failure folded into this row
    first: float = 0.0  # when the earliest of them opened (== opened when count is 1)

    @property
    def who(self) -> str:
        """Whose problem it was: isp | you | other (nobody's or unknown count as other)."""
        group = charts.GROUP.get(self.code, "other")
        return group if group in ("isp", "you") else "other"


FOLD_SCOPES = ("service:", "device:", "tunnel:")   # a service failing 28 times in a night is one story


def remote_summary_for(i: Incident, lang: str) -> str:
    from ..texts import remote_summary
    return remote_summary(i.evidence, lang) if i.code == "remote" else ""


def incident_rows(store: Store, t: dict, days: int = 30, now: float | None = None,
                  lang: str = "en") -> list[IncidentRow]:
    from ..routes import diagnosis_lines
    now = now or time.time()
    rows: list[IncidentRow] = []
    keys: list[tuple] = []
    totals: list[float] = []
    for i in reversed(store.incidents_between(now - days * 86400, now, scope=None)):
        key = (i.scope, i.code)
        if rows and keys[-1] == key and i.scope.startswith(FOLD_SCOPES) and i.closed is not None:
            last = rows[-1]          # newest first: this one is older than the row it folds into
            last.count += 1
            last.first = i.opened
            totals[-1] += i.duration(now)
            last.duration = fmt_duration(totals[-1])
            continue
        keys.append(key)
        totals.append(i.duration(now))
        bare = i.scope.removeprefix("route:").removeprefix("unstable:")
        scope = t["scope_internet"] if bare in ("internet", "failover", "public_ip") else bare.split(":", 1)[-1]
        rows.append(IncidentRow(i.id, i.details if i.code in ("access", "isp") else None, scope, i.code,
                                CAUSE_CLASS.get(i.code, "muted"), i.opened, i.closed,
                                fmt_duration(i.duration(now)), i.evidence[:3],
                                store.drops(i.opened, i.closed or now)
                                if (i.details or {}).get("intermittent") and i.scope == "internet" else 0,
                                remote_summary_for(i, lang),
                                diagnosis_lines(store, i, lang), first=i.opened))
    return rows


@dataclass
class ServiceCard:
    name: str
    kind: str
    target: str
    state: str          # up | down | no_data
    css: str
    ms: float | None
    since: str = ""
    detail: str = ""


def service_cards(store: Store, settings: Settings, now: float | None = None) -> list[ServiceCard]:
    now = now or time.time()
    latest = {s["role"]: s for s in store.latest_samples() if s["role"].startswith("service:")}
    active = {i.scope.split(":", 1)[1]: i for i in store.active_incidents() if i.scope.startswith("service:")}
    cards = []
    for sv in settings.services:
        sample = latest.get(f"service:{sv.name}")
        inc = active.get(sv.name)
        if inc:
            cards.append(ServiceCard(sv.name, sv.kind, sv.target, "down", "bad", None,
                                     fmt_duration(now - inc.opened), inc.evidence[0] if inc.evidence else ""))
        elif sample and sample["sent"]:
            ok = sample["received"] > 0
            cards.append(ServiceCard(sv.name, sv.kind, sv.target, "up" if ok else "down", "ok" if ok else "warn",
                                     sample["rtt_median"]))
        else:
            cards.append(ServiceCard(sv.name, sv.kind, sv.target, "no_data", "muted", None))
    return cards


def _share(days, attr: str) -> float | None:
    measured = sum(x.measured for x in days if getattr(x, attr) is not None)
    return sum(x.measured * getattr(x, attr) for x in days if getattr(x, attr) is not None) / measured if measured else None


def month_view(store: Store, now: float, days: int = 30) -> dict:
    """The last `days` days, one square each: how much of the measured time your internet worked, and
    the ISP's network on its own. Until there are that many days, it says since when it measures."""
    rows = daily(store, _midnight(now, 1 - days), now)
    first = store.first_and_last_window()[0]
    for x in rows:
        x.group = ("before" if x.before else "none" if x.internet is None
                   else "good" if x.down < 60 else charts.GROUP.get(x.culprit or "", "other"))
    young = first is not None and first > rows[0].start
    return {"days": rows, "internet": _share(rows, "internet"), "isp": _share(rows, "isp"),
            "since": first if young else None,
            # elapsed time, not calendar days: a day and a bit since yesterday evening is not "2 days"
            "n": int((now - first) // 86400) if young else days,
            "dur": fmt_duration(max(0.0, now - first)) if young else ""}


def avail_tone(pct: float | None) -> str:
    """The availability sparkline's color follows the number: green only when the day really was good."""
    return "good" if pct is None or pct >= 99.5 else ("warn" if pct >= 98 else "bad")


def _tcp_series(store: Store, start: float, end: float) -> list[tuple[float, float]]:
    """[(ts, mean TCP connect failure %)] per window: is ping loss also real loss?"""
    return [(ts, loss) for ts, loss, _ in _anchor_series(store.samples_between(start, end, role="tcp"))]


def kpis(store: Store, windows, series, start: float, now: float) -> dict:
    """The three figures next to the verdict, each with the last 24 h as a small line and the change
    against the 24 h before (None when there's nothing to compare with)."""
    out: dict = {}
    # availability: share of measured time that was healthy, hour by hour
    hourly = []
    for h in range(24):
        a, b = now - 86400 + h * 3600, now - 86400 + (h + 1) * 3600
        v = availability([w for w in windows if a <= w[0] < b])
        if v is not None:
            hourly.append(((a + b) / 2, v))
    pct = availability(windows)
    prev = availability(store.windows_between(now - 2 * 86400, now - 86400))
    out["avail"] = {"value": pct, "delta": (pct - prev) if pct is not None and prev is not None else None,
                    "tone": avail_tone(pct),
                    # scaled to the day's own range, so a good day still shows its dips
                    "spark": charts.plot(hourly, now - 86400, now, unit="%", ymax=100, floor=10,
                                         ymin=max(0.0, 10 * (min((v for _, v in hourly), default=90) // 10) - 10))}
    # time without outages: since the last internet incident ended (or since measuring started)
    # "only some destinations failed" isn't a cut (your internet worked), nor is time it couldn't measure
    incs = [i for i in store.incidents_between(now - 400 * 86400, now) if is_cut(i.code)]
    ongoing = any(i.closed is None for i in incs)
    last_end = max((i.closed for i in incs if i.closed is not None), default=None)
    first = store.first_and_last_window()[0] or start
    # the last 24 h as a strip: green while fine, the colour of whoever was at fault in each outage
    out["uptime"] = {"ongoing": ongoing, "since": None if ongoing else (last_end or first),
                     "value": None if ongoing else fmt_duration(now - (last_end or first)),
                     "strip": charts.strip_runs(sorted(windows), start, now)}
    # latency: median to the internet destinations, now vs the day before
    lats = [v for _, _, v in series if v is not None]
    lat = statistics.median(lats) if lats else None
    prev_s = [r["rtt_median"] for r in store.samples_between(now - 2 * 86400, now - 86400, role="anchor")
              if r["rtt_median"] is not None]
    plat = statistics.median(prev_s) if prev_s else None
    out["lat"] = {"value": lat, "now": lats[-1] if lats else None, "delta": (lat - plat) if lat is not None and plat is not None else None,
                  "spark": charts.plot([(ts, v) for ts, _, v in series if v is not None], start, now, unit=" ms", floor=5)}
    return out


def device_cards(store: Store, settings: Settings, now: float | None = None) -> list[ServiceCard]:
    """Devices on your network, in the same shape as the services (kind is the device kind)."""
    now = now or time.time()
    latest = {s["role"]: s for s in store.latest_samples() if s["role"].startswith("device:")}
    active = {i.scope.split(":", 1)[1]: i for i in store.active_incidents() if i.scope.startswith("device:")}
    cards = []
    for dv in settings.devices:
        sample = latest.get(f"device:{dv.name}")
        inc = active.get(dv.name)
        if inc:
            cards.append(ServiceCard(dv.name, dv.kind, dv.endpoint, "down", "bad", None,
                                     fmt_duration(now - inc.opened), inc.evidence[0] if inc.evidence else ""))
        elif sample and sample["sent"] and now - sample["ts"] < 600:
            ok = sample["received"] > 0
            cards.append(ServiceCard(dv.name, dv.kind, dv.endpoint, "up" if ok else "down", "ok" if ok else "warn",
                                     sample["rtt_median"]))
        else:
            cards.append(ServiceCard(dv.name, dv.kind, dv.endpoint, "no_data", "muted", None))
    return cards


@dataclass
class RecentIncident:
    code: str
    group: str
    scope: str        # internet | tunnel | service
    name: str         # tunnel or service name ("" for the internet)
    opened: float     # of the latest occurrence
    duration: str
    ongoing: bool
    count: int = 1    # identical incidents (same place, same cause) folded into this row
    drops: int = 0    # for an intermittent one: how many times it dropped and came back


def recent_incidents(store: Store, now: float | None = None, limit: int = 6, days: int = 30) -> list[RecentIncident]:
    """Latest incidents of any kind, newest first. Repeats of the same thing in the same place
    (a tunnel that drops at every rekey) fold into one row with a count, so they don't bury the rest."""
    now = now or time.time()
    out: list[RecentIncident] = []
    seen: dict[tuple, RecentIncident] = {}
    for i in reversed(store.incidents_between(now - days * 86400, now, scope=None)):
        key = (i.scope, i.code, bool((i.details or {}).get("intermittent")))   # steady and intermittent apart
        if key in seen:
            seen[key].count += 1
            continue
        if len(out) == limit:
            continue
        kind, _, name = i.scope.partition(":")
        if kind == "route":   # route:internet, route:tunnel:<name>: named after what it slowed down
            name = "" if name == "internet" else name.partition(":")[2]
        row = RecentIncident(i.code, charts.GROUP.get(i.code, "other"), kind, name, i.opened,
                             fmt_duration(i.duration(now)), i.closed is None)
        if (i.details or {}).get("intermittent") and kind == "internet":
            row.drops = store.drops(i.opened, i.closed or now)
        seen[key] = row
        out.append(row)
    return out


def isp_status(store: Store, data_dir, job: dict | None = None, now: float | None = None) -> dict:
    """Main ISP vs the one in use, and the state of the ASN dataset (settings page)."""
    from .. import asn
    from ..failover import Provider, provider_of
    now = now or time.time()
    primary = Provider.from_dict(store.get_setting("primary_isp"))
    current = provider_of(store.network_at(now) or {})
    path = asn.db_path(data_dir) if data_dir is not None else None
    have = bool(path and path.exists())
    return {"primary": primary, "current": current,
            "on_backup": bool(primary and current and not current.same_as(primary)),
            "asn_installed": have, "asn_date": path.stat().st_mtime if have else None,
            "asn_running": bool(job and job.get("running")), "asn_error": (job or {}).get("error"),
            "asn_available": data_dir is not None}


def call_summary(store: Store, settings: Settings, start: float, end: float) -> dict | None:
    """Estimated call quality per window over [start, end]: against your calls destination when
    one is set (and answering), otherwise against the internet destinations."""
    rows = store.samples_between(start, end, role="voip") if settings.voip_target else []
    source = "voip" if any(r["received"] for r in rows) else "anchors"
    if source == "anchors":
        rows = store.samples_between(start, end, role="anchor")
    series, fit, worst = [], 0, None
    marks = mos_mod.quality_series(rows)
    for ts, q in marks:
        series.append((ts, q.mos))
        fit += q.fit
        if worst is None or q.mos < worst[1]:
            worst = (ts, q.mos)
    if not series:
        return None
    last = marks[-1][1]
    return {"now": last, "series": series, "fit_pct": round(100 * fit / len(series), 1),
            "worst": worst, "source": source, "target": settings.voip_target}


def speed_status(store: Store, settings: Settings, now: float | None = None) -> dict:
    """Everything the speed test card shows: state, budget, last results, next run."""
    from .. import speedtest as sp
    now = now or time.time()
    cfg = {**sp.DEFAULTS, **(settings.speedtest or {})}
    on = bool(cfg["enabled"] and cfg["accepted"])
    cfg["engine"] = sp.engine_of(cfg)
    month = store.speedtests_between(sp.month_start(now), now)
    history = list(reversed(store.speedtests_between(now - 90 * 86400, now)))[:6]
    nxt = sp.next_run(cfg, now) if on else None
    used = sum(int(r.get("bytes_used") or 0) for r in month)
    contract_down = float(settings.link.get("down_mbps") or 0)
    contract_up = float(settings.link.get("up_mbps") or 0)
    command = getattr(settings, "speed_command", None)
    per_test = sp.per_test_bytes(cfg, command is not None)
    engines = sp.engines(cfg, command is not None) + (1 if command else 0)
    # what one test really uses: the cap, or less if the plan can't move that much in the test time
    expected = per_test
    if contract_down:   # every engine (Cloudflare, M-Lab, each iperf3 server) moves up to that
        one = (contract_down * sp.DOWN_SECONDS + (contract_up or contract_down) * sp.UP_SECONDS) * 1e6 / 8
        expected = min(per_test, int(one * engines)) if per_test else int(one)   # only the command: uncapped
    blocked = store.get_setting("_speed_blocked")
    if blocked and now - blocked.get("ts", 0) > 3600:
        blocked = None
    requested = store.get_setting("_speed_request") or 0
    pending = bool(requested and now - requested < 120 and not any(r["ts"] >= requested for r in month))
    return {"cfg": cfg, "on": on, "last": history[0] if history else None, "history": history,
            "used": used, "budget": cfg["budget_gb"] * 1e9, "per_test": per_test, "expected": expected,
            # about 15 s for Cloudflare, then as much for M-Lab and each iperf3 server, one after the other;
            # a command takes as long as it takes (Ookla's CLI about 25 s)
            "seconds": 15 * engines + (10 if command else 0), "command": command, "best": sp.best(history[0]) if history else None,
            "next": nxt, "contract_down": contract_down, "contract_up": contract_up,
            "blocked": blocked, "pending": pending, "weekdays": sp.WEEKDAYS,
            "servers_text": "\n".join(sp.label(x) + ("" if x.get("where", "auto") == "auto" else f" {x['where']}")
                                      for x in cfg.get("servers") or []),
            "max_servers": sp.MAX_SERVERS, "iperf": sp.iperf_available(),
            "push": bool(store.get_setting("_speed_push_token")),
            "peak": sp.peak_vs_night(history, now),
            "engine": cfg["engine"] if command or cfg["engine"] != "command" else "cloudflare",
            "short": sp.budget_short(cfg, contract_down, contract_up) if on else None,
            "where": sp.locate(history[0], contract_down) if history else None}


@dataclass
class Conn:
    """A service or a tunnel, as one row of a fixed-size panel."""
    kind: str          # service | tunnel
    name: str
    sub: str           # tunnel type, or ""
    ms: float | None
    state: str         # services: up | down | no_data; tunnels: up | down | no_data | unstable
    since: str
    st: str            # good | bad | none | warn (a tunnel that is up but keeps dropping)


BOARD_POINTS, BOARD_CONNS, BOARD_RECENT = 6, 5, 5


def board(d: Dashboard, now: float | None = None) -> dict:
    """What each fixed-size panel of the TV board shows; nothing can push the 24 h timeline out.
    Long lists rotate on every refresh; whatever is failing is pinned and also named in the header."""
    tick = int((now or time.time()) // 30)
    conns = [Conn("service", c.name, "", c.ms, c.state, c.since,
                  "good" if c.state == "up" else "bad" if c.state == "down" else "none") for c in d.services]
    conns += [Conn("device", c.name, c.kind, c.ms, c.state, c.since,
                   "good" if c.state == "up" else "bad" if c.state == "down" else "none") for c in d.devices]
    conns += [Conn("tunnel", c.name, c.type, None, "unstable", c.unstable_since, "warn")   # up, but dropping (#99)
              if c.unstable and c.state == "up" else
              Conn("tunnel", c.name, c.type, None, c.state, c.since,
                   "good" if c.state == "up" else "bad" if c.state == "down" else "none") for c in d.tunnels]
    points, p_hidden, p_rot = fit(d.points, BOARD_POINTS, state=lambda p: "good" if p.status == "ok" else "bad", tick=tick)
    shown, c_hidden, c_rot = fit(conns, BOARD_CONNS, state=lambda c: c.st, tick=tick)
    route = board_route(d)
    return {"points": points, "points_hidden": p_hidden, "points_rot": p_rot,
            "conns": shown, "conns_hidden": c_hidden, "conns_rot": c_rot,
            "alarms": [c for c in conns if c.st == "bad"], "conns_all": conns,
            "points_alarm": any(p.status == "bad" for p in d.points),
            "recent": d.recent[:BOARD_RECENT], "route": route,
            # on top only when nothing worse is going on; during an outage it waits in the events card
            "route_top": route if d.code == "ok" and not any(c.st == "bad" for c in conns) else None}


def board_route(d: Dashboard) -> dict | None:
    """The wall screen names a path change only while it is still making things worse: one line, the
    headline and how much, never the diagram."""
    return (d.routes or {}).get("alert")


def phone_extras(store: Store, d: Dashboard, now: float | None = None) -> dict:
    """What the phone view adds to the dashboard data for whoever has to fix it: the ISP's ASN and the
    gateway as text, each destination's ping next to its TCP handshake, a public IP that isn't the one
    paid for, and what's affected grouped by kind (the failing ones by name, the rest as a count)."""
    now = now or time.time()
    net = store.network_at(now) or {}
    pub = next((i for i in store.active_incidents() if i.scope == "public_ip"), None)
    groups: dict[str, dict] = {}
    for c in board(d, now)["conns_all"]:
        grp = groups.setdefault(c.kind, {"bad": [], "warn": [], "ok": 0})
        if c.st in ("bad", "warn"):
            grp[c.st].append(c.name)
        else:
            grp["ok"] += 1
    by_kind = {p.kind: p for p in d.points}
    return {"asn": net.get("isp_asn") or "", "gateway": net.get("gateway") or "",
            "spark": {"home": by_kind.get("home"), "isp": by_kind.get("isp")},
            "dests": [p for p in d.points if p.kind == "internet"],
            "pubip": {"since": pub.opened, **(pub.details or {})} if pub else None,
            "impact": {k: groups[k] for k in ("service", "tunnel", "device") if k in groups},
            "recent": d.recent[:3]}


# ------------------------------------------------------------------ the chart, enlarged, with zoom

# Quick ranges ("the last …"), and how many columns each one gets. Up to 90 minutes a column is one
# 30 s window: exact values. Any other stretch is a from/to range (picked, or dragged on the chart).
SPANS = {"15m": (900, 30), "1h": (3600, 120), "3h": (3 * 3600, 180), "6h": (6 * 3600, 144),
         "12h": (12 * 3600, 144), "24h": (86400, 144), "2d": (2 * 86400, 144), "7d": (7 * 86400, 168),
         "30d": (30 * 86400, 180)}
SPAN_ORDER = list(SPANS)
MIN_RANGE = 300                 # five minutes: ten windows
MAX_RANGE = 35 * 86400          # what's kept of the per-target samples
WHO_ROLES = {"home": "home", "isp": "isp", "anchor": "internet", "voip": "voip"}


@dataclass
class ChartView:
    span: str | None            # the quick range, or None for a from/to range
    k: int                      # quick ranges: how many spans back from now (0 is the latest)
    start: float
    end: float
    timeline: charts.Timeline | None
    zoom_in: list[dict | None]  # per column: the params of the closer view centred on it
    nav: dict                   # older / newer / zoom_in / zoom_out params (None when not possible)
    rows: list[charts.Bucket]   # the table: every column with data
    spans: list[str]            # the quick ranges offered
    who: str | None = None      # one destination (its address, or "dns"), or None for the internet as a whole
    who_kind: str | None = None  # home | isp | internet | voip | dns
    first: float | None = None  # first measured window (the range picker's bounds)
    now: float = 0.0
    custom: bool = False        # a from/to range rather than "the last …"


def parse_when(value) -> float | None:
    """A from/to value: epoch seconds (links, the drag script) or a datetime-local field (the form)."""
    if value in (None, ""):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        pass
    else:   # nan, inf and dates no clock can show are no date at all
        return v if math.isfinite(v) and 0 <= v < 4e9 else None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(str(value), fmt))
        except (ValueError, OverflowError):
            continue
    return None


def route_marks(store: Store, start: float, end: float, lang: str) -> list[tuple[float, str, str]]:
    """Path changes that made something worse, for the chart: (ts, kind, one line saying what changed).
    The rest (load balancing, a change nobody would notice) stay off it (#102)."""
    from ..routes import change_line, has_effect
    return [(e["ts"], e["kind"], change_line(e["data"], lang))
            for e in store.route_events_between(start, end, kinds=("changed", "restored")) if has_effect(e["data"])]


BAD_CASES = ("worse", "loss", "cut", "unstable")


ROUTE_BACK_FOLD_S = 6 * 3600.0   # a bad path change that ended longer ago than this folds


def route_cards(store: Store, settings: Settings, now: float | None = None, lang: str | None = None) -> dict | None:
    """The path changes of the last week as event cards (#97): the ones that made something worse first, with
    their latency around the change; the ones that didn't, folded."""
    from ..routes import cards, targets
    now = now or time.time()
    lang = lang or settings.lang
    tg = targets(settings.anchors, settings.tunnels, settings.services)
    cs = cards(store, tg, lang, now=now, overlays={x.name: x.overlay for x in settings.tunnels})
    if not cs:
        return None
    # a change that made things worse but is long over (back on the usual path hours ago) no longer earns a
    # card with its chart: it folds into the list of the others, saying when it came back
    for c in cs:
        if not c["quiet"] and c["state"] == "back" and c["until"] and now - c["until"] > ROUTE_BACK_FOLD_S:
            c["quiet"], c["back_ago"] = True, fmt_duration(now - c["until"])
    loud = [c for c in cs if not c["quiet"]][:3]
    for c in loud:
        start, end = c["window"]
        top = max((v for pts in c["series"].values() for _, v in pts), default=0.0)
        ymax = charts._nice_max(top, 10)
        c["plots"] = [(k, charts.plot(pts, start, end, unit="ms", ymax=ymax)) for k, pts in c["series"].items()]
        c["plots"] = [(k, pl) for k, pl in c["plots"] if not pl.empty]
        c["ticks"] = next((pl.ticks for _, pl in c["plots"]), [])
        c["mark_x"] = round(1000 * (c["mark"] - start) / max(1.0, end - start), 1)
        c["xticks"] = charts.xticks(start, end)
        c["for"] = fmt_duration(now - c["since"])
        c["until_ago"] = fmt_duration(now - c["until"]) if c["until"] else ""
    alert = next((c for c in loud if c["state"] == "ongoing" and c["case"] in BAD_CASES), None)
    return {"loud": loud, "quiet": [c for c in cs if c["quiet"]][:10], "alert": alert, "n": len(cs)}


def chart_view(store: Store, settings: Settings, span: str = "24h", k: int = 0,
               now: float | None = None, spans: list[str] | None = None, who: str | None = None,
               frm: float | None = None, to: float | None = None, lang: str | None = None) -> ChartView:
    """Any stretch of the 24-hour chart, at any zoom, for the internet as a whole or one destination.

    Two kinds of view, both plain links (the page works with no JavaScript; dragging is a bonus):
    - "the last …" (`span`, `k`): a grid counted back from the last window, end = now - k * span,
      which the static demo can render as files;
    - a from/to range: anything you pick or drag, from five minutes to 35 days."""
    spans = spans or SPAN_ORDER
    lang = lang or settings.lang
    last = store.last_window()
    now = last[0] if last else (now or time.time())
    first = store.first_and_last_window()[0]
    custom = frm is not None and to is not None
    if custom:
        start, end = sorted((float(frm), float(to)))
        end = min(end, now)
        start = max(start, end - MAX_RANGE)
        if end - start < MIN_RANGE:
            mid = (start + end) / 2
            start, end = mid - MIN_RANGE / 2, mid + MIN_RANGE / 2
            if end > now:
                start, end = now - MIN_RANGE, now
        seconds = end - start
        n = int(min(180, max(10, seconds // 30)))
        span, k = None, 0
    else:
        span = span if span in spans else "24h" if "24h" in spans else spans[0]
        seconds, n = SPANS[span]
        k = max(0, int(k))
        if first:   # no further back than the first window (a huge k drew the year -273 million)
            k = min(k, int((now - first) // seconds) + 1)
        end = now - k * seconds
        start = end - seconds

    # whose line: the internet destinations together, or one of them (or every DNS server)
    who_kind = None
    if who == "dns":
        who_kind = "dns"
    elif who:
        role = next((s["role"] for s in store.latest_samples() if s["target"] == who and s["role"] in WHO_ROLES), None)
        who, who_kind = (who, WHO_ROLES[role]) if role else (None, None)

    def samples(a: float, b: float) -> list[dict]:
        if who == "dns":
            return store.samples_between(a, b, role="dns")
        if who:
            return [r for r in store.samples_between(a, b) if r["target"] == who and r["role"] in WHO_ROLES]
        return store.samples_between(a, b, role="anchor")

    windows = store.windows_between(start, end)
    tl = None
    if windows:
        series = _anchor_series(samples(start, end))
        backup = [(i.opened, i.closed or now) for i in store.incidents_between(start, end, scope="failover")]
        calls = call_summary(store, settings, start, end) if seconds <= 86400 and not who else None
        tl = charts.timeline(windows, series, start, end, n=n, backup=backup,
                             calls=calls["series"] if calls else None,
                             routes=route_marks(store, start, end, lang),
                             tcp=None if who else _tcp_series(store, start, end))

    extra = {"who": who} if who else {}
    mid = (start + end) / 2
    has_older = first is not None and start > first
    if custom:
        def rng(a: float, b: float) -> dict:
            return {"from": int(a), "to": int(b), **extra}
        nav = {"older": rng(start - seconds, start) if has_older else None,
               "newer": rng(end, end + seconds) if end < now - 1 else None,
               "zoom_in": rng(mid - seconds / 4, mid + seconds / 4) if seconds > MIN_RANGE else None,
               "zoom_out": rng(mid - seconds, mid + seconds) if seconds < MAX_RANGE else None}
        zoom_in = [rng((b.start + b.end) / 2 - seconds / 8, (b.start + b.end) / 2 + seconds / 8)
                   if seconds > MIN_RANGE and b.group != "none" else None for b in (tl.buckets if tl else [])]
    else:
        def at(level: str, ts: float) -> dict | None:
            """The quick-range view of `level` that contains `ts`, if it has data."""
            if level not in spans:
                return None
            size = SPANS[level][0]
            kk = max(0, int((now - ts) // size))
            if first is not None and now - kk * size <= first:
                return None
            return {"span": level, "k": kk, **extra}
        i = spans.index(span)
        closer = spans[i - 1] if i > 0 else None
        wider = spans[i + 1] if i + 1 < len(spans) else None
        nav = {"older": {"span": span, "k": k + 1, **extra} if has_older else None,
               "newer": {"span": span, "k": k - 1, **extra} if k > 0 else None,
               "zoom_in": at(closer, mid) if closer else None,
               "zoom_out": at(wider, mid) if wider else None}
        zoom_in = [at(closer, (b.start + b.end) / 2) if closer and b.group != "none" else None
                   for b in (tl.buckets if tl else [])]
    rows = [b for b in (tl.buckets if tl else []) if b.group != "none" or b.loss is not None]
    return ChartView(span, k, start, end, tl, zoom_in, nav, rows, spans, who, who_kind, first, now, custom)


def doctor_view(store: Store, lang: str, now: float | None = None) -> dict | None:
    """The latest `isitmyisp doctor` run, grouped by scope, with each check's text in ``lang``."""
    from ..doctor import from_dict, grade
    from ..texts import DOCTOR_NAME, DOCTOR_SCOPE, doctor_text
    run = store.last_doctor()
    now = now or time.time()
    requested = store.get_setting("_doctor_request") or 0
    if run is None:
        return {"run": None, "pending": requested > now - 600}
    names, scopes = DOCTOR_NAME.get(lang, DOCTOR_NAME["en"]), DOCTOR_SCOPE.get(lang, DOCTOR_SCOPE["en"])
    groups = []
    checks = from_dict(run)
    for scope in ("network", "probe"):
        rows = []
        for c in checks:
            if c.scope == scope:
                text, advice = doctor_text(c.key, c.params, lang)
                rows.append({"id": c.id, "name": names.get(c.id, c.id), "status": c.status, "text": text,
                             "advice": advice if c.status in ("warn", "bad") else ""})
        groups.append({"scope": scope, "title": scopes[scope], "rows": rows})
    counts = {s: sum(c.status == s for c in checks) for s in ("ok", "warn", "bad", "skip")}
    return {"run": run, "ts": run["ts"], "grade": grade(checks) if checks else run["grade"], "counts": counts, "groups": groups,
            "pending": requested > run["ts"] and requested > now - 600}


def board_doctor(store: Store, lang: str) -> dict | None:
    """The TV board's grade card: the latest doctor grade, how many checks are red and yellow, and the
    first problem by name (red before yellow). None until the doctor has run once."""
    doc = doctor_view(store, lang)
    if not doc["run"]:
        return None
    rows = [r for grp in doc["groups"] for r in grp["rows"]]
    first = next((r for r in rows if r["status"] == "bad"), None) or next((r for r in rows if r["status"] == "warn"), None)
    return {"grade": doc["grade"], "bad": doc["counts"]["bad"], "warn": doc["counts"]["warn"],
            "first": first["name"] if first else None}


def _device_row(rec: dict, lang: str) -> dict:
    from ..texts import VERDICT, devcheck_text
    text, advice = devcheck_text(rec, lang)
    p = rec.get("probe") or {}
    return {"id": rec.get("id"), "ts": rec["ts"], "device": rec.get("device", "?"), "code": rec["code"],
            "text": text, "advice": advice if rec["code"] != "fine" else "",
            "status": {"fine": "ok", "device_link": "bad", "device_path": "bad", "shared": "warn"}.get(rec["code"], "skip"),
            "lan": rec.get("lan") or {}, "inet": rec.get("inet") or {}, "why": rec.get("why") or [],
            "down": rec.get("down_mbps"), "up": rec.get("up_mbps"),
            "probe_n": p.get("windows", 0), "probe_bad_n": p.get("bad_windows", 0),
            "probe_bad": VERDICT.get(lang, VERDICT["en"]).get(p.get("bad"), p.get("bad")) if p.get("bad") else None}


def device_check_view(store: Store, lang: str, check_id: int = 0, now: float | None = None,
                      latest: bool = False) -> dict:
    """One device check (``check_id``, just run; the newest with ``latest``, for the demo) and the
    latest ones, with their texts in ``lang``."""
    now = now or time.time()
    recent = store.device_checks_between(now - 30 * 86400, now + 60, limit=10)
    current = store.device_check(check_id) if check_id else (recent[0] if latest and recent else None)
    return {"current": _device_row(current, lang) if current else None,
            "recent": [_device_row(r, lang) for r in recent if not current or r["id"] != current["id"]]}
