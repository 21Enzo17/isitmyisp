"""Alerts: Telegram, email (SMTP) and webhooks (generic JSON, Discord, Slack). Standard library only.

Reliability rules:
  * an incident alerts once when it opens (after it has lasted `min_minutes`) and once when it closes;
  * the "already alerted" state lives in the database, so restarts never duplicate alerts;
  * incidents shorter than the threshold never alert at all (no "opened/closed" noise);
  * sending never blocks or crashes the monitor (background thread, timeouts, errors recorded).
"""

from __future__ import annotations

import dataclasses
import json
import re
import smtplib
import ssl
import threading
import time
import urllib.request
from email.message import EmailMessage
from urllib.parse import urlparse

from . import __version__
from .report import UNMEASURED, localize_evidence
from .store import Incident, Store
from .texts import ADVICE, ADVICE_THERE, VERDICT, VERDICT_THERE, said_there

DEFAULTS = {
    "min_minutes": 2,
    "notify_close": True,
    "public_url": "",
    "telegram": {"enabled": False, "bot_token": "", "chat_id": ""},
    "email": {"enabled": False, "host": "", "port": 587, "security": "starttls", "username": "", "password": "",
              "sender": "", "to": ""},
    "webhook": {"enabled": False, "url": ""},
}
SECRET_FIELDS = {("telegram", "bot_token"), ("email", "password")}
TIMEOUT = 15

T = {
    "en": {"opened": "🔴 {what}", "closed": "✅ Resolved: {what}", "test": "isitmyisp test alert",
           "test_body": "If you can read this, alerts work.", "scope_tunnel": "Tunnel {name}",
           "scope_service": "Service {name}", "scope_device": "Device {name}", "scope_internet": "Internet", "scope_failover": "Internet link", "scope_public_ip": "Public IP", "since": "Since", "lasted": "Lasted", "intermittent": "It comes and goes: the connection keeps dropping and coming back", "drops": "{n} drops",
           "during": "What it was, by the site's own record: {what}", "during_reboot": "The monitor's machine restarted meanwhile: most likely a power cut there",
           "evidence": "Evidence", "path": "Path", "todo": "What to do", "known": "What is known", "contact": "Contact", "open_dash": "Dashboard",
           "digest": "🌅 While closed: {n} {problems}", "digest_problems": ("problem", "problems"), "days": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
           "digest_intro": "Alerts were held while the business was closed. All of these are resolved:"},
    "es": {"opened": "🔴 {what}", "closed": "✅ Resuelto: {what}", "test": "isitmyisp: alerta de prueba",
           "test_body": "Si leés esto, las alertas funcionan.", "scope_tunnel": "Túnel {name}",
           "scope_service": "Servicio {name}", "scope_device": "Dispositivo {name}", "scope_internet": "Internet", "scope_failover": "Enlace a internet", "scope_public_ip": "IP pública", "since": "Desde", "lasted": "Duró", "intermittent": "Intermitente: la conexión se corta y vuelve una y otra vez", "drops": "{n} cortes",
           "during": "Qué fue, según lo que midió el monitor de ahí: {what}", "during_reboot": "El equipo del monitor se reinició en el medio: lo más probable es que haya sido un corte de luz",
           "evidence": "Evidencia", "path": "Camino", "todo": "Qué hacer", "known": "Qué se sabe", "contact": "Contacto", "open_dash": "Panel",
           "digest": "🌅 Con el local cerrado: {n} {problems}", "digest_problems": ("problema", "problemas"), "days": ("lun", "mar", "mié", "jue", "vie", "sáb", "dom"),
           "digest_intro": "Las alertas se retuvieron mientras el local estaba cerrado. Ya se resolvieron todos:"},
}


class AlertError(RuntimeError):
    pass


# ------------------------------------------------------------------ settings

def load(store: Store) -> dict:
    cfg = store.get_setting("alerts") or {}
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in cfg.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def any_channel(cfg: dict) -> bool:
    return any(cfg[c].get("enabled") for c in ("telegram", "email", "webhook"))


def masked(cfg: dict) -> dict:
    """Copy safe to render: secrets replaced by a hint of whether they are set."""
    view = json.loads(json.dumps(cfg))
    for section, field in SECRET_FIELDS:
        value = view[section].get(field) or ""
        view[section][field] = ""
        view[section][field + "_set"] = bool(value)
    return view


EMAIL_RE = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")


def validate(form: dict, current: dict) -> dict:
    """Validate the settings form; empty secret fields keep the stored secret."""
    new = json.loads(json.dumps(current))
    try:
        new["min_minutes"] = int(form.get("min_minutes", current["min_minutes"]))
    except (TypeError, ValueError) as exc:
        raise AlertError("minutes must be a whole number") from exc
    if not 0 <= new["min_minutes"] <= 240:
        raise AlertError("minutes must be between 0 and 240")
    new["notify_close"] = bool(form.get("notify_close"))
    url = (form.get("public_url") or "").strip()
    if url and urlparse(url).scheme not in ("http", "https"):
        raise AlertError("public URL must start with http:// or https://")
    new["public_url"] = url.rstrip("/")

    tg = new["telegram"]
    tg["enabled"] = bool(form.get("telegram_enabled"))
    if form.get("telegram_bot_token"):
        tg["bot_token"] = form["telegram_bot_token"].strip()
    tg["chat_id"] = (form.get("telegram_chat_id") or "").strip()
    if tg["enabled"]:
        if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{30,}", tg["bot_token"] or ""):
            raise AlertError("Telegram bot token looks wrong (it's like 123456789:AA...)")
        if not re.fullmatch(r"-?\d+|@[A-Za-z0-9_]{5,}", tg["chat_id"]):
            raise AlertError("Telegram chat id must be a number (e.g. 123456789 or -100...) or @channel")

    em = new["email"]
    em["enabled"] = bool(form.get("email_enabled"))
    for f in ("host", "username", "sender", "to"):
        em[f] = (form.get(f"email_{f}") or "").strip()
    if form.get("email_password"):
        em["password"] = form["email_password"]
    em["security"] = form.get("email_security", "starttls")
    if em["security"] not in ("starttls", "ssl", "none"):
        raise AlertError("email security must be starttls, ssl or none")
    try:
        em["port"] = int(form.get("email_port") or 587)
    except ValueError as exc:
        raise AlertError("SMTP port must be a number") from exc
    if em["enabled"]:
        if not em["host"]:
            raise AlertError("SMTP server is required")
        if not EMAIL_RE.match(em["sender"]):
            raise AlertError("sender must be an email address")
        recipients = [r.strip() for r in em["to"].split(",") if r.strip()]
        if not recipients or not all(EMAIL_RE.match(r) for r in recipients):
            raise AlertError("recipients must be email addresses separated by commas")

    wh = new["webhook"]
    wh["enabled"] = bool(form.get("webhook_enabled"))
    wh["url"] = (form.get("webhook_url") or "").strip()
    if wh["enabled"] and urlparse(wh["url"]).scheme not in ("http", "https"):
        raise AlertError("webhook URL must start with http:// or https://")
    return new


def save(store: Store, cfg: dict) -> None:
    store.set_settings({"alerts": cfg}, bump=False)  # alerts don't need the probes to restart


# ------------------------------------------------------------------ messages

def _fmt_duration(seconds: float) -> str:
    from .report import fmt_duration
    return fmt_duration(seconds)


def _what(inc: Incident, lang: str, there: bool = False) -> str:
    """`there`: the reader isn't at that site, so "your side" would be wrong (central panel)."""
    t, verdict = T[lang], {**VERDICT[lang], **(VERDICT_THERE[lang] if there else {})}
    if inc.scope == "hub":                               # the central panel's own connection (hub.py)
        return verdict[inc.code]
    if inc.scope.startswith("site:"):                    # site:<id>:<scope there>
        inner = dataclasses.replace(inc, scope=inc.scope.split(":", 2)[2])
        what = verdict[inc.code] if inner.scope == "silent" else _what(inner, lang, there=True)
        return f"{(inc.details or {}).get('site') or '?'} · {what}"
    if inc.scope.startswith("tunnel:"):
        where = t["scope_tunnel"].format(name=inc.scope.split(":", 1)[1])
    elif inc.scope.startswith("device:"):
        where = t["scope_device"].format(name=inc.scope.split(":", 1)[1])
    elif inc.scope.startswith("service:"):
        where = t["scope_service"].format(name=inc.scope.split(":", 1)[1])
    elif inc.scope in ("failover", "public_ip"):
        where = t[f"scope_{inc.scope}"]
    elif inc.scope.startswith(("route:", "unstable:")):   # route:internet, route:tunnel:<n>, unstable:tunnel:<n>
        inner = dataclasses.replace(inc, scope=inc.scope.split(":", 1)[1])
        return f"{_what(inner, lang, there).split(' · ')[0]} · {verdict.get(inc.code, inc.code)}"
    else:
        where = t["scope_internet"]
    return f"{where} · {verdict.get(inc.code, inc.code)}"


def digest(incidents: list[Incident], lang: str, public_url: str = "", now: float | None = None) -> tuple[str, str]:
    """One message at opening time for what happened while closed (alerts held by business hours)."""
    now = now or time.time()
    t = T[lang]
    title = t["digest"].format(n=len(incidents), problems=t["digest_problems"][0 if len(incidents) == 1 else 1])
    lines = [t["digest_intro"]]
    for inc in incidents:
        lt = time.localtime(inc.opened)
        a = f"{t['days'][lt.tm_wday]} {time.strftime('%H:%M', lt)}"
        lines.append(f"• {a} ({_fmt_duration(inc.duration(now))}): {_what(inc, lang)}")
    if public_url:
        lines.append(f"{t['open_dash']}: {public_url}/")
    return title, "\n".join(lines)


def describe(inc: Incident, kind: str, lang: str, public_url: str = "", now: float | None = None,
             drops: int = 0, path: list[str] | None = None) -> tuple[str, str]:
    """(title, body) in plain language: what happened, where, evidence, what the paths say, what to do."""
    now = now or time.time()
    there = inc.scope.startswith("site:")                 # on the central panel: facts for a technician
    t, advice = T[lang], {**ADVICE[lang], **(ADVICE_THERE[lang] if there else {})}
    what = _what(inc, lang)
    title = t["opened" if kind == "opened" else "closed"].format(what=what)
    lines = []
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(inc.opened))
    if kind == "opened":
        lines.append(f"{t['since']}: {when}")
        if (inc.details or {}).get("intermittent"):
            lines.append(t["intermittent"])
        if inc.evidence:
            said = [localize_evidence(e, lang) for e in inc.evidence[:3]]
            lines.append(f"{t['evidence']}: " + "; ".join(said_there(e, lang) if there else e for e in said))
        for line in path or []:
            lines.append(f"{t['path']}: {line}")
        if inc.code in advice:
            lines.append(f"{t['known' if there else 'todo']}: {advice[inc.code]}")
        if (inc.details or {}).get("contact"):
            lines.append(f"{t['contact']}: {inc.details['contact']}")
    else:
        lines.append(f"{t['lasted']}: {_fmt_duration(inc.duration(now))} ({when})"
                     + (f", {t['drops'].format(n=drops)}" if drops else ""))
        during = (inc.details or {}).get("during")       # a site that had stopped reporting to the panel
        if during:
            lines.append(t["during_reboot"] if during == "reboot"
                         else t["during"].format(what={**VERDICT[lang], **VERDICT_THERE[lang]}.get(during, during)))
    if public_url:
        lines.append(f"{t['open_dash']}: {public_url}/")
    return title, "\n".join(lines)


# ------------------------------------------------------------------ channels

def send_telegram(cfg: dict, title: str, body: str) -> None:
    data = json.dumps({"chat_id": cfg["chat_id"], "text": f"{title}\n\n{body}",
                       "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json", "User-Agent": f"isitmyisp/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            if resp.status != 200:
                raise AlertError(f"Telegram answered {resp.status}")
    except urllib.error.HTTPError as exc:  # don't echo the URL: it contains the bot token
        raise AlertError(f"Telegram answered {exc.code}: check the bot token and chat id") from None
    except OSError as exc:
        raise AlertError(f"Telegram unreachable: {type(exc).__name__}") from None


def send_email(cfg: dict, title: str, body: str, attachments: list | None = None) -> None:
    """attachments: [(filename, maintype, subtype, bytes)]"""
    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = cfg["sender"]
    msg["To"] = ", ".join(r.strip() for r in cfg["to"].split(",") if r.strip())
    msg.set_content(body + "\n\n-- isitmyisp")
    for name, maintype, subtype, data in attachments or []:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    try:
        if cfg["security"] == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=TIMEOUT,
                                                    context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=TIMEOUT)
        with server:
            if cfg["security"] == "starttls":
                server.starttls(context=ssl.create_default_context())
            if cfg.get("username"):
                server.login(cfg["username"], cfg.get("password", ""))
            server.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        raise AlertError(f"email failed: {type(exc).__name__}: {exc}") from None


def webhook_payload(url: str, title: str, body: str, extra: dict) -> dict:
    host = urlparse(url).hostname or ""
    text = f"{title}\n{body}"
    if host.endswith("discord.com") or host.endswith("discordapp.com"):
        return {"content": text[:1900]}
    if host.endswith("hooks.slack.com"):
        return {"text": text}
    return {"title": title, "message": body, **extra}


def send_webhook(cfg: dict, title: str, body: str, extra: dict) -> None:
    data = json.dumps(webhook_payload(cfg["url"], title, body, extra)).encode()
    req = urllib.request.Request(cfg["url"], data=data, headers={"Content-Type": "application/json",
                                                                 "User-Agent": f"isitmyisp/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            if resp.status >= 300:
                raise AlertError(f"webhook answered {resp.status}")
    except urllib.error.HTTPError as exc:
        raise AlertError(f"webhook answered {exc.code}") from None
    except OSError as exc:
        raise AlertError(f"webhook unreachable: {type(exc).__name__}") from None


def send_all(cfg: dict, title: str, body: str, extra: dict | None = None) -> dict[str, str]:
    """Send through every enabled channel. Returns {channel: 'ok' | error message}."""
    results: dict[str, str] = {}
    channels = [("telegram", lambda: send_telegram(cfg["telegram"], title, body)),
                ("email", lambda: send_email(cfg["email"], title, body)),
                ("webhook", lambda: send_webhook(cfg["webhook"], title, body, extra or {}))]
    for name, fn in channels:
        if not cfg[name].get("enabled"):
            continue
        try:
            fn()
            results[name] = "ok"
        except AlertError as exc:
            results[name] = str(exc)
    return results


# ------------------------------------------------------------------ dispatcher

class Alerter:
    """Called after every monitor window: decides what to send, sends it in the background."""

    def __init__(self, store: Store, lang_getter, sender=send_all):
        self.store = store
        self.lang_getter = lang_getter
        self.sender = sender
        self._busy = threading.Lock()

    def tick(self, now: float | None = None, background: bool = True) -> None:
        cfg = load(self.store)
        if not any(cfg[c]["enabled"] for c in ("telegram", "email", "webhook")):
            return
        if not self._busy.acquire(blocking=False):  # previous batch still sending
            return
        job = lambda: self._run(cfg, now or time.time())  # noqa: E731
        if background:
            threading.Thread(target=self._guarded, args=(job,), daemon=True).start()
        else:
            self._guarded(job)

    def _guarded(self, job) -> None:
        try:
            job()
        finally:
            self._busy.release()

    def held(self, inc: Incident, now: float) -> bool:
        """Not to be alerted yet (the central panel holds what happens at a site while it's closed)."""
        return False

    def _run(self, cfg: dict, now: float) -> None:
        lang = self.lang_getter()
        from . import hours as hours_mod
        bh = hours_mod.load(self.store)
        if bh.get("quiet_alerts") and hours_mod.active(bh):
            if not hours_mod.is_open(bh, now):
                # closed: send nothing now. Short problems are dropped as usual; what lasted goes in the
                # digest at opening, and whatever is still going on then is alerted as usual.
                self.store.skip_close_alerts_for_unalerted()
                return
            self._digest(cfg, bh, lang, now)
        self.store.skip_close_alerts_for_unalerted()
        opened, closed = self.store.incidents_to_alert()
        for inc in opened:
            # the monitor couldn't measure (its own cable out): nothing to tell, and it'd arrive late anyway
            if inc.code in UNMEASURED or now - inc.opened < cfg["min_minutes"] * 60 or self.held(inc, now):
                continue
            self._send(cfg, inc, "opened", lang, now)
        for inc in closed:
            if cfg["notify_close"]:
                self._send(cfg, inc, "closed", lang, now)
            else:
                self.store.mark_alerted(inc.id, "closed")

    def _digest(self, cfg: dict, bh: dict, lang: str, now: float) -> None:
        """Once per opening: what started while closed, lasted, and is already over."""
        from . import hours as hours_mod
        opened_at = hours_mod.current_open_start(bh, now)
        if opened_at is None or (self.store.get_setting("_digest_for") or 0) >= opened_at:
            return
        closed_at = hours_mod.previous_close(bh, opened_at)
        held = [] if closed_at is None else [
            i for i in self.store.incidents_between(closed_at, opened_at, scope=None)
            if closed_at <= i.opened < opened_at and i.closed is not None and i.code not in UNMEASURED
            and i.duration(now) >= cfg["min_minutes"] * 60]
        if held:
            title, body = digest(held, lang, cfg.get("public_url", ""), now)
            results = self.sender(cfg, title, body, {"event": "closed_digest", "count": len(held),
                                                     "incidents": [i.id for i in held]})
            if not any(r == "ok" for r in results.values()):
                return                                   # try again on the next window
        self.store.set_settings({"_digest_for": opened_at}, bump=False)

    def _send(self, cfg: dict, inc: Incident, kind: str, lang: str, now: float) -> None:
        intermittent = bool((inc.details or {}).get("intermittent"))
        drops = self.store.drops(inc.opened, inc.closed or now) if intermittent and kind == "closed" else 0
        path = []
        if kind == "opened":
            from .routes import diagnosis_lines
            path = diagnosis_lines(self.store, inc, lang)
        title, body = describe(inc, kind, lang, cfg.get("public_url", ""), now, drops=drops, path=path)
        extra = {"event": f"incident_{kind}", "scope": inc.scope, "code": inc.code, "opened": inc.opened,
                 "closed": inc.closed, "evidence": inc.evidence, "intermittent": intermittent, "path": path}
        results = self.sender(cfg, title, body, extra)
        if any(r == "ok" for r in results.values()):
            self.store.mark_alerted(inc.id, kind)
        errors = {k: v for k, v in results.items() if v != "ok"}
        self.store.set_settings({"_alerts_last": {"ts": now, "errors": errors}}, bump=False)
