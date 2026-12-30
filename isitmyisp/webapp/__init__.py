"""Web UI: dashboard, incidents, tunnels, reports and settings, behind real authentication.

Flask + Flask-Login (sessions) + Flask-WTF (CSRF) + argon2-cffi (password hashes) +
Flask-Limiter (login rate limit), served by Waitress. No JavaScript: plain HTML forms.
"""

from __future__ import annotations

import hmac
import mimetypes
import re
import secrets
import threading
import time
from datetime import timedelta

mimetypes.add_type("font/woff2", ".woff2")  # slim images ship without it
mimetypes.add_type("application/manifest+json", ".webmanifest")
from pathlib import Path
from urllib.parse import urlencode, urlparse

from flask import (Flask, Response, abort, flash, g, make_response, redirect, render_template, request,
                   send_from_directory, session, url_for)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager, current_user, login_user, logout_user
from flask_wtf.csrf import CSRFError, CSRFProtect

from .. import __version__
from .. import settings as settings_mod
from ..report import R as REPORT_STRINGS, build_report
from ..store import Store
from ..timeutil import parse_when
from .. import hubdetail, hubpush
from . import auth, charts, views
from . import hub as hub_pages
from ..api import metrics_text, status_json
from .strings import S

PUBLIC_ENDPOINTS = {"static", "healthz", "favicon", "tv", "tv_screen"}   # both check their own credentials
DEVICE_MAX_BYTES = 64 * 1024 * 1024   # one download or upload of "Check from this device"


class _Request(Flask.request_class):
    """The 64 KB body limit, except for the upload of "Check from this device". Decided by the
    matched endpoint, so it already holds when CSRF reads the form, before the view runs."""

    @property
    def max_content_length(self) -> int | None:
        if self.endpoint == "hub_detail":
            return hubdetail.MAX_BODY + (1 << 16)
        if self.endpoint == "device_check_up":
            # with some slack: under waitress (wsgi.input_terminated) a body exactly at the limit is refused
            return DEVICE_MAX_BYTES + (1 << 16)
        return super().max_content_length
AUTH_ENDPOINTS = {"login", "setup", "invite", "theme"}
VIEWER_WRITES = {"logout", "settings_password",   # the only POSTs a read-only user may make
                 "device_check_up", "device_check_result"}   # "it fails for me" is anyone's question
INVITE_TTL = 48 * 3600


def safe_next(nxt: str | None) -> str | None:
    """A ?next= that stays on this site, or None. Browsers drop tabs and newlines from a URL, so
    "/\t/evil.com" would turn into "//evil.com": any control character or space makes it unsafe."""
    if not nxt or not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        return None
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in nxt):
        return None
    return nxt


ASN_JOB: dict = {"running": False, "error": None, "lock": threading.Lock()}


# Settings is four sub-pages: which tab holds each card, and which card each form posts to.
SETTINGS_TABS = ("monitoring", "connection", "alerts", "access")
CARD_TAB = {"general": "monitoring", "services": "monitoring", "devices": "monitoring", "tunnels": "monitoring",
            "plan": "connection", "isp": "connection", "speed": "connection", "link": "connection",
            "alerts": "alerts", "hours": "alerts", "monthly": "alerts",
            "access": "access", "users": "access", "password": "access", "tv": "access", "token": "access",
            "hub": "access"}
ENDPOINT_CARD = {"settings_general": "general", "tunnel_add": "tunnels", "tunnel_delete": "tunnels",
                 "service_add": "services", "service_delete": "services", "service_presets": "services",
                 "device_add": "devices", "device_delete": "devices", "settings_plan": "plan",
                 "isp_primary": "isp", "isp_asn_download": "isp", "settings_speedtest": "speed",
                 "speedtest_run": "speed", "settings_link": "link", "settings_alerts": "alerts",
                 "settings_hours": "hours", "settings_monthly": "monthly", "settings_access": "access",
                 "users_invite": "users", "users_update": "users", "settings_password": "password",
                 "settings_tv_pair": "tv", "settings_tv_unpair": "tv", "settings_tv": "tv",
                 "settings_metrics_token": "token", "settings_speed_push": "speed", "settings_hub": "hub"}


def create_app(store: Store, *, data_dir: Path | None = None, toml_path: str | None = None,
               bind: str = "127.0.0.1:8080", secure_cookies: bool = False, default_lang: str = "en",
               demo: bool = False, hub: bool = False, site_view: bool = False) -> Flask:
    """`hub` (only from `isitmyisp hub`): the central panel other monitors report to (webapp/hub.py).

    `site_view` (only from the central panel): one site's own dashboard, inside it. `store` stands for
    the database of the site being looked at; the panel has already decided who may look.

    `demo` (only from `isitmyisp demo`, never from data in the database): no login, everything
    read-only, every POST refused, and a banner on every page."""
    app = Flask(__name__)
    host = bind.rpartition(":")[0] or "127.0.0.1"
    app.config.update(
        SECRET_KEY=secrets.token_hex(32) if site_view else settings_mod.secret_key(store),   # a view keeps no session
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=secure_cookies,
        SESSION_COOKIE_NAME="isitmyisp_view" if site_view else "isitmyisp_session",
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SECURE=secure_cookies,
        PERMANENT_SESSION_LIFETIME=timedelta(days=14),
        WTF_CSRF_TIME_LIMIT=8 * 3600,
        MAX_CONTENT_LENGTH=64 * 1024,
        BIND=bind,
        DEMO=demo,
        HUB=hub,
        LOOPBACK=auth.is_loopback(host),
    )
    app.request_class = _Request
    csrf = CSRFProtect(app)
    limiter = Limiter(get_remote_address, app=app, storage_uri="memory://", default_limits=[])
    login_manager = LoginManager(app)
    login_manager.login_view = "login"
    login_manager.session_protection = "strong"

    @login_manager.user_loader
    def _load(uid: str):
        return auth.load_local_user(store, uid)

    def current_settings() -> settings_mod.Settings:
        return settings_mod.load(store, toml_path, data_dir, default_lang=default_lang)

    # ---------------------------------------------------------------- gate

    @app.before_request
    def gate():
        g.settings = current_settings()
        g.view = None
        if site_view:
            hub_pages.view_gate()
            return None
        lang = request.args.get("lang") or request.cookies.get("isitmyisp_lang")
        g.lang = lang if lang in S else g.settings.lang
        g.t = hub_pages.STRINGS[g.lang] if hub else S[g.lang]
        g.readonly = False
        g.user = None
        if request.method == "POST":  # defence in depth on top of the CSRF token
            origin = request.headers.get("Origin")
            if origin and origin != "null" and urlparse(origin).netloc != request.host:
                abort(403)
        endpoint = request.endpoint or ""
        if hub:
            decided = app.config["HUB_GATE"]()
            if decided is not False:
                return decided
        if endpoint in PUBLIC_ENDPOINTS:
            return None
        if app.config["DEMO"]:
            if request.method not in ("GET", "HEAD"):
                abort(403)
            g.user, g.readonly = auth.User("demo", "demo", "demo"), True
            return None
        if endpoint == "api_speedtest":   # another machine's result: its own token, never a session
            token = settings_mod.push_token(store)
            if token and auth.bearer_matches(request.headers.get("Authorization"), token):
                return None
            return Response("authentication required\n", 401, {"WWW-Authenticate": 'Bearer realm="isitmyisp"'})
        if endpoint == "metrics" and auth.bearer_matches(request.headers.get("Authorization"),
                                                          settings_mod.metrics_token(store)):
            return None
        mode = g.settings.auth_mode
        if mode == "none":
            if not app.config["LOOPBACK"]:
                return render_template("message.html", message=g.t["none_denied"]), 403
            g.user, g.readonly = auth.User("none", "local", "none"), True
            return None
        if mode == "proxy":
            g.user = auth.proxy_user(request.remote_addr, request.headers, g.settings.proxy_header,
                                     g.settings.trusted_proxies)
            if g.user is None:
                return render_template("message.html", message=g.t["proxy_denied"]), 403
            return None
        # local accounts
        if store.user_count() == 0:
            return None if endpoint == "setup" else redirect(url_for("setup"))
        if endpoint in AUTH_ENDPOINTS:
            return None
        if not current_user.is_authenticated:
            if endpoint in ("metrics", "api_status"):
                return Response("authentication required\n", 401, {"WWW-Authenticate": 'Bearer realm="isitmyisp"'})
            return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
        g.user = current_user
        if not current_user.is_admin:
            # Enforced here, for every route, not only where a route remembers to check.
            g.readonly = True
            if request.method not in ("GET", "HEAD") and endpoint not in VIEWER_WRITES:
                abort(403)
        return None

    @app.after_request
    def security_headers(resp: Response) -> Response:
        # Reports are standalone documents with an inline <style>; everything else uses /static.
        style = "'self' 'unsafe-inline'" if request.endpoint in ("report",) else "'self'"
        # two pages run a script, the enlarged chart's drag-to-zoom (/static/chart.js) and "Check from
        # this device" (/static/check.js), never inline; every other page allows none at all
        script = " script-src 'self';" if request.endpoint in ("chart", "device_check") else ""
        # "Check from this device" times HTTPS requests to the internet anchors from the browser
        if request.endpoint == "device_check":
            script += " connect-src 'self' https:;"
        resp.headers.setdefault("Content-Security-Policy",
                                f"default-src 'none';{script} style-src {style}; img-src 'self' data:; font-src 'self'; manifest-src 'self'; "
                                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        # URLs with a secret in them (TV, invitations) must not leak through the Referer header
        resp.headers["Referrer-Policy"] = "no-referrer" if request.endpoint in ("tv", "tv_screen", "invite") else "same-origin"
        if request.endpoint not in PUBLIC_ENDPOINTS:
            resp.headers["Cache-Control"] = "no-store"
        if request.args.get("lang") in S:  # remember the language picked in the UI
            resp.set_cookie("isitmyisp_lang", request.args["lang"], max_age=365 * 86400, samesite="Lax",
                            httponly=True, secure=secure_cookies)
        return resp

    @app.errorhandler(404)
    @app.errorhandler(405)
    def http_error(e):
        """A styled page with a way back, not Werkzeug's bare HTML. The API and /metrics keep plain answers."""
        if request.path.startswith("/api/") or request.path == "/metrics":
            return e
        t = g.get("t", S["en"])
        return render_template("message.html", message=t["err_404" if e.code == 404 else "err_405"],
                               back=True), e.code

    @app.errorhandler(CSRFError)
    def csrf_error(e):
        return render_template("message.html", message=str(e.description)), 400

    @app.template_filter("dt")
    def _dt_filter(ts):
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""

    @app.template_filter("tvdate")
    def _tvdate(ts):
        """'Wed 12 Nov' / 'mié 12 nov', for the TV board's clock."""
        from ..report import R
        rt = R.get(g.lang, R["en"])
        lt = time.localtime(ts)
        return f"{rt['days'][lt.tm_wday]} {lt.tm_mday} {rt['months'][lt.tm_mon - 1]}"

    def _when(ts) -> tuple[bool, str]:
        """(is today, 'HH:MM' today / 'Thu 19 Nov, 17:02' another day), the year only when it isn't this one."""
        lt, now = time.localtime(ts), time.localtime()
        hm = time.strftime("%H:%M", lt)
        if lt[:3] == now[:3]:
            return True, hm
        return False, f"{_tvdate(ts)}{f' {lt.tm_year}' if lt.tm_year != now.tm_year else ''}, {hm}"

    @app.template_filter("when")
    def _when_filter(ts):
        """A moment in a sentence, one way everywhere: the time if it's today, the day and time if not."""
        return _when(ts)[1] if ts else ""

    @app.template_filter("at")
    def _at_filter(ts):
        """'at 11:34' / 'a las 11:34' today, 'on Thu 19 Nov, 17:02' / 'el jue 19 nov, 17:02' another day."""
        if not ts:
            return ""
        today, text = _when(ts)
        return g.t["at_today" if today else "at_day"].format(when=text)

    @app.template_filter("since")
    def _since_filter(ts):
        """'since 11:34' / 'desde las 11:34' today, 'since Thu 19 Nov, 17:02' / 'desde el jue 19 nov, 17:02'."""
        if not ts:
            return ""
        today, text = _when(ts)
        return g.t["since_today" if today else "since_day"].format(when=text)

    @app.template_filter("minus")
    def _minus(html):
        """A KPI delta with a real minus sign ('−21.0 pp', not '-21.0 pp'); the delta macro prints %+ formats."""
        from markupsafe import Markup
        return Markup(str(html).replace("</svg>-", "</svg>\u2212"))

    @app.template_filter("ago")
    def _ago(ts):
        """'2 h ago' / 'hace 2 h', for the latest events."""
        from ..report import fmt_duration
        return g.t["ago_ev"].format(dur=fmt_duration(max(0, time.time() - ts))) if ts else ""

    @app.template_filter("dtlocal")
    def _dtlocal(ts):
        """For <input type="datetime-local">: local time, to the minute."""
        return time.strftime("%Y-%m-%dT%H:%M", time.localtime(ts)) if ts else ""

    @app.template_filter("dur")
    def _dur_filter(seconds):
        from ..report import fmt_duration
        return fmt_duration(seconds)

    @app.template_filter("tm")
    def _tm_filter(ts, step: float = 60):
        """A time of day; with seconds when the thing it labels is shorter than a minute."""
        return time.strftime("%H:%M:%S" if step < 60 else "%H:%M", time.localtime(ts)) if ts else ""

    @app.template_filter("ev")
    def _ev_filter(line):
        from ..report import localize_evidence
        from ..texts import said_there
        lang = g.get("lang", "en")
        line = localize_evidence(str(line), lang)
        return said_there(line, lang) if hub or site_view else line

    @app.template_filter("tel")
    def _tel_filter(phone):
        """A phone as a tel: link wants it: digits, and the + in front."""
        return "".join(c for c in str(phone) if c.isdigit() or c == "+")

    @app.template_filter("linktext")
    def _linktext_filter(link):
        from ..report import describe_link
        return describe_link(link)

    from ..mos import band_of
    app.jinja_env.globals["band_of"] = band_of
    from ..texts import speed_side, speed_where_text
    app.jinja_env.globals.update(speed_side=speed_side, speed_where_text=speed_where_text)

    @app.template_filter("size")
    def _size(n) -> str:
        n = float(n or 0)
        return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"

    @app.template_filter("errtext")
    def _errtext(msg) -> str:
        from .errtext import localize
        return localize(msg if msg is None else str(msg), g.get("lang", "en"))

    @app.template_filter("group")
    def _group(code: str) -> str:
        return charts.GROUP.get(code, "none")

    @app.template_filter("css")
    def _css_filter(code):
        return views.CAUSE_CLASS.get(code, "muted")

    @app.template_filter("cause")
    def _cause_filter(code):
        t = g.get("t", S["en"])
        if code in t["verdict"]:
            return t["verdict"][code]
        return REPORT_STRINGS.get(g.get("lang", "en"), REPORT_STRINGS["en"])["tun_cause"].get(code, code)

    # the stylesheet's URL carries a fingerprint of its content, so a new design is never stuck in a cache
    import hashlib
    css_v = hashlib.sha256((Path(__file__).parent / "static" / "style.css").read_bytes()).hexdigest()[:10]
    js_v = hashlib.sha256((Path(__file__).parent / "static" / "chart.js").read_bytes()).hexdigest()[:10]
    check_v = hashlib.sha256((Path(__file__).parent / "static" / "check.js").read_bytes()).hexdigest()[:10]

    @app.context_processor
    def inject():
        return {"t": g.get("t", S["en"]), "lang": g.get("lang", "en"), "user": g.get("user"),
                "readonly": g.get("readonly", False), "version": __version__, "demo": app.config["DEMO"],
                "demo_static": app.config.get("DEMO_STATIC"), "hub": hub, "view": g.get("view"),
                "auth_mode": g.settings.auth_mode if g.get("settings") else "local", "css_v": css_v, "js_v": js_v,
                "check_v": check_v,
                "theme": request.cookies.get("theme") if request.cookies.get("theme") in ("light", "dark") else None,
                "live": _live(), "lang_url": _lang_url}

    def _lang_url(code):
        """The language links keep the page's other query args (range, tab, id…): only ?lang changes."""
        args = {k: v for k, v in request.args.to_dict(flat=False).items() if k != "lang"}
        return "?" + urlencode({**args, "lang": code}, doseq=True)

    def _live():
        """The sidebar's "system running" note: when the last measurement window finished."""
        last = store.last_window()
        if not last:
            return None
        from ..api import is_stale
        return {"ts": last[0], "stale": is_stale(last, time.time()) and not app.config["DEMO"]}

    @app.get("/theme")
    def theme():
        """Light or dark, remembered in a cookie (no JavaScript); the system's choice until then."""
        to = request.args.get("to")
        resp = redirect(safe_next(request.args.get("next")) or url_for("dashboard"))
        if to in ("light", "dark"):
            resp.set_cookie("theme", to, max_age=365 * 86400, samesite="Lax", httponly=True)
        else:
            resp.delete_cookie("theme")
        return resp

    FOLDS = ("routes", "calls", "link", "month")

    @app.get("/fold")
    def fold():
        """A dashboard card kept open or folded, remembered in a cookie (no JavaScript)."""
        card, to = request.args.get("card"), request.args.get("to")
        resp = redirect(safe_next(request.args.get("next")) or url_for("dashboard"))
        if card == "all" and to in ("open", "closed"):       # everything as asked, whatever was chosen card by card
            for c in FOLDS:
                resp.delete_cookie(f"fold_{c}")
            resp.set_cookie("fold_all", to, max_age=365 * 86400, samesite="Lax", httponly=True)
        elif card in FOLDS and to in ("open", "closed"):
            resp.set_cookie(f"fold_{card}", to, max_age=365 * 86400, samesite="Lax", httponly=True)
        return resp

    # ---------------------------------------------------------------- pages

    @app.get("/")
    def dashboard():
        if hub:
            return app.config["HUB_PAGE"]()
        return render_template("dashboard.html", active="dashboard",
                               d=views.dashboard_data(store, g.settings, lang=g.lang),
                               wizard_pending=not g.readonly and not store.get_setting("wizard_done"))

    @app.get("/chart")
    def chart():
        """The 24-hour chart, enlarged: any span from 1 hour (one column per 30 s window) to 30 days."""
        try:
            k = int(request.args.get("k", 0))
        except ValueError:
            k = 0
        demo = app.config.get("DEMO_STATIC")
        frm, to = (None, None) if demo else (views.parse_when(request.args.get("from")), views.parse_when(request.args.get("to")))
        cv = views.chart_view(store, g.settings, request.args.get("span", "24h"), k,
                              spans=(["6h", "24h"] if request.args.get("who") else ["1h", "6h", "24h"]) if demo
                              else hub_pages.VIEW_SPANS if site_view else None,
                              who=request.args.get("who") or None, frm=frm, to=to, lang=g.lang)
        return render_template("chart.html", active="dashboard", cv=cv)

    @app.get("/incidents")
    def incidents():
        rows, who = views.incident_rows(store, g.t, lang=g.get("lang", "en")), request.args.get("who", "")
        count = {k: sum(r.who == k for r in rows) for k in ("isp", "you", "other")}
        who = who if who in count else ""
        return render_template("incidents.html", active="incidents", who=who, count=count, total=len(rows),
                               rows=[r for r in rows if not who or r.who == who])

    @app.get("/tunnels")
    def tunnels():
        return render_template("tunnels.html", active="tunnels", tunnels=views.tunnel_cards(store, g.settings, lang=g.lang))

    def _pdf_ok() -> bool:
        if "PDF_OK" not in app.config:
            from ..pdf import available
            app.config["PDF_OK"] = available()
        return app.config["PDF_OK"]

    @app.get("/reports")
    def reports(error: str | None = None, status: int = 200):
        return render_template("reports.html", active="reports", error=error, pdf_ok=_pdf_ok(),
                               since=request.args.get("since", ""), until=request.args.get("until", "")), status

    @app.get("/doctor")
    def doctor():
        return render_template("doctor.html", active="doctor", doc=views.doctor_view(store, g.lang))

    # ------------------------------------------------ check from this device (#66, static/check.js)

    @app.get("/check")
    def device_check():
        try:
            check_id = int(request.args.get("id", 0))
        except ValueError:
            check_id = 0
        if not 0 <= check_id < 2**63:      # SQLite's integers end there
            check_id = 0
        anchors = [a for a in g.settings.anchors if ":" not in a]   # CSP and URLs: IPv4 literals only
        return render_template("check.html", active="device", anchors=anchors,
                               dc=views.device_check_view(store, g.lang, check_id, latest=app.config["DEMO"]))

    @app.get("/check/ping")
    @limiter.limit("600 per minute")
    def device_check_ping():
        return Response(b"", 204, {"Cache-Control": "no-store"})

    @app.get("/check/down")
    @limiter.limit("30 per minute")
    def device_check_down():
        """Bytes for the device to download, timed by the browser (inside the LAN, never the internet)."""
        size = min(max(request.args.get("bytes", 1 << 20, type=int), 1024), DEVICE_MAX_BYTES)
        chunk = secrets.token_bytes(1 << 16)

        def gen():
            left = size
            while left > 0:
                yield chunk[:left]
                left -= len(chunk)
        return Response(gen(), 200, {"Content-Type": "application/octet-stream", "Content-Length": str(size),
                                     "Cache-Control": "no-store"})

    @app.post("/check/up")
    @limiter.limit("30 per minute")
    def device_check_up():
        """Bytes the device uploads, timed by the browser: read and thrown away."""
        n = 0
        while chunk := request.stream.read(1 << 16):
            n += len(chunk)
        return {"bytes": n}

    @app.post("/check/result")
    @limiter.limit("10 per minute")
    def device_check_result():
        from .. import devcheck
        try:
            dev = devcheck.parse(request.get_json(silent=True) or {}, g.settings.anchors)
        except ValueError:
            abort(400)
        ua = request.headers.get("User-Agent", "")
        rec = devcheck.run(store, dev, time.time(), devcheck.device_label(ua),
                           devcheck.device_key(request.remote_addr, ua), getattr(g.user, "username", None))
        check_id = store.add_device_check(rec)
        return {"id": check_id, "url": url_for("device_check", id=check_id)}

    @app.post("/doctor/run")
    def doctor_run():
        """'Check now': the monitor picks it up within one window (the web UI may be another process)."""
        _guard_write()
        store.set_settings({"_doctor_request": time.time()}, bump=False)
        flash(g.t["doctor_requested"])
        return redirect(url_for("doctor"))

    def _period() -> tuple[float, float] | str:
        """The report's (start, end), or what's wrong with the dates typed in Reports."""
        now = time.time()
        since, until = (request.args.get("since") or "7d").strip(), (request.args.get("until") or "").strip()
        times = []
        for v in (since, until):
            try:
                times.append(parse_when(v.lower() if v[-1:].isalpha() else v, now=now) if v else now)
            except ValueError:
                return g.t["report_bad_date"].format(v=v)
        # typed the other way round: the same period
        (start, _), (end, last) = sorted(zip(times, (since, until or "now"), strict=True))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", last):
            end += 86400                        # "until the 7th" includes the 7th
        if start >= now:
            return g.t["report_future"]
        if site_view:                          # the panel has no older measurements: don't report on their absence
            start = max(start, now - hubdetail.SAMPLE_DAYS * 86400)
            end = max(start, end)
        return start, min(end, now)

    @app.get("/report")
    def report():
        period = _period()
        if isinstance(period, str):
            return reports(period, 400)
        pdf = None if app.config.get("DEMO_STATIC") or not _pdf_ok() else url_for("report_pdf", **request.args)
        return Response(build_report(store, *period, lang=g.lang, back=url_for("dashboard"), pdf=pdf),
                        mimetype="text/html")

    @app.get("/report.pdf")
    def report_pdf():
        from ..pdf import PdfUnavailable, html_to_pdf
        period = _period()
        if isinstance(period, str):
            return reports(period, 400)
        try:
            data = html_to_pdf(build_report(store, *period, lang=g.lang))
        except PdfUnavailable:
            return reports(g.t["pdf_missing"], 501)
        name = f"isitmyisp-report-{time.strftime('%Y%m%d')}.pdf"
        return Response(data, mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}"'})

    # ---------------------------------------------------------------- settings

    # Settings is four tabs (sub-pages). Each form's endpoint knows its card, and each card its tab, so a
    # save or an error lands back where the form was.

    def _settings_url(card: str | None = None) -> str:
        """The settings tab that holds this card (by default, the card of the form just posted), at the card."""
        card = card or ENDPOINT_CARD.get(request.endpoint, "general")
        tab = CARD_TAB[card]
        return url_for("settings_page", **({} if tab == "monitoring" else {"tab": tab})) + f"#{card}"

    def _presets_view():
        from .. import presets
        have = {sv.target for sv in g.settings.services} | {sv.name for sv in g.settings.services}
        return [(group, [(p, p.target in have or p.name in have) for p in items]) for group, items in presets.grouped("ar")]

    def _settings_page(error: str | None = None, status: int = 200, results: dict | None = None,
                       ifaces: list | None = None, invite: dict | None = None, tab: str | None = None):
        """One settings tab. Rendered after a POST (an error, a test result), it is the tab of that form, with
        its card open even when its feature is off."""
        from .. import alerts as alerts_mod, tvpair
        focus = ENDPOINT_CARD.get(request.endpoint) if request.method == "POST" else None
        tab = tab or CARD_TAB.get(focus or "", "monitoring")
        if hub and tab not in hub_pages.TABS:
            if tab != "monitoring":
                abort(404)
            tab = hub_pages.TABS[0]            # /settings, with nothing after it
        ctx: dict = {}
        if tab == "monitoring":
            snap = store.network_at(time.time()) or {}
            ctx.update(dns_detected=snap.get("dns_detected", snap.get("dns_servers") if not g.settings.dns else None) or [],
                       presets=_presets_view())
        elif tab == "connection":
            ctx.update(isp=views.isp_status(store, data_dir, ASN_JOB), speed=views.speed_status(store, g.settings),
                       ifaces=ifaces, push_token=None if g.readonly else settings_mod.push_token(store),
                       push_url=url_for("api_speedtest", _external=True))
        elif tab == "alerts":
            ctx.update(alerts=alerts_mod.masked(alerts_mod.load(store)), alerts_last=store.get_setting("_alerts_last"),
                       test_results=results, hours=_hours_view(), monthly=_monthly_view())
        else:
            is_admin = (not g.readonly and g.settings.auth_mode == "local"
                        and bool(g.user and getattr(g.user, "is_admin", False)))
            ctx.update(metrics_token=settings_mod.metrics_token(store) if not g.readonly else None,
                       bind=app.config["BIND"], invite=invite,
                       users=store.list_users() if is_admin else [],
                       invites=store.pending_invites() if is_admin else [],
                       tv_screens=tvpair.listing(store), tv_short=request.host_url.rstrip("/") + "/tv",
                       tv_url=(url_for("tv", token=store.get_setting("tv_token"), _external=True)
                               if is_admin and store.get_setting("tv_token") else None),
                       hub_cfg=hubpush.load(store), hub_last=store.get_setting(hubpush.LAST))
        return _kept(render_template("settings.html", active="settings", s=g.settings, error=error, tab=tab,
                                     tabs=hub_pages.TABS if hub else SETTINGS_TABS, focus=focus, **ctx), status), status

    def _kept(html: str, status: int) -> str:
        """A form sent back with an error shows what was typed, not the saved values."""
        if request.method != "POST" or status < 400:
            return html
        from .refill import refill
        return refill(html, request.path, request.form)

    @app.get("/settings")
    @app.get("/settings/<any(connection, alerts, access):tab>")
    def settings_page(tab: str = "monitoring"):
        return _settings_page(tab=tab)

    def _guard_write():
        if g.readonly:
            abort(403)

    def _save(values: dict):
        try:
            settings_mod.save(store, values)
        except settings_mod.SettingsError as exc:
            g.settings = current_settings()
            return _settings_page(str(exc), 400)
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.post("/settings/general")
    def settings_general():
        _guard_write()
        f = request.form
        return _save({"anchors": f.get("anchors", "").split(), "interval": f.get("interval"),
                      "window": f.get("window"), "lang": f.get("lang"), "voip_target": f.get("voip_target", ""),
                      "static_ip": f.get("static_ip", ""),
                      "dns": f.get("dns", "").replace(",", " ").split()})

    @app.post("/settings/tunnels/add")
    def tunnel_add():
        _guard_write()
        if g.settings.tunnels_from_file:
            abort(403)
        f = request.form
        current = [t.__dict__ for t in g.settings.tunnels]
        current.append({"name": f.get("name", "").strip(), "underlay": f.get("underlay", "").strip(),
                        "overlay": f.get("overlay", "").strip(), "type": f.get("type", "other")})
        return _save({"tunnels": current})

    @app.post("/settings/tunnels/delete")
    def tunnel_delete():
        _guard_write()
        if g.settings.tunnels_from_file:
            abort(403)
        name = request.form.get("name")
        return _save({"tunnels": [t.__dict__ for t in g.settings.tunnels if t.name != name]})

    @app.post("/settings/services/add")
    def service_add():
        _guard_write()
        f = request.form
        current = [sv.__dict__ for sv in g.settings.services]
        current.append({"name": f.get("name", "").strip(), "kind": f.get("kind", "http"),
                        "target": f.get("target", "").strip()})
        return _save({"services": current})

    def _hours_form(form) -> dict:
        """The hours form (d<day>_a<shift>, d<day>_b<shift>) -> the dict hours.validate takes."""
        return {"enabled": bool(form.get("hours_enabled")), "quiet_alerts": bool(form.get("hours_quiet")),
                "days": {str(d): [[form.get(f"d{d}_a{k}", ""), form.get(f"d{d}_b{k}", "")] for k in range(2)]
                         for d in range(7)}}

    def _hours_view():
        """Saved hours, or a typical shop's as a starting point when none were ever set."""
        from .. import hours
        cfg = hours.load(store)
        if not any(cfg["days"].values()):
            cfg = {**cfg, "days": {**cfg["days"], **hours.SUGGESTED}}
        return cfg

    def _monthly_view():
        from .. import alerts as alerts_mod, monthly
        em = alerts_mod.load(store)["email"]
        return {"cfg": monthly.load(store), "last": store.get_setting(monthly.LAST),
                "error": store.get_setting(monthly.ERROR), "email_ready": bool(em.get("host") and em.get("sender")),
                "default_to": em.get("to", ""), "month": monthly.month_name(monthly.previous_month(time.time())[2], g.lang)}

    @app.post("/settings/monthly")
    def settings_monthly():
        """Save the monthly report settings, or send last month's report now (a preview: it isn't marked as sent)."""
        from .. import alerts as alerts_mod, monthly
        _guard_write()
        f = request.form
        try:
            cfg = monthly.save(store, {"enabled": f.get("enabled"), "day": f.get("day"), "hour": f.get("hour"),
                                       "to": f.get("to", "")})
            if f.get("action") == "send":
                month = monthly.send(store, cfg, g.lang, mark=False)
                flash(g.t["monthly_sent"].format(month=monthly.month_name(month, g.lang),
                                                 to=monthly.recipients(cfg, alerts_mod.load(store)["email"])))
                return redirect(_settings_url())
        except monthly.MonthlyError as exc:
            return _settings_page(str(exc), 400)
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.post("/settings/hours")
    def settings_hours():
        from .. import hours
        _guard_write()
        try:
            hours.save(store, _hours_form(request.form))
        except hours.HoursError as exc:
            return _settings_page(str(exc), 400)
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.post("/settings/services/presets")
    def service_presets():
        """Add the ticked ready-made services (skipping the ones already there, by name or target)."""
        _guard_write()
        return _save({"services": _with_presets(request.form.getlist("preset"))})

    def _with_presets(chosen) -> list[dict]:
        """The configured services plus the chosen presets (skipping those already there, by name or target)."""
        from .. import presets
        chosen = set(chosen)
        current = [sv.__dict__ for sv in g.settings.services]
        have = {sv["name"] for sv in current} | {sv["target"] for sv in current}
        for p in presets.load("ar"):
            if p.id in chosen and p.name not in have and p.target not in have:
                current.append({"name": p.name, "kind": p.kind, "target": p.target})
        return current

    @app.post("/settings/devices/add")
    def device_add():
        _guard_write()
        f = request.form
        current = [{"name": dv.name, "kind": dv.kind, "target": dv.target, "port": dv.port} for dv in g.settings.devices]
        current.append({"name": f.get("name", "").strip(), "kind": f.get("kind", "other"),
                        "target": f.get("target", "").strip(), "port": f.get("port", "").strip()})
        return _save({"devices": current})

    @app.post("/settings/devices/delete")
    def device_delete():
        _guard_write()
        name = request.form.get("name")
        return _save({"devices": [{"name": dv.name, "kind": dv.kind, "target": dv.target, "port": dv.port}
                                  for dv in g.settings.devices if dv.name != name]})

    @app.post("/settings/services/delete")
    def service_delete():
        _guard_write()
        name = request.form.get("name")
        return _save({"services": [sv.__dict__ for sv in g.settings.services if sv.name != name]})

    @app.post("/settings/plan")
    def settings_plan():
        """The contracted plan: the speed test, the report and the doctor grade measure against it."""
        _guard_write()
        f = request.form
        return _save({"link": {**g.settings.link, "down_mbps": f.get("down_mbps") or 0, "up_mbps": f.get("up_mbps") or 0}})

    @app.post("/settings/link")
    def settings_link():
        _guard_write()
        f = request.form
        values = {"enabled": bool(f.get("enabled")), "host": f.get("host", "").strip(),
                  # an empty community field keeps the stored one (it's a credential: never rendered back)
                  "community": f.get("community", "").strip() or g.settings.link.get("community", ""),
                  "port": f.get("port") or 161, "interface": f.get("interface", "").strip(),
                  # the contracted plan has its own card and form
                  "down_mbps": g.settings.link.get("down_mbps", 0), "up_mbps": g.settings.link.get("up_mbps", 0)}
        if f.get("action") != "test":
            return _save({"link": values})
        # "List interfaces": read-only probe of the router, nothing is saved
        from ..snmp import SnmpClient, SnmpError, interfaces
        try:
            client = SnmpClient(values["host"], values["community"], int(values["port"]), timeout=2, retries=1)
            found = [name for _, name in interfaces(client)]
        except (SnmpError, ValueError, OSError) as exc:
            from .errtext import localize
            return _settings_page(f"{g.t['link_err']}: {localize(str(exc), g.lang)}", 400)
        g.settings.link = {**g.settings.link, **{k: v for k, v in values.items() if k != "community"}}
        return _settings_page(ifaces=found)

    @app.post("/settings/speedtest")
    def settings_speedtest():
        """The speed test fills the link and uses data: it can only be turned on with the risks accepted."""
        _guard_write()
        f = request.form
        raw = {"enabled": bool(f.get("enabled")), "accepted": bool(f.get("accepted")),
               "schedule": f.get("schedule", "weekly"), "weekday": f.get("weekday", 6), "hour": f.get("hour", 3),
               "budget_gb": f.get("budget_gb", 5), "max_busy_pct": f.get("max_busy_pct", 30),
               "run_on_backup": bool(f.get("run_on_backup")), "servers": f.get("servers", "")[:2000],
               "engine": f.get("engine", "cloudflare"), "mlab_accepted": bool(f.get("mlab_accepted")),
               "peak": bool(f.get("peak")), "peak_hour": f.get("peak_hour", 21)}
        return _save({"speedtest": raw, "_speed_current": g.settings.speedtest})

    @app.post("/speedtest/run")
    def speedtest_run():
        """'Test now': the monitor picks it up within one window (the web UI may be another process)."""
        _guard_write()
        if not request.form.get("confirm"):
            return _settings_page(g.t["speed_confirm_needed"], 400)
        if not (g.settings.speedtest.get("enabled") and g.settings.speedtest.get("accepted")):
            abort(403)
        store.set_settings({"_speed_request": time.time()}, bump=False)
        flash(g.t["speed_requested"])
        return redirect(request.form.get("back") == "dashboard" and url_for("dashboard") or _settings_url())

    # ---------------------------------------------------------------- users (local accounts only)

    def _guard_admin():
        _guard_write()
        if g.settings.auth_mode != "local" or not (g.user and getattr(g.user, "is_admin", False)):
            abort(403)

    def _make_invite(username: str, role: str, user_id: int | None) -> dict:
        token = secrets.token_urlsafe(24)
        store.add_invite(auth.token_hash(token), username, role, time.time() + INVITE_TTL, user_id)
        return {"username": username, "url": url_for("invite", token=token, _external=True), "reset": user_id is not None}

    @app.post("/settings/users/invite")
    def users_invite():
        _guard_admin()
        name, role = request.form.get("username", "").strip(), request.form.get("role", "viewer")
        if role not in auth.ROLES:
            abort(400)
        if auth.username_problem(name):
            return _settings_page(g.t["users_bad_name"], 400)
        if store.get_user(username=name):
            return _settings_page(g.t["users_exists"].format(name=name), 400)
        return _settings_page(invite=_make_invite(name, role, None))

    @app.post("/settings/users/<int:uid>")
    def users_update(uid: int):
        _guard_admin()
        info = store.user_info(uid)
        if info is None:
            abort(404)
        action, me = request.form.get("action"), str(uid) == str(g.user.id)
        last_admin = info["role"] == "admin" and not info["disabled"] and store.active_admins() <= 1
        if action == "reset":
            return _settings_page(invite=_make_invite(info["username"], info["role"], uid))
        if action in ("disable", "enable"):
            if me:
                return _settings_page(g.t["users_not_self"], 400)
            if action == "disable" and last_admin:
                return _settings_page(g.t["users_last_admin"], 400)
            store.set_user(uid, disabled=action == "disable")
        elif action in auth.ROLES:
            if action == "viewer" and (me or last_admin):
                return _settings_page(g.t["users_not_self"] if me else g.t["users_last_admin"], 400)
            store.set_user(uid, role=action)
        else:
            abort(400)
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.route("/invite/<token>", methods=["GET", "POST"])
    @limiter.limit("10 per minute", methods=["POST"])
    def invite(token: str):
        """One-time link: a new account sets its password, or an existing one sets a new password."""
        if g.settings.auth_mode != "local":
            abort(404)
        th = auth.token_hash(token)
        inv = store.get_invite(th)
        if inv is None:
            return render_template("message.html", message=g.t["invite_invalid"]), 404
        error = None
        if request.method == "POST":
            f = request.form
            problem = auth.password_problem(f.get("password", ""), f.get("confirm", ""))
            if problem:
                error = g.t["pw_" + problem]
            elif inv["user_id"] is not None:
                store.set_password_hash(inv["user_id"], auth.hash_password(f["password"]))
                uid = inv["user_id"]
            elif store.get_user(username=inv["username"]):
                error = g.t["users_exists"].format(name=inv["username"])
            else:
                uid = store.add_user(inv["username"], auth.hash_password(f["password"]), role=inv["role"])
            if error is None:
                store.delete_invite(th)
                user = auth.load_local_user(store, str(uid))
                if user is None:      # the account was disabled meanwhile
                    return render_template("message.html", message=g.t["invite_invalid"]), 403
                session.clear()
                login_user(user)
                return redirect(url_for("dashboard"))
        return render_template("invite.html", inv=inv, error=error), (400 if error else 200)

    # ---------------------------------------------------------------- phone mode

    @app.get("/phone")
    def phone():
        """The verdict at a glance, for a phone: whose fault and why, the path hop by hop, what changed, the
        last 24 h, what's affected and the capacity. Signed in like the dashboard; one column, no menus,
        no JavaScript (details fold with <details>), refreshes by itself."""
        d = views.dashboard_data(store, g.settings, lang=g.lang)
        return render_template("phone.html", d=d, b=views.board(d), ph=views.phone_extras(store, d))

    # ---------------------------------------------------------------- TV mode

    @app.get("/tv/<token>")
    @limiter.limit("120 per minute")
    def tv(token: str):
        """Read-only wall screen: large type, auto-refresh, no navigation, no login, revocable token."""
        expected = store.get_setting("tv_token")
        if not expected or not hmac.compare_digest(token.encode(), str(expected).encode()):
            abort(404)
        return _tv_board()

    def _tv_board():
        d = views.dashboard_data(store, g.settings, lang=g.lang)
        simple = request.args.get("layout") == "simple"
        return render_template("tv.html", d=d, b=views.board(d), simple=simple, now=time.time(),
                               doc=None if simple else views.board_doctor(store, g.lang))

    @app.get("/tv")
    @limiter.limit("60 per minute")
    def tv_screen():
        """The short address for a wall screen. A paired screen (its device cookie) or a signed-in user
        sees the board; any other browser gets a short code to pair it from Settings, and waits."""
        from .. import tvpair
        if g.settings.auth_mode == "none":   # no sign-in: whoever reaches the dashboard sees it, nothing to pair
            if not app.config["LOOPBACK"]:
                return render_template("message.html", message=g.t["none_denied"]), 403
            return _tv_board()
        if tvpair.device(store, request.cookies.get("tv_device")) or (
                g.settings.auth_mode == "local" and current_user.is_authenticated):
            return _tv_board()
        secret = request.cookies.get("tv_pair")
        code, token = tvpair.status(store, secret) if secret else (None, None)
        if token:                                       # approved: this browser becomes a paired screen
            resp = redirect(url_for("tv_screen") + (f"?{request.query_string.decode()}" if request.query_string else ""))
            resp.set_cookie("tv_device", token, max_age=10 * 365 * 86400, httponly=True, samesite="Lax",
                            secure=app.config["SESSION_COOKIE_SECURE"])
            resp.delete_cookie("tv_pair")
            return resp
        new = None
        if not code:
            new = tvpair.start(store)
            if new is None:
                return render_template("message.html", message=g.t["tv_pair_busy"]), 429
            code = new[0]
        resp = make_response(render_template("tv_pair.html", code=tvpair.pretty(code),
                                             where=request.host_url.rstrip("/")))
        if new:
            resp.set_cookie("tv_pair", new[1], max_age=tvpair.TTL, httponly=True, samesite="Lax",
                            secure=app.config["SESSION_COOKIE_SECURE"])
        return resp

    @app.post("/settings/tv/pair")
    @limiter.limit("10 per minute")
    def settings_tv_pair():
        from .. import tvpair
        _guard_write()
        if not tvpair.approve(store, request.form.get("code", ""), request.form.get("name", "")):
            return _settings_page(g.t["tv_pair_bad"], 400)
        flash(g.t["tv_paired"])
        return redirect(_settings_url())

    @app.post("/settings/tv/unpair")
    def settings_tv_unpair():
        from .. import tvpair
        _guard_write()
        tvpair.unpair(store, request.form.get("id", ""))
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.post("/settings/tv")
    def settings_tv():
        _guard_admin()
        action = request.form.get("action")
        if action == "rotate":
            store.set_settings({"tv_token": secrets.token_urlsafe(24)}, bump=False)
        elif action == "revoke":
            store.set_settings({"tv_token": None}, bump=False)
        else:
            abort(400)
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.post("/settings/isp/primary")
    def isp_primary():
        """'This is my main ISP': the provider in use now becomes the main one (closes a failover)."""
        _guard_write()
        from ..failover import provider_of
        current = provider_of(store.network_at(time.time()) or {})
        if current is None:
            return _settings_page(g.t["isp_unknown"], 400)
        store.set_settings({"primary_isp": current.to_dict()}, bump=False)
        for inc in store.active_incidents():
            if inc.scope == "failover":
                store.close_incident(inc.id)
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.post("/settings/isp/asn")
    def isp_asn_download():
        """Download the public IP-to-ASN dataset in the background (no per-IP lookups to anyone)."""
        _guard_write()
        if data_dir is None:
            abort(404)
        with ASN_JOB["lock"]:
            if not ASN_JOB["running"]:
                ASN_JOB.update(running=True, error=None)
                threading.Thread(target=_download_asn, daemon=True).start()
        flash(g.t["asn_started"])
        return redirect(_settings_url())

    def _download_asn():
        from .. import asn
        try:
            path = asn.download(data_dir)
            asn._offline_cache.pop(path, None)
            store.set_settings({"_asn_updated": time.time()})  # bump: the monitor re-discovers with names now
        except Exception as exc:  # noqa: BLE001 - shown to the admin as is
            ASN_JOB["error"] = str(exc)
        finally:
            ASN_JOB["running"] = False

    @app.post("/settings/access")
    def settings_access():
        _guard_write()
        f = request.form
        mode = f.get("auth_mode")
        proxies = f.get("trusted_proxies", "").split()
        header = f.get("proxy_header", "Remote-User").strip()
        # Never let a settings change lock the admin out.
        if mode == "proxy" and auth.proxy_user(request.remote_addr, request.headers, header, proxies) is None:
            return _settings_page(g.t["proxy_denied"], 400)
        if mode == "none" and not app.config["LOOPBACK"]:
            return _settings_page(g.t["none_denied"], 400)
        return _save({"auth_mode": mode, "trusted_proxies": proxies, "proxy_header": header})

    @app.post("/settings/password")
    def settings_password():
        # readers may change their own password: no _guard_write() here, only "it's your own local account"
        if not g.user or g.user.source != "local":
            abort(403)
        f = request.form
        if auth.verify_password(store, g.user.username, f.get("password", "")) is None:
            return _settings_page(g.t["bad_login"], 400)
        problem = auth.password_problem(f.get("new_password", ""), f.get("confirm", ""))
        if problem:
            return _settings_page(g.t["pw_" + problem], 400)
        store.set_password_hash(int(g.user.id), auth.hash_password(f["new_password"]))
        flash(g.t["pw_changed"])
        return redirect(_settings_url())

    @app.post("/settings/alerts")
    def settings_alerts():
        from .. import alerts as alerts_mod
        _guard_write()
        try:
            cfg = alerts_mod.validate(request.form.to_dict(), alerts_mod.load(store))
        except alerts_mod.AlertError as exc:
            return _settings_page(str(exc), 400)
        alerts_mod.save(store, cfg)
        if request.form.get("action") == "test":
            title, body = alerts_mod.T[g.lang]["test"], alerts_mod.T[g.lang]["test_body"]
            results = alerts_mod.send_all(cfg, title, body, {"event": "test"})
            return _settings_page(results=results or {"-": g.t["alerts_none_enabled"]})
        flash(g.t["saved"])
        return redirect(_settings_url())

    @app.post("/settings/speed-push")
    def settings_speed_push():
        _guard_write()
        on = request.form.get("action") == "new"
        settings_mod.push_token(store, "new" if on else "off")
        flash(g.t["speed_push_made" if on else "speed_push_off"])
        return redirect(_settings_url())

    @app.post("/settings/metrics-token")
    def settings_metrics_token():
        _guard_write()
        settings_mod.metrics_token(store, rotate=True)
        flash(g.t["rotated"])
        return redirect(_settings_url())

    @app.post("/settings/hub")
    def settings_hub():
        """Connect this monitor to a central panel (or leave it): it reports there once on the spot."""
        _guard_write()
        if request.form.get("action") == "off":
            hubpush.save(store, None)
            flash(g.t["hub_left"])
            return redirect(_settings_url())
        current, code = hubpush.load(store), request.form.get("code", "").strip()
        try:                                   # connected already and no new code: only the option changes
            cfg = current if current["token"] and not code else hubpush.parse_code(code)
        except hubpush.HubError as exc:
            return _settings_page(str(exc), 400)
        cfg = {**cfg, "detail": request.form.get("detail") == "1"}
        hubpush.save(store, cfg)
        error = hubpush.report(store, cfg)
        if error:                              # kept: the monitor goes on trying
            return _settings_page(error, 400)
        flash(g.t["hub_joined"].format(site=(store.get_setting(hubpush.LAST) or {}).get("site") or "?"))
        return redirect(_settings_url())

    # ---------------------------------------------------------------- first-run wizard

    WIZARD = ("plan", "hours", "services", "alerts", "speed", "done")

    def _wizard_page(step: str, error: str | None = None, status: int = 200, results: dict | None = None):
        from .. import alerts as alerts_mod
        cfg = alerts_mod.masked(alerts_mod.load(store))
        if not cfg["public_url"]:
            cfg["public_url"] = request.host_url.rstrip("/")     # links in alerts open this same address
        return _kept(render_template("welcome.html", active="settings", step=step, steps=WIZARD, s=g.settings,
                                     error=error, test_results=results, alerts=cfg, presets=_presets_view(),
                                     hours=_hours_view(), speed=views.speed_status(store, g.settings),
                                     net=store.network_at(time.time()),
                                     isp=views.isp_status(store, data_dir, ASN_JOB)), status), status

    @app.get("/welcome")
    def welcome_start():
        return redirect(url_for("welcome", step=WIZARD[0]))

    @app.route("/welcome/<step>", methods=["GET", "POST"])
    def welcome(step: str):
        """A few skippable steps after creating the admin: what makes the verdicts useful from day one.
        Every step saves through the same validation as Settings and can be redone from there."""
        if step not in WIZARD:
            abort(404)
        if g.readonly and not app.config["DEMO"]:
            return redirect(url_for("dashboard"))
        if request.method == "GET":
            return _wizard_page(step)
        _guard_write()
        f = request.form
        nxt = WIZARD[min(WIZARD.index(step) + 1, len(WIZARD) - 1)]
        if step == "done":
            store.set_settings({"wizard_done": True}, bump=False)
            return redirect(url_for("dashboard"))
        if f.get("action") == "skip":
            return redirect(url_for("welcome", step=nxt))
        try:
            if step == "plan":
                settings_mod.save(store, {"link": {**g.settings.link, "down_mbps": f.get("down_mbps") or 0,
                                                   "up_mbps": f.get("up_mbps") or 0}})
            elif step == "services":
                settings_mod.save(store, {"services": _with_presets(f.getlist("preset"))})
            elif step == "hours":
                from .. import hours
                raw = _hours_form(f)
                raw["enabled"] = True                    # "save and continue" here means: we have hours
                raw["quiet_alerts"] = bool(f.get("hours_quiet"))
                hours.save(store, raw)
            elif step == "speed":                        # "save and continue" here means: turn it on
                cur = g.settings.speedtest or {}
                settings_mod.save(store, {"speedtest": {**cur, "enabled": True, "accepted": bool(f.get("accepted")),
                                                        "engine": f.get("engine", "cloudflare"),
                                                        "mlab_accepted": bool(f.get("mlab_accepted"))},
                                          "_speed_current": cur})
        except (settings_mod.SettingsError, ValueError) as exc:     # HoursError is a ValueError
            g.settings = current_settings()
            return _wizard_page(step, str(exc), 400)
        if step == "alerts":
            from .. import alerts as alerts_mod
            cur = alerts_mod.load(store)
            em = cur["email"]
            form = {"min_minutes": cur["min_minutes"], "notify_close": "1" if cur["notify_close"] else "",
                    "public_url": f.get("public_url", ""),
                    # email is set up in Settings; keep whatever is there (its password stays stored)
                    "email_enabled": "1" if em["enabled"] else "", "email_port": em["port"],
                    **{f"email_{k}": em[k] for k in ("host", "security", "username", "sender", "to")},
                    **{k: f.get(k, "") for k in ("telegram_enabled", "telegram_bot_token", "telegram_chat_id",
                                                 "webhook_enabled", "webhook_url")}}
            try:
                cfg = alerts_mod.validate(form, cur)
            except alerts_mod.AlertError as exc:
                return _wizard_page(step, str(exc), 400)
            alerts_mod.save(store, cfg)
            if f.get("action") == "test":
                title, body = alerts_mod.T[g.lang]["test"], alerts_mod.T[g.lang]["test_body"]
                results = alerts_mod.send_all(cfg, title, body, {"event": "test"})
                return _wizard_page(step, results=results or {"-": g.t["alerts_none_enabled"]})
        g.settings = current_settings()
        return redirect(url_for("welcome", step=nxt))

    # ---------------------------------------------------------------- auth pages

    @app.route("/login", methods=["GET", "POST"])
    @limiter.limit("10 per minute;50 per hour", methods=["POST"],
                   on_breach=lambda limit: make_response(render_template("login.html", error=g.t["too_many"]), 429))
    def login():
        if g.settings.auth_mode != "local":
            return redirect(url_for("dashboard"))
        error = None
        if request.method == "POST":
            user = auth.verify_password(store, request.form.get("username", ""), request.form.get("password", ""))
            if user:
                session.clear()
                session.permanent = True
                login_user(user)
                return redirect(safe_next(request.args.get("next")) or url_for("dashboard"))
            error = g.t["bad_login"]
        return render_template("login.html", error=error), (401 if error else 200)

    @app.post("/logout")
    def logout():
        logout_user()
        session.clear()
        return redirect(url_for("login"))

    @app.route("/setup", methods=["GET", "POST"])
    @limiter.limit("10 per minute", methods=["POST"])
    def setup():
        if g.settings.auth_mode != "local" or store.user_count() > 0:
            abort(404)
        error = None
        if request.method == "POST":
            f = request.form
            if not settings_mod.check_setup_token(store, f.get("token", "").strip()):
                error = g.t["bad_token"]
            elif not f.get("username", "").strip():
                error = g.t["bad_login"]
            else:
                problem = auth.password_problem(f.get("password", ""), f.get("confirm", ""))
                if problem:
                    error = g.t["pw_" + problem]
                else:
                    uid = store.add_user(f["username"].strip(), auth.hash_password(f["password"]))
                    settings_mod.consume_setup_token(store)
                    session.clear()
                    session.permanent = True
                    login_user(auth.User(str(uid), f["username"].strip()))
                    return redirect(url_for("dashboard") if hub else url_for("welcome", step="plan"))
        return render_template("setup.html", error=error, token=request.args.get("token", "")), (400 if error else 200)

    # ---------------------------------------------------------------- machine endpoints

    @app.get("/metrics")
    def metrics():
        return Response(metrics_text(store), mimetype="text/plain; version=0.0.4")

    @app.get("/api/status")
    def api_status():
        return status_json(store)

    @app.post("/api/speedtest")
    @csrf.exempt
    @limiter.limit("6 per minute;60 per hour")
    def api_speedtest():
        """A speed test another machine ran (Ookla's CLI on the PC on the cable, a script on the
        router), sent with the push token: `speedtest -f json | curl --data-binary @- …` (#115).
        It is shown and held against the plan like any test, but uses none of this one's budget."""
        from .. import extcmd
        from .. import speedtest as sp
        from ..config import COMMAND_FORMATS
        fmt = request.args.get("format") or "auto"
        if fmt not in COMMAND_FORMATS:
            return {"error": f"format must be one of: {', '.join(COMMAND_FORMATS)}"}, 400
        try:
            fmt, got = extcmd.parse(request.get_data(as_text=True), fmt)
        except extcmd.ParseError as exc:
            return {"error": str(exc)}, 400
        isp_asn = (store.network_at(time.time()) or {}).get("isp_asn")
        name = " ".join((request.args.get("name") or "").split())[:40]
        server = extcmd.entry(fmt, got, name=name, engine="push",
                              mark=lambda host: sp.mark(host, isp_asn=isp_asn, data_dir=data_dir))
        wireless = request.args.get("wireless") in ("1", "true", "yes")
        res = sp.Result(ts=time.time(), trigger="push", where=None, wireless=wireless, servers=[server])
        store.add_speedtest(res)
        return {"ok": True, "format": fmt, "name": server["name"], "down_mbps": server["down_mbps"],
                "up_mbps": server["up_mbps"], "ping_ms": server["rtt_ms"], "where": server["where"]}, 201

    if hub:
        hub_pages.register(app, store, csrf, limiter)
        view = create_app(hub_pages.site_store, demo=demo, secure_cookies=secure_cookies, site_view=True)
        hub_pages.register_view(app, view)

    @app.get("/favicon.ico")
    def favicon():
        """Browsers ask for it before reading the page's <link rel=icon>: answer with the PNG."""
        return send_from_directory(app.static_folder, "favicon-32.png", mimetype="image/png", max_age=86400)

    @app.get("/healthz")
    def healthz():
        st = status_json(store)
        ok = not st["stale"]
        return {"ok": ok}, (200 if ok else 503)

    return app


def setup_token_if_needed(store: Store, toml_path: str | None = None, data_dir: Path | None = None) -> str | None:
    """Issue a one-time setup token when local auth has no users yet (printed to the logs)."""
    s = settings_mod.load(store, toml_path, data_dir)
    if s.auth_mode == "local" and store.user_count() == 0:
        return settings_mod.issue_setup_token(store)
    return None


class WebServer:
    """Waitress (production WSGI server) in a background thread."""

    def __init__(self, app: Flask, bind: str):
        from waitress.server import create_server
        host, _, port = bind.rpartition(":")
        self.server = create_server(app, host=host or "127.0.0.1", port=int(port), threads=4,
                                    ident="isitmyisp", clear_untrusted_proxy_headers=True)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def port(self) -> int:
        return self.server.effective_port

    def start(self) -> "WebServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.close()
