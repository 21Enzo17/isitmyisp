"""The central panel (#12): monitors report to it, and it says who has a problem and who went quiet."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from isitmyisp import alerts, hub, hubpush
from isitmyisp import hours as hours_mod
from isitmyisp import settings as settings_mod
from isitmyisp.store import Store
from tests.test_webapp import HAVE_WEB, PASSWORD, WebAppBase, csrf

NOW = 1_794_000_000.0


def rep(now=NOW, incidents=(), **kw):
    return {"v": 1, "instance": "aaaa", "sent": now, "version": "0.9.0", "uptime": 9e5, "last_window": now, "stale": False,
            "isp": "Example ISP", "availability_24h": 99.5, "latency_ms": 21.0, "hours": None, "incidents": list(incidents), **kw}


def inc(id_=1, code="isp", opened=NOW - 300, closed=None, scope="internet", **kw):
    return {"id": id_, "scope": scope, "code": code, "opened": opened, "closed": closed, "evidence": ["1.1.1.1: 40% loss"], **kw}


class HubBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "hub.db")
        self.sites = hub.Sites(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def scopes(self):
        return [(i.scope, i.code) for i in self.store.active_incidents()]


class Keys(HubBase):
    def test_only_the_hash_is_kept_and_a_new_key_cancels_the_old_one(self):
        sid, token = self.sites.add("Kiosco Sur", "Centro")
        self.assertEqual(self.sites.by_token(f"Bearer {token}").id, sid)
        self.store.commit()
        self.assertNotIn(token.encode(), Path(self.store.path).read_bytes())
        new = self.sites.new_key(sid)
        self.assertIsNone(self.sites.by_token(f"Bearer {token}"))
        self.assertEqual(self.sites.by_token(f"Bearer {new}").id, sid)
        for bad in (None, "", "Bearer ", new, f"Basic {new}", "Bearer nope"):
            self.assertIsNone(self.sites.by_token(bad), bad)

    def test_names(self):
        self.sites.add("Kiosco", "Centro")
        self.sites.add("Kiosco", "Alto Comedero")
        for name, place in (("", ""), ("  ", "x"), ("a" * 61, ""), ("kiosco", "centro")):
            with self.assertRaises(hub.SiteError):
                self.sites.add(name, place)

    def test_delete_takes_its_history_and_nobody_elses(self):
        a, _ = self.sites.add("A")
        ids = [self.sites.add(f"S{k}")[0] for k in range(10)]          # ids 2..11: "site:1:" is not "site:11:"
        self.sites.record(a, rep(incidents=[inc()]), NOW)
        self.sites.record(ids[-1], rep(incidents=[inc()]), NOW)
        self.sites.delete(a)
        self.assertEqual(self.scopes(), [(f"site:{ids[-1]}:internet", "isp")])
        self.sites.record(a, rep(), NOW)          # a report already on its way: ignored, not a crash
        self.assertIsNone(self.sites.get(a))


class Reports(HubBase):
    def setUp(self):
        super().setUp()
        self.sid, _ = self.sites.add("Kiosco Sur")

    def test_an_incident_is_copied_once_updated_and_closed(self):
        self.sites.record(self.sid, rep(incidents=[inc()]), NOW)
        self.sites.record(self.sid, rep(NOW + 60, incidents=[inc(code="access")]), NOW + 60)
        [i] = self.sites.incidents(self.sid, 0)
        self.assertEqual((i.code, i.opened, i.closed, i.scope), ("access", NOW - 300, None, "internet"))
        self.sites.record(self.sid, rep(NOW + 120, incidents=[inc(code="access", closed=NOW + 100)]), NOW + 120)
        self.sites.record(self.sid, rep(NOW + 180, incidents=[inc(code="access", closed=NOW + 100)]), NOW + 180)
        [i] = self.sites.incidents(self.sid, 0)
        self.assertEqual(i.closed, NOW + 100)

    def test_a_new_database_there_doesnt_mix_up_the_ids(self):
        self.sites.record(self.sid, rep(incidents=[inc(1, "isp")]), NOW)
        self.sites.record(self.sid, rep(NOW + 60, instance="bbbb", incidents=[inc(1, "local", opened=NOW + 30)]), NOW + 60)
        got = [(i.code, i.closed) for i in self.sites.incidents(self.sid, 0)]
        self.assertEqual(got, [("local", None), ("isp", NOW + 60)])          # the old one can't stay open for ever

    def test_a_wrong_clock_is_corrected(self):
        off = NOW - 86400 * 3                           # a Raspberry Pi that booted without internet
        self.sites.record(self.sid, rep(off, incidents=[inc(opened=off - 120)]), NOW)
        self.assertAlmostEqual(self.sites.incidents(self.sid, 0)[0].opened, NOW - 120)

    def test_hostile_or_broken_reports(self):
        for bad in (None, [], "x", {}, {"v": 2}, rep(instance=""), rep(sent="now"), rep(sent=float("nan")), rep() | {"incidents": 3}):
            with self.assertRaises(hub.ReportError):
                self.sites.record(self.sid, bad, NOW)
        junk = [None, 7, inc(id_="1"), inc(id_=-1), inc(id_=2**70), inc(id_=True), inc(code="<script>"), inc(code=None), inc(scope=""),
                inc(scope=None), inc(opened="x"), inc(opened=float("inf"))]
        self.sites.record(self.sid, rep(incidents=junk, isp=["x"], latency_ms="fast", availability_24h=250, hours={"0": "all day"},
                                        uptime=True, version=None), NOW)
        self.assertEqual(self.store.active_incidents(), [])
        st = self.sites.get(self.sid).status
        self.assertEqual((st["isp"], st["latency_ms"], st["availability_24h"], st["hours"], st["uptime"]), ("", None, None, None, None))
        # an incident "from the future" can't start after now, nor end before it started
        self.sites.record(self.sid, rep(incidents=[inc(5, opened=NOW + 9e5, closed=NOW - 9e5)]), NOW)
        [i] = self.sites.incidents(self.sid, 0)
        self.assertEqual((i.opened, i.closed), (NOW, NOW))
        # a site can't pass for the panel's own incidents
        self.sites.record(self.sid, rep(incidents=[inc(6, scope="hub"), inc(7, scope="site:99:internet")]), NOW)
        self.assertIsNone(self.sites.offline())
        self.assertEqual(set(self.sites.active()), {self.sid})


class Quiet(HubBase):
    def setUp(self):
        super().setUp()
        self.ids = [self.sites.add(n)[0] for n in ("A", "B", "C", "D")]
        self.w = hub.Watcher(self.sites, started=NOW - 9999)

    def run_for(self, start, seconds, reporting, **kw):
        """A check every 10 s and a report every minute from `reporting`."""
        t = start
        while t < start + seconds:
            if (t - start) % 60 == 0:
                for sid in reporting:
                    self.sites.record(sid, rep(t, **kw), t)
            self.w.check(t)
            t += 10
        return t

    def test_one_site_goes_quiet_and_comes_back(self):
        a, *rest = self.ids
        t = self.run_for(NOW, 120, self.ids)
        last = self.sites.get(a).last_seen
        t = self.run_for(t, 120, rest)
        self.assertEqual(self.scopes(), [])                      # two reports missed: not yet
        t = self.run_for(t, 120, rest)
        self.assertEqual(self.scopes(), [(f"site:{a}:silent", "silent")])
        self.assertEqual(self.store.active_incidents()[0].opened, last)     # since the last one heard, not since noticed
        self.sites.record(a, rep(t, incidents=[inc(1, "access", opened=last + 5, closed=t - 20)]), t)
        self.assertEqual(self.scopes(), [])
        quiet = next(i for i in self.sites.incidents(a, 0) if i.scope == "silent")
        self.assertEqual((quiet.closed, quiet.details["during"]), (t, "access"))

    def test_a_power_cut_is_told_from_an_internet_one(self):
        a, *rest = self.ids
        t = self.run_for(self.run_for(NOW, 60, self.ids), 300, rest)
        self.sites.record(a, rep(t, uptime=45), t)
        self.assertEqual(self.sites.incidents(a, 0)[0].details["during"], "reboot")
        t = self.run_for(self.run_for(t, 60, self.ids), 300, rest)
        self.sites.record(a, rep(t), t)                          # it was on all along and measured nothing wrong
        self.assertIsNone(self.sites.incidents(a, 0)[0].details["during"])

    def test_all_at_once_is_the_panel_and_not_four_sites(self):
        t = NOW
        for k, sid in enumerate(self.ids):                       # each on its own second of the minute
            self.sites.record(sid, rep(t + 14 * k), t + 14 * k)
        t = self.run_for(t + 50, 600, [])
        self.assertEqual(self.scopes(), [("hub", "hub_offline")])
        self.sites.record(self.ids[0], rep(t), t)                # the first one back
        self.w.check(t)
        self.assertEqual(self.scopes(), [])
        t = self.run_for(t + 10, 120, self.ids[:3])              # the others get their time too
        self.assertEqual(self.scopes(), [])
        self.run_for(t, 120, self.ids[:3])                       # but one that never came back is its own problem
        self.assertEqual(self.scopes(), [(f"site:{self.ids[3]}:silent", "silent")])

    def test_two_sites_are_too_few_to_blame_the_panel(self):
        for sid in self.ids[2:]:
            self.sites.delete(sid)
        self.run_for(self.run_for(NOW, 60, self.ids[:2]), 400, [])
        self.assertEqual(len(self.scopes()), 2)

    def test_never_connected_is_not_quiet(self):
        self.run_for(NOW, 600, self.ids[1:])
        self.assertEqual(self.scopes(), [])

    def test_a_restart_or_a_nap_of_the_panel_gives_everyone_time(self):
        self.run_for(NOW, 60, self.ids)
        self.w = hub.Watcher(self.sites, started=NOW + 7200)
        self.w.check(NOW + 7201)
        self.assertEqual(self.scopes(), [])
        self.w.check(NOW + 20000)                                # it slept
        self.assertEqual(self.scopes(), [])

    def test_a_shop_that_switches_off_at_night(self):
        midnight = time.mktime((2026, 12, 2, 0, 0, 0, 0, 0, -1))
        days = {str(d): [["09:00", "21:00"]] for d in range(7)}
        a, *rest = self.ids
        t = midnight + 21 * 3600 - 60
        for sid in self.ids:
            self.sites.record(sid, rep(t, hours=days if sid == a else None), t)
        self.run_for(t + 60, 900, rest)
        self.assertEqual(self.scopes(), [])                      # closed at 21:00 and unplugged
        nine = midnight + 33 * 3600
        for sid in rest:
            self.sites.record(sid, rep(nine - 10), nine - 10)
        self.w.check(nine - 10)
        t = self.run_for(nine, 180, rest)
        self.assertEqual(self.scopes(), [])                      # just opened: its machine is starting
        self.run_for(t, 60, rest)
        self.assertEqual(self.scopes(), [(f"site:{a}:silent", "silent")])
        self.assertEqual(self.store.active_incidents()[0].opened, nine)


class Alerts(HubBase):
    def setUp(self):
        super().setUp()
        self.sid, _ = self.sites.add("Kiosco Sur", "Centro")
        self.store.set_settings({"alerts": {"telegram": {"enabled": True}}})
        self.sent = []
        self.alerter = hub.HubAlerter(self.sites, lambda: "es",
                                      sender=lambda cfg, title, body, extra: self.sent.append((title, body)) or {"telegram": "ok"})

    def tick(self, now):
        self.alerter.tick(now, background=False)

    def test_names_the_site_and_says_what_it_was(self):
        self.sites.record(self.sid, rep(NOW), NOW)
        w = hub.Watcher(self.sites, started=0)
        w.check(NOW + 190)
        self.tick(NOW + 190)
        self.tick(NOW + 200)
        [(title, body)] = self.sent
        self.assertEqual(title, "🔴 Kiosco Sur (Centro) · No reporta: sin internet, sin luz o con el monitor apagado")
        self.assertIn("Qué se sabe: Sin internet, sin luz", body)
        self.assertNotIn("Contacto", body)
        self.sites.record(self.sid, rep(NOW + 900, incidents=[inc(1, "access", NOW + 10, NOW + 880)]), NOW + 900)
        self.tick(NOW + 900)
        self.assertEqual(len(self.sent), 2)                      # the cut itself isn't told again, late
        self.assertIn("✅ Resuelto: Kiosco Sur (Centro)", self.sent[1][0])
        self.assertIn("Problema en el acceso del ISP", self.sent[1][1])

    def test_a_copied_incident(self):
        self.sites.record(self.sid, rep(incidents=[inc(1, "service_down", scope="service:ARCA", intermittent=True)]), NOW)
        self.tick(NOW)
        self.assertTrue(self.sent[0][0].startswith("🔴 Kiosco Sur (Centro) · Servicio ARCA · "))
        self.assertIn("Intermitente", self.sent[0][1])

    def test_old_incidents_of_a_new_site_are_history_not_news(self):
        self.sites.record(self.sid, rep(incidents=[inc(1, opened=NOW - 9000, closed=NOW - 8000)]), NOW)
        self.tick(NOW)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.sites.incidents(self.sid, 0)), 1)

    def test_held_while_the_site_is_closed(self):
        t = time.mktime((2026, 12, 2, 23, 0, 0, 0, 0, -1))
        days = {str(d): [["09:00", "21:00"]] for d in range(7)}
        self.sites.record(self.sid, rep(t, hours=days, incidents=[inc(opened=t - 600)]), t)
        self.tick(t)
        self.assertEqual(self.sent, [])
        self.tick(t + 10.5 * 3600)                               # still going on at 9:30
        self.assertEqual(len(self.sent), 1)


class MonitorAlerts(HubBase):
    def test_an_intermittent_incident_says_so(self):
        """incidents_to_alert() left the details out, so the message never said it."""
        self.store.set_incident_details(self.store.open_incident("isp", ["x"], ts=NOW), {"intermittent": True})
        [i], _ = self.store.incidents_to_alert()
        self.assertIn("comes and goes", alerts.describe(i, "opened", "en")[1])


class Payload(HubBase):
    def test_what_is_sent_is_what_the_panel_understands(self):
        self.store.add_window_verdict("ok", 30, ts=NOW - 10)
        self.store.add_network({"isp_name": "Example ISP"}, ts=NOW - 100)
        self.store.open_incident("service_down", ["x" * 500] * 5, ts=NOW - 50, scope="service:ARCA")
        self.store.close_incident(self.store.open_incident("isp", ["y"], ts=NOW - 5000), NOW - 4000)
        self.store.open_incident("no_data", [], ts=NOW - 40)              # its own cable: not the site's problem
        hours_mod.save(self.store, {"enabled": True, "quiet_alerts": True, "days": {"0": [["09:00", "13:00"]]}})
        data = json.loads(json.dumps(hubpush.payload(self.store, NOW)))
        status, incs = hub.clean(data, NOW)
        self.assertEqual([(i["scope"], i["closed"]) for i in incs], [("service:ARCA", None), ("internet", NOW - 4000)])
        self.assertEqual([len(e) for e in incs[0]["evidence"]], [200] * 3)
        self.assertEqual((status["isp"], status["availability_24h"], status["stale"]), ("Example ISP", 100.0, False))
        self.assertEqual(status["hours"]["0"], [["09:00", "13:00"]])
        self.assertEqual(data["instance"], hubpush.payload(self.store, NOW)["instance"])

    def test_the_worst_case_fits_in_the_body_limit(self):
        for k in range(100):
            self.store.open_incident("service_down", ["ñ" * 300] * 5, ts=NOW - k, scope=f"service:{'n' * 40}{k}")
        self.assertLess(len(json.dumps(hubpush.payload(self.store, NOW), ensure_ascii=False).encode()), 64 * 1024)

    def test_connection_code(self):
        key = "k" * 43
        self.assertEqual(hubpush.parse_code(f" https://panel.example.com/x/#{key}\n"), {"url": "https://panel.example.com/x", "token": key})
        for ok in ("http://192.168.1.50:8080", "http://100.99.1.2", "http://hub-server:8096", "http://panel.lan"):
            self.assertEqual(hubpush.parse_code(f"{ok}#{key}")["url"], ok)
        for bad in ("", "https://panel.example.com", f"https://panel.example.com#{'k' * 5}", f"ftp://x.com#{key}", f"https://u:p@x.com#{key}",
                    f"#{key}", f"https://x.com:99999#{key}", f"https://x.com#{key} {key}", f"http://panel.example.com#{key}", f"http://8.8.8.8#{key}"):
            with self.assertRaises(hubpush.HubError, msg=bad):
                hubpush.parse_code(bad)


@unittest.skipUnless(HAVE_WEB, "web extra not installed")
class HubWeb(unittest.TestCase):
    create_admin, login = WebAppBase.create_admin, WebAppBase.login

    def setUp(self):
        from isitmyisp.webapp import create_app
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "hub.db")
        self.app = create_app(self.store, data_dir=Path(self.tmp.name), hub=True, default_lang="en")
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.create_admin()
        self.sites = hub.Sites(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def page(self, path="/", status=200, client=None):
        r = (client or self.client).get(path + ("&" if "?" in path else "?") + "lang=en")
        self.assertEqual(r.status_code, status, path)
        return r.get_data(as_text=True)

    def post(self, path, data, status=302):
        r = self.client.post(path, data={"csrf_token": csrf(self.page("/settings/alerts")), **data})
        self.assertEqual(r.status_code, status, r.get_data(as_text=True)[-600:])
        return r.get_data(as_text=True)

    def report(self, token, body=None, client=None):
        return (client or self.app.test_client()).post(hubpush.PATH, data=json.dumps(rep(time.time()) if body is None else body),
                                                       headers={"Authorization": f"Bearer {token}"} if token else {})

    def test_add_connect_and_see_it(self):
        self.assertIn("Add your first site", self.page())
        self.post("/settings/alerts", {"public_url": "https://panel.example.com", "min_minutes": "2"})
        html = self.post("/sites/new", {"name": "Kiosco <b>", "place": "Centro"}, 200)
        self.assertIn("Kiosco &lt;b&gt;", html)
        code = html.split('class="token mono">')[1].split("<")[0]
        cfg = hubpush.parse_code(code)
        self.assertEqual(cfg["url"], "https://panel.example.com")
        self.assertNotIn(cfg["token"], self.page("/sites/1"))            # shown once
        self.assertIn("Waiting for the first report", self.page())
        self.assertEqual(self.report(cfg["token"]).get_json(), {"ok": True, "site": "Kiosco <b> (Centro)"})
        self.assertIn("Everything is fine", self.page())
        now = time.time()
        self.report(cfg["token"], rep(now, incidents=[inc(1, "access", now - 60), inc(2, "device_down", now - 90, scope="device:Posnet")]))
        html = self.page()
        self.assertIn("Your site is failing", html)
        self.assertIn("ISP access network problem", html)
        self.assertIn("and 1 more", html)
        html = self.page("/sites/1")
        self.assertIn("Posnet", html)
        self.assertIn("What is known", html)
        self.assertNotIn("your ISP", html)

    def test_who_to_call_first_and_whose_side_it_is(self):
        now = time.time()
        for name, incs in (("Fine", []), ("Tunnel", [inc(1, "unstable_config", now - 9000, scope="unstable:tunnel:x")]),
                           ("NoNet", [inc(1, "access", now - 60)]), ("Wifi", [inc(1, "local", now - 30)])):
            self.report(self.sites.add(name)[1], rep(now, incidents=incs))
        sid, _ = self.sites.add("Dark")
        self.sites.record(sid, rep(now - 400), now - 400)
        hub.Watcher(self.sites, started=0).check(now)
        html = self.page()
        self.assertIn("3 of 5 sites are failing", html)
        self.assertIn("1 not reporting · 2 with failing internet · 1 to check", html)
        self.assertIn("no data", html)                            # its last figures aren't today's
        order = [html.index(f">{n}</a>") for n in ("Dark", "NoNet", "Wifi", "Tunnel", "Fine")]
        self.assertEqual(order, sorted(order))
        self.assertIn("Problem on their network", html)          # the reader is somewhere else
        self.assertNotIn("your side", html)

    def test_search_and_filter(self):
        now = time.time()
        for name, incs in (("Librería Ríos", []), ("Kiosco", [inc(1, "access", now - 60)])):
            self.report(self.sites.add(name)[1], rep(now, incidents=incs))
        for path, here in (("/?q=rios", ["Ríos"]), ("/?q=example+KIOS", ["Kiosco"]), ("/?show=cut", ["Kiosco"]), ("/?show=ok", ["Ríos"]),
                           ("/?show=nonsense", ["Ríos", "Kiosco"]), ("/?q=zzz", [])):
            html = self.page(path)
            self.assertEqual([n for n in ("Ríos", "Kiosco") if f"{n}</a>" in html], here, path)
            self.assertIn("1 of 2 sites are failing", html)         # the summary is still about all of them
        self.assertIn("No site matches", html)
        self.assertIn("&lt;script&gt;", self.page("/?q=<script>"))

    def test_contact_and_im_on_it(self):
        now = time.time()
        sid, token = self.sites.add("Clinic")
        self.report(token, rep(now, incidents=[inc(1, "access", now - 60)]))
        form = {"action": "contact", "contact": "Marta", "phone": "+54 388 555-0142", "notes": "Customer 40718\nRack"}
        self.post(f"/sites/{sid}", form)
        html = self.page(f"/sites/{sid}")
        self.assertIn('href="tel:+543885550142"', html)
        self.assertIn("Customer 40718", html)
        self.assertIn("The phone can only", self.post(f"/sites/{sid}", form | {"phone": "javascript:x"}, 400).replace("the phone", "The phone"))
        self.post(f"/sites/{sid}", {"action": "seen"})
        self.assertIn("is on it", self.page())
        self.report(token, rep(now + 5, incidents=[inc(1, "access", now - 60)]))
        self.assertIn("is on it", self.page())                       # the same problem, still followed
        self.assertIn("Marta, +54 388 555-0142", self.sites.incidents(sid, 0)[0].details["contact"])
        self.report(token, rep(now + 9, incidents=[inc(1, "access", now - 60), inc(2, "device_down", now, scope="device:Posnet")]))
        self.assertNotIn("is on it", self.page())                    # something else broke: news again
        self.post(f"/sites/{sid}", {"action": "seen"})
        self.post(f"/sites/{sid}", {"action": "unseen"})
        self.assertNotIn("is on it", self.page())

    def test_says_when_alerts_are_off(self):
        self.assertNotIn("Alerts are off", self.page())              # nothing to alert about yet
        self.sites.add("A")
        self.assertIn("Alerts are off", self.page())
        self.store.set_settings({"alerts": {"webhook": {"enabled": True, "url": "https://x.example"}}})
        self.assertNotIn("Alerts are off", self.page())

    def test_a_database_from_before_the_contacts(self):
        self.sites.add("Old")
        old = "id, name, place, token_hash, created, last_seen, status"
        self.store.db.executescript(f"CREATE TABLE t AS SELECT {old} FROM hub_sites; DROP TABLE hub_sites; ALTER TABLE t RENAME TO hub_sites")
        self.assertEqual(hub.Sites(self.store).all()[0].who, "")

    def test_the_key_and_nothing_else_lets_a_report_in(self):
        _, token = self.sites.add("A")
        self.assertEqual(self.report(None).status_code, 401)
        self.assertEqual(self.report("x" * 43).status_code, 401)
        self.assertEqual(self.report(None, client=self.client).status_code, 401)      # a session is not a key
        self.assertEqual(self.report(token).status_code, 200)
        self.assertEqual(self.report(token, {"v": 9}).status_code, 400)
        self.assertEqual(self.app.test_client().post(hubpush.PATH, data="{", headers={"Authorization": f"Bearer {token}"}).status_code, 400)
        self.assertEqual(self.app.test_client().post(hubpush.PATH, data="x" * 70000, headers={"Authorization": f"Bearer {token}"}).status_code, 413)
        self.sites.delete(1)
        self.assertEqual(self.report(token).status_code, 401)

    def test_the_rate_limit_is_per_site(self):
        _, a = self.sites.add("A")
        _, b = self.sites.add("B")
        codes = [self.report(a).status_code for _ in range(31)]
        self.assertEqual((codes[29], codes[30]), (200, 429))
        self.assertEqual(self.report(b).status_code, 200)                # same address (a reverse proxy), another site

    def test_rename_new_key_and_remove(self):
        sid, old = self.sites.add("A")
        self.sites.add("B")
        self.post(f"/sites/{sid}", {"action": "rename", "name": "A2", "place": "Norte"})
        self.assertEqual(self.sites.get(sid).label, "A2 (Norte)")
        self.assertIn("already a site", self.post(f"/sites/{sid}", {"action": "rename", "name": "b"}, 400))
        self.assertIn('class="token mono"', self.post(f"/sites/{sid}", {"action": "key"}, 200))
        self.assertEqual(self.report(old).status_code, 401)
        self.post(f"/sites/{sid}", {"action": "delete"})
        self.page(f"/sites/{sid}", 404)

    def test_warns_about_an_address_that_wont_work(self):
        self.assertIn("only works on this machine", self.post("/sites/new", {"name": "A"}, 200))
        self.post("/settings/alerts", {"public_url": "http://panel.example.com", "min_minutes": "2"})
        self.assertIn("refuse it", self.post("/sites/new", {"name": "B"}, 200))

    def test_only_the_panels_pages_exist(self):
        for path in ("/incidents", "/tunnels", "/reports", "/doctor", "/phone", "/tv", "/chart", "/metrics", "/api/status", "/welcome/plan",
                     "/settings/connection", "/check"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        for path in ("/", "/settings", "/settings/alerts", "/settings/access", "/sites/new"):
            self.page(path)
        self.assertEqual(self.app.test_client().get("/healthz").status_code, 200)
        self.assertNotIn("/settings/monthly", self.page("/settings/alerts"))
        self.assertNotIn("/settings/tv", self.page("/settings/access"))

    def test_strangers_and_viewers(self):
        self.sites.add("A")
        out = self.app.test_client()
        for path in ("/", "/sites/1", "/sites/new"):
            self.assertIn("/login", out.get(path).headers["Location"])
        from isitmyisp.webapp import auth
        self.store.add_user("ana", auth.hash_password(PASSWORD), role="viewer")
        page = out.get("/login").get_data(as_text=True)
        out.post("/login", data={"csrf_token": csrf(page), "username": "ana", "password": PASSWORD})
        html = self.page("/sites/1", client=out)
        self.assertNotIn('action="/sites/1"', html)
        self.page("/sites/new", 403, client=out)
        self.assertEqual(out.post("/sites/1", data={"csrf_token": csrf(html), "action": "delete"}).status_code, 403)
        self.assertIsNotNone(self.sites.get(1))

    def test_language_of_the_alerts(self):
        self.post("/settings/language", {"lang": "es"})
        self.assertEqual(settings_mod.load(self.store).lang, "es")
        self.post("/settings/language", {"lang": "xx"}, 400)

    def test_no_scripts_and_both_languages(self):
        self.sites.add("A")
        for path in ("/", "/sites/1", "/sites/new", "/settings/alerts"):
            for lang in ("en", "es"):
                html = self.client.get(f"{path}?lang={lang}").get_data(as_text=True)
                self.assertNotIn("<script", html)
                self.assertNotIn("style=", html)


@unittest.skipUnless(HAVE_WEB, "web extra not installed")
class EndToEnd(WebAppBase):
    """A real monitor's web UI and a real panel, over HTTP."""

    def setUp(self):
        from isitmyisp.webapp import WebServer, create_app
        super().setUp()
        self.create_admin()
        self.hub_store = Store(Path(self.tmp.name) / "hub.db")
        self.sites = hub.Sites(self.hub_store)
        self.sid, self.token = self.sites.add("Kiosco Sur")
        self.server = WebServer(create_app(self.hub_store, data_dir=Path(self.tmp.name), hub=True), "127.0.0.1:0").start()
        self.url = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        self.hub_store.close()
        super().tearDown()

    def join(self, code, action="join"):
        page = self.client.get("/settings/access?lang=en").get_data(as_text=True)
        return self.client.post("/settings/hub", data={"csrf_token": csrf(page), "code": code, "action": action})

    def test_join_report_and_leave(self):
        self.assertEqual(self.join(f"{self.url}#{self.token}").status_code, 302)
        site = self.sites.get(self.sid)
        self.assertLess(time.time() - site.last_seen, 5)
        self.assertEqual(site.status["availability_24h"], 100.0)
        html = self.client.get("/settings/access?lang=en").get_data(as_text=True)
        self.assertIn("as Kiosco Sur", html)
        self.assertNotIn(self.token, html)

        pusher = hubpush.Pusher(self.store)
        self.assertTrue(pusher.tick(1000.0))
        self.assertFalse(pusher.tick(1005.0))                    # nothing new
        self.store.open_incident("isp", ["x"], ts=time.time())
        self.assertTrue(pusher.tick(1010.0))                     # told at once, not at the next minute
        self.assertEqual([i.code for i in self.sites.active()[self.sid]], ["isp"])
        self.assertFalse(pusher.tick(1069.0))
        self.assertTrue(pusher.tick(1070.0))

        self.sites.new_key(self.sid)
        self.assertTrue(pusher.tick(1200.0))
        self.assertIn("accept this key", self.client.get("/settings/access?lang=en").get_data(as_text=True).replace("&#39;", "'"))
        self.assertFalse(pusher.tick(1210.0))
        self.assertTrue(pusher.tick(1215.0))                     # sooner while it can't get through
        self.join("", "off")
        self.assertFalse(pusher.tick(9999.0))

    def test_starting_to_measure_is_told_at_once(self):
        hubpush.save(self.store, {"url": self.url, "token": self.token})
        self.store.db.execute("DELETE FROM windows")
        pusher = hubpush.Pusher(self.store)
        pusher.tick(1000.0)
        self.assertTrue(self.sites.get(self.sid).status["stale"])
        self.store.add_window_verdict("ok", 30, ts=time.time())
        self.assertTrue(pusher.tick(1005.0))
        self.assertFalse(self.sites.get(self.sid).status["stale"])

    def test_what_isnt_a_panel(self):
        self.assertEqual(self.join("hello").status_code, 400)
        self.assertEqual(hubpush.load(self.store)["token"], "")
        self.server.stop()
        r = self.join(f"{self.url}#{self.token}")
        self.assertIn("panel unreachable", r.get_data(as_text=True))
        self.assertEqual(hubpush.load(self.store)["token"], self.token)        # kept: it goes on trying

    def test_a_redirect_never_gets_the_key(self):
        import http.server
        import threading
        got = []

        class Moved(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
            do_GET = do_POST

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), Moved)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaisesRegex(hubpush.HubError, "answered 302"):
                hubpush.send({"url": f"http://127.0.0.1:{srv.server_port}", "token": self.token}, {})
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(got, [hubpush.PATH])


if __name__ == "__main__":
    unittest.main()
