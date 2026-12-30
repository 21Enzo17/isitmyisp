"""The central panel's pages (`isitmyisp hub`): every site at a glance, one site in detail, and the
endpoint the sites' monitors report to. Login, users, alerts and themes are the monitor's own."""

from __future__ import annotations

import time
import unicodedata
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlparse

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.local import LocalProxy

from .. import alerts as alerts_mod
from .. import hubdetail, hubpush
from .. import settings as settings_mod
from ..hub import OFFLINE, SILENT, SILENT_AFTER, ReportError, Site, SiteError, Sites
from ..report import fmt_duration, is_cut
from ..store import Incident, Store
from ..texts import ADVICE_THERE, VERDICT_THERE, said_there
from . import auth, charts
from .strings import S
from .views import CAUSE_CLASS, IncidentRow, remote_summary_for

# what a central panel serves; everything else in the app is about measuring from this machine
ENDPOINTS = {"static", "healthz", "favicon", "theme", "login", "logout", "setup", "invite", "dashboard", "settings_page",
             "settings_alerts", "settings_access", "settings_password", "users_invite", "users_update"}
TABS = ("alerts", "access")
HISTORY_DAYS = 30
SEARCH_FROM = 9             # fewer sites than this fit on a screen: no search box
STRINGS = {lang: {**t, "verdict": {**t["verdict"], **VERDICT_THERE[lang]}, "advice": {**t["advice"], **ADVICE_THERE[lang]},
                  **{k: {code: said_there(line, lang) for code, line in t[k].items()} for k in ("ruled", "not_ruled")}}
           for lang, t in S.items()}
ORDER = {"silent": 0, "problem": 1, "stale": 2, "late": 3, "waiting": 4, "closed": 5, "ok": 6}


@dataclass
class Row:
    site: Site
    state: str                       # a key of ORDER
    code: str = ""                   # the main incident's cause
    scope: str = ""                  # and where: internet, or the name of a service, tunnel, device
    group: str = "none"              # whose problem it is, as a colour; "down" when nobody can tell
    since: float | None = None
    more: int = 0                    # other incidents open there
    others: list = field(default_factory=list)
    cut: bool = False                # its internet doesn't work
    seen: dict | None = None         # somebody is on it: {"by", "at"}

    @property
    def kind(self) -> str:
        """The question a technician asks first, and what the list can be narrowed to: KINDS."""
        if self.state == "problem":
            return "cut" if self.cut else "check"
        return {"silent": "silent", "ok": "ok"}.get(self.state, "nodata")

    @property
    def live(self) -> bool:
        """Its figures are from now, not from before it went quiet."""
        return self.state in ("ok", "problem")

    @property
    def urgency(self) -> tuple:
        """Who to look at first: gone quiet, then without internet, then a tunnel or a device; what
        somebody is already on, after what nobody has seen."""
        trouble = self.state in ("silent", "problem")
        return (not trouble, bool(self.seen), ORDER[self.state], self.state == "problem" and not self.cut, self.since or 0)


KINDS = ("silent", "cut", "check", "nodata", "ok")


def _plain(s: str) -> str:
    """Lower case, no accents: "ríos" finds Rios and the other way round."""
    return "".join(c for c in unicodedata.normalize("NFD", s.casefold()) if not unicodedata.combining(c))


def matches(r: Row, q: str) -> bool:
    hay = _plain(" ".join((r.site.name, r.site.place, r.site.status.get("isp") or "", r.site.contact)))
    return all(word in hay for word in _plain(q).split())


def scope_name(scope: str, t: dict) -> str:
    bare = scope.removeprefix("route:").removeprefix("unstable:")
    if bare == SILENT:
        return t["hub_monitor"]
    return t["scope_internet"] if bare in ("internet", "failover", "public_ip") else bare.split(":", 1)[-1]


def row(site: Site, active: list[Incident], t: dict, now: float) -> Row:
    """What to say about a site, from the most to the least important thing about it."""
    quiet = next((i for i in active if i.scope == SILENT), None)
    if quiet:
        return Row(site, "silent", SILENT, group="down", since=quiet.opened, seen=site.seen_by(active))
    if site.last_seen is None:
        return Row(site, "waiting", since=site.created)
    if now - site.last_seen > SILENT_AFTER:        # quiet, and not an incident: closed, or it's all of them
        return Row(site, "closed" if site.closed_now(now) else "late", since=site.last_seen)
    # its internet first, then whatever started first
    active = sorted(active, key=lambda i: (i.scope != "internet", i.opened))
    if active:
        i = active[0]
        return Row(site, "problem", i.code, scope_name(i.scope, t), charts.GROUP.get(i.code, "other"), i.opened,
                   len(active) - 1, [(scope_name(o.scope, t), o.code) for o in active[1:]],
                   cut=i.scope == "internet" and is_cut(i.code), seen=site.seen_by(active))
    if site.status.get("stale"):
        return Row(site, "stale", since=None)
    return Row(site, "ok", group="good")


def history(sites: Sites, site_id: int, t: dict, lang: str, now: float) -> list[IncidentRow]:
    out = []
    for i in sites.incidents(site_id, now - HISTORY_DAYS * 86400):
        during = (i.details or {}).get("during")
        summary = remote_summary_for(i, lang)
        if i.scope == SILENT and i.closed is not None:
            summary = (t["hub_during_reboot"] if during == "reboot" else
                       t["hub_during"].format(what=t["verdict"].get(during, during)) if during else t["hub_during_unknown"])
        out.append(IncidentRow(i.id, i.details if (i.details or {}).get("ruled_out") else None, scope_name(i.scope, t), i.code, CAUSE_CLASS.get(i.code, "muted"), i.opened,
                               i.closed, fmt_duration(i.duration(now)), i.evidence, 0, summary, [], first=i.opened))
    return out


def register(app: Flask, store: Store, csrf, limiter) -> Sites:
    sites = Sites(store)

    def base_url() -> str:
        """The address the sites reach this panel at: the one in Settings, or the one in the browser."""
        return (alerts_mod.load(store).get("public_url") or request.host_url).rstrip("/")

    def _code(token: str) -> dict:
        """The connection code to paste in the site's monitor, and what's wrong with its address, if anything."""
        code, problem = f"{base_url()}#{token}", None
        host = urlparse(base_url()).hostname or ""
        if auth.is_loopback(host):
            problem = "local"
        else:
            try:
                hubpush.parse_code(code)
            except hubpush.HubError:
                problem = "plain"
        return {"code": code, "problem": problem}

    def _site(site_id: int) -> Site:
        site = sites.get(site_id)
        if site is None:
            abort(404)
        return site

    def _guard() -> None:
        if g.readonly:
            abort(403)

    def page():
        now = time.time()
        active = sites.active()
        rows = [row(s, active.get(s.id, []), g.t, now) for s in sites.all()]
        rows.sort(key=lambda r: r.urgency)               # stable: by name when nothing tells them apart
        count = {k: sum(r.kind == k for r in rows) for k in KINDS}
        q, show = request.args.get("q", "")[:60].strip(), request.args.get("show", "")
        shown = [r for r in rows if (show not in KINDS or r.kind == show) and matches(r, q)]
        return render_template("hub.html", active="sites", rows=rows, shown=shown, count=count, q=q,
                               show=show if show in KINDS else "", offline=sites.offline(), OFFLINE=OFFLINE,
                               muted=not alerts_mod.any_channel(alerts_mod.load(store)), SEARCH_FROM=SEARCH_FROM,
                               seen=sum(r.seen is not None for r in rows),
                               unsure=sum(r.state in ("stale", "late") for r in rows),
                               waiting=sum(r.state == "waiting" for r in rows))
    app.config["HUB_PAGE"] = page

    def _detail(site: Site, error: str | None = None, status: int = 200, code: dict | None = None):
        now = time.time()
        return render_template("hub_site.html", active="sites", site=site, error=error, code=code,
                               r=row(site, sites.active().get(site.id, []), g.t, now), days=HISTORY_DAYS,
                               full=view_state(sites, site),
                               rows=history(sites, site.id, g.t, g.lang, now)), status

    @app.get("/sites/new")
    def hub_new():
        _guard()
        return render_template("hub_new.html", active="sites", name="", place="")

    @app.post("/sites/new")
    def hub_add():
        _guard()
        name, place = request.form.get("name", ""), request.form.get("place", "")
        try:
            site_id, token = sites.add(name, place)
        except SiteError as exc:
            return render_template("hub_new.html", active="sites", error=str(exc), name=name, place=place), 400
        return _detail(_site(site_id), code=_code(token))     # not a redirect: the key is shown this once

    @app.get("/sites/<int:site_id>")
    def hub_site(site_id: int):
        return _detail(_site(site_id))

    @app.post("/sites/<int:site_id>")
    def hub_site_update(site_id: int):
        _guard()
        site, action = _site(site_id), request.form.get("action")
        if action == "key":
            return _detail(site, code=_code(sites.new_key(site_id)))
        if action == "delete":
            sites.delete(site_id)
            flash(g.t["hub_deleted"].format(name=site.label))
            return redirect(url_for("dashboard"))
        if action in ("seen", "unseen"):
            sites.set_seen(site_id, (g.user.username or "?") if action == "seen" else None)
            return redirect(url_for("hub_site", site_id=site_id))
        if action not in ("rename", "contact"):
            abort(400)
        try:
            if action == "contact":
                sites.set_contact(site_id, *(request.form.get(k, "") for k in ("contact", "phone", "notes")))
            else:
                sites.rename(site_id, request.form.get("name", ""), request.form.get("place", ""))
        except SiteError as exc:
            return _detail(site, str(exc), 400)
        flash(g.t["saved"])
        return redirect(url_for("hub_site", site_id=site_id))

    @app.post("/settings/language")
    def hub_language():
        _guard()
        try:
            settings_mod.save(store, {"lang": request.form.get("lang")})
        except settings_mod.SettingsError:
            abort(400)
        flash(g.t["saved"])
        return redirect(url_for("settings_page", tab="alerts") + "#lang")

    @app.post(hubpush.PATH)
    @csrf.exempt
    @limiter.limit("30 per minute", key_func=lambda: f"site:{g.hub_site.id}")   # behind a proxy, all share one IP
    def hub_report():
        try:
            have = sites.record(g.hub_site.id, request.get_json(force=True, silent=True))
        except ReportError as exc:
            return {"error": str(exc)}, 400
        return {"ok": True, "site": g.hub_site.label, **({"detail": have} if have else {})}

    @app.post(hubdetail.PATH)
    @csrf.exempt
    @limiter.limit("300 per minute", key_func=lambda: f"detail:{g.hub_site.id}")   # a site catching up sends many
    def hub_detail():
        try:
            return {"ok": True, "detail": sites.add_detail(g.hub_site.id, request.get_data())}
        except hubdetail.DetailError as exc:
            return {"error": str(exc)}, 400

    def gate() -> Response | None | bool:
        """Runs first in the app's gate. False: not this panel's business, go on with the login."""
        endpoint = request.endpoint
        if app.config["DEMO"] and request.method not in ("GET", "HEAD"):
            abort(403)
        if endpoint in ("hub_report", "hub_detail"):       # a monitor: its own key, never a session
            g.hub_site = sites.by_token(request.headers.get("Authorization"))
            return None if g.hub_site else Response("authentication required\n", 401,
                                                    {"WWW-Authenticate": 'Bearer realm="isitmyisp"'})
        if endpoint and endpoint not in ENDPOINTS and not endpoint.startswith("hub_"):
            abort(404)
        return False
    app.config["HUB_GATE"] = gate
    app.config["HUB_SITES"] = sites
    return sites


# ------------------------------------------------------------------ one site's own dashboard, in here

VIEW_ENDPOINTS = {"dashboard", "chart", "incidents", "tunnels", "report", "report_pdf", "fold", "theme"}
VIEW_NAV = ("dashboard", "incidents", "tunnels")
VIEW_SPANS = ["15m", "1h", "3h", "6h", "12h", "24h", "2d", "7d"]       # as far back as the panel keeps the measurements
CATCHING_UP = 15 * 60       # measurements this much older than the last report are still on their way
GONE = ("silent", "closed", "late")
_ENV = "isitmyisp.view"
_store: ContextVar[Store] = ContextVar("site_store")
site_store = LocalProxy(_store)        # what the view app takes for its database: that of the site being looked at


def _there(v, lang: str):
    """Every text of the monitor, said about somebody else's network."""
    if isinstance(v, str):
        return said_there(v, lang)
    if isinstance(v, dict):
        return {k: _there(x, lang) for k, x in v.items()}
    return type(v)(_there(x, lang) for x in v) if isinstance(v, (list, tuple)) else v


VIEW_STRINGS = {lang: {**_there(S[lang], lang), "what_to_do": S[lang]["hub_known"], **{k: STRINGS[lang][k] for k in ("verdict", "advice", "ruled", "not_ruled")}}
                for lang in S}


def view_state(sites: Sites, site: Site) -> dict | None:
    """Whether the panel can show the site's own dashboard: {"state": ready | coming | summary | old, "until"}.
    None before the first report."""
    if site.last_seen is None:
        return None
    if site.status.get("detail") is None:
        return {"state": "old"}
    if not site.status["detail"]:
        return {"state": "summary"}
    have = sites.details.have(site.id)
    until = have["until"]
    # behind, and not because the site itself stopped: it's still sending what the panel lacks
    coming = not until or not have["docs"] or (not site.status.get("stale") and site.last_seen - until > CATCHING_UP)
    return {"state": "coming" if coming else "ready", "until": until}


def view_gate() -> None:
    """The view app's gate. Everything about the person was settled by the panel, which passes it along."""
    g.view = view = request.environ[_ENV]
    g.lang, g.t = view["lang"], VIEW_STRINGS[view["lang"]]
    if view["row"].state in GONE:                     # not "is the monitor running?": nothing gets here at all
        g.t = {**g.t, "verdict_sub": {**g.t["verdict_sub"], "stale": ""}, "advice": {**g.t["advice"], "stale": g.t["advice"][SILENT]}}
    g.user, g.readonly = view["user"], True
    if request.endpoint and (request.endpoint not in VIEW_ENDPOINTS or request.method not in ("GET", "HEAD")):
        abort(404)


def register_view(app: Flask, view: Flask) -> None:
    sites: Sites = app.config["HUB_SITES"]
    own_url_for = view.url_for

    def view_url_for(endpoint: str, **values) -> str:
        """Pages of the site stay under its address; the stylesheet and logging out are the panel's."""
        outside = g.view["urls"].get(endpoint)
        if outside is None:
            return own_url_for(endpoint, **values)
        if endpoint == "static":
            v = values.get("v")
            return outside + values["filename"] + (f"?v={v}" if v else "")
        return outside
    view.jinja_env.globals["url_for"] = view_url_for

    @view.context_processor
    def _panel():
        return {"csrf_token": lambda: g.view["csrf"], "view_nav": VIEW_NAV, "view_spans": VIEW_SPANS, "gone": g.view["row"].state in GONE}

    @view.errorhandler(500)
    def _unreadable(_exc):
        """What a site sends may still be something the pages can't draw: that's no reason to look broken."""
        return render_template("message.html", message=g.t["view_unreadable"], back=True), 500

    @app.get("/sites/<int:site_id>/panel/", defaults={"page": ""})
    @app.get("/sites/<int:site_id>/panel/<path:page>")
    def hub_panel(site_id: int, page: str):
        from flask_wtf.csrf import generate_csrf
        site = sites.get(site_id)
        if site is None:
            abort(404)
        if (view_state(sites, site) or {}).get("state") != "ready":
            return redirect(url_for("hub_site", site_id=site_id))
        own = url_for("hub_site", site_id=site_id)
        user = g.user._get_current_object() if isinstance(g.user, LocalProxy) else g.user
        env = {**request.environ, "SCRIPT_NAME": f"{own}/panel", "PATH_INFO": f"/{page}", _ENV: {
            "site": site, "row": row(site, sites.active().get(site_id, []), g.t, time.time()), "lang": g.lang, "user": user,
            "csrf": generate_csrf() if user.source == "local" else "",
            "urls": {"static": url_for("static", filename=""), "logout": url_for("logout"), "home": url_for("dashboard"),
                     "site": own}}}
        env.pop("werkzeug.request", None)
        with sites.details.open(site_id) as store:
            token = _store.set(store)
            try:
                return Response.from_app(view.wsgi_app, env, buffered=True)
            finally:
                _store.reset(token)
