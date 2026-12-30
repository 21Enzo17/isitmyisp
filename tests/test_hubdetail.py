"""A site's own dashboard inside the central panel (#12): what leaves the site, catching up, and who sees it."""

import gzip
import json
import tempfile
import time
import unittest
from pathlib import Path

from isitmyisp import demo, hub, hubdetail, hubpush, settings
from isitmyisp.store import Store
from tests.test_webapp import HAVE_WEB, WebAppBase, csrf

SECRETS = ("communitypass", "bottoken", "smtppass", "urluser", "urlpass", "urltoken", "hubkey", "$argon2id$hash")


def counts(store):
    return [store.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("samples", "windows", "link_usage", "incidents", "route_events", "captures", "networks")]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = tempfile.TemporaryDirectory()
        cls.monitor = demo.build(Path(cls.src.name) / "monitor.db", hours=3, scenario="isp", lang="en", speed=True).store

    @classmethod
    def tearDownClass(cls):
        cls.monitor.close()
        cls.src.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "hub.db")
        self.sites = hub.Sites(self.store)
        self.sid, self.token = self.sites.add("Kiosco")
        self.now = time.time() + 10
        self.bodies = []

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def post(self, body):
        self.bodies.append(body)
        return self.sites.add_detail(self.sid, body, self.now)

    def report(self, detail=True):
        return self.sites.record(self.sid, hubpush.payload(self.monitor, self.now, detail), self.now)

    def sync(self, **kw):
        return hubdetail.sync(self.monitor, self.report(), self.post, now=self.now, **{"batches": None, **kw})


class Sync(Base):
    def test_everything_arrives_once(self):
        self.assertIsNone(self.sync())
        with self.sites.details.open(self.sid) as copy:
            self.assertEqual(counts(copy), counts(self.monitor))
            self.assertEqual(settings.load(copy).services, settings.load(self.monitor).services)
        n = len(self.bodies)
        self.assertIsNone(self.sync())
        self.assertEqual(len(self.bodies), n)                 # nothing new: nothing sent

    def test_goes_on_where_it_was_cut(self):
        have = self.sync(batches=1)
        self.assertLess(have["until"], self.monitor.last_window()[0])
        self.post(self.bodies[-1])                            # the answer got lost and it's sent again
        self.assertIsNone(self.sync())
        with self.sites.details.open(self.sid) as copy:
            self.assertEqual(counts(copy), counts(self.monitor))

    def test_a_window_being_written_waits(self):
        ts = self.now - 1
        self.sync()
        self.monitor.add_window_verdict("ok", 30, ts=ts)
        try:
            self.assertIsNone(hubdetail.series(self.monitor, ts - 1, self.now))
            self.assertEqual(len(hubdetail.series(self.monitor, ts - 1, self.now + 10)["windows"]), 1)
        finally:
            self.monitor.db.execute("DELETE FROM windows WHERE ts = ?", (ts,))

    def test_old_days_go_without_their_samples(self):
        for d in (40, 20, 10):
            self.monitor.add_window_verdict("ok", 30, ts=self.now - d * 86400)
        try:
            self.sync()
            with self.sites.details.open(self.sid) as copy:
                old = copy.windows_between(0, self.now - 9 * 86400)
                self.assertEqual([round((self.now - w[0]) / 86400) for w in old], [20, 10])       # not from 40 days ago
        finally:
            self.monitor.db.execute("DELETE FROM windows WHERE ts < ?", (self.now - 9 * 86400,))

    def test_the_panel_forgets(self):
        self.sync()
        self.sites.details.prune(self.now + 8 * 86400)
        with self.sites.details.open(self.sid) as copy:
            samples, windows, *_ = counts(copy)
            self.assertEqual(samples, 0)
            self.assertGreater(windows, 0)
        path = self.sites.details.path(self.sid)
        self.assertIsNone(self.report(detail=False))          # they changed their mind: only the summary
        self.assertFalse(path.exists())
        with self.assertRaises(hubdetail.DetailError):
            self.post(hubdetail.pack({"v": 1, "windows": []}))
        self.sync()
        self.assertTrue(path.exists())
        self.sites.delete(self.sid)
        self.assertFalse(path.exists())

    def test_a_clock_that_is_off_sends_none(self):
        raw = hubpush.payload(self.monitor, self.now)
        self.assertIsNone(self.sites.record(self.sid, raw | {"sent": self.now - 9999}, self.now))


class Private(Base):
    def test_no_password_ever_leaves(self):
        m = demo.build(Path(self.tmp.name) / "m.db", hours=1, scenario="healthy", lang="en", speed=False).store
        url = "https://urluser:urlpass@erp.example/login?token=urltoken"
        settings.save(m, {"link": {"enabled": True, "host": "192.168.1.1", "community": "communitypass", "down_mbps": 300, "up_mbps": 100},
                          "services": [{"name": "ERP", "kind": "http", "target": url}]})
        m.set_settings({"alerts": {"telegram": {"token": "bottoken"}, "email": {"password": "smtppass"}},
                        "hub": {"url": "https://x.example", "token": "hubkey"}})
        m.add_user("owner", "$argon2id$hash")
        m.open_incident("service_down", [f"{url}: timeout"], scope="service:ERP", ts=self.now - 100)
        m.db.execute("INSERT INTO samples (ts, role, target, sent, received) VALUES (?,?,?,1,1)", (self.now - 60, "service:ERP", url))
        m.db.execute("INSERT INTO windows VALUES (?,30,'dns',?)", (self.now - 60, json.dumps([url])))
        self.sites.record(self.sid, raw := hubpush.payload(m, self.now), self.now)
        hubdetail.sync(m, {}, self.post, now=self.now, batches=None)
        sent = json.dumps(raw) + "".join(gzip.decompress(b).decode() for b in self.bodies)
        m.close()
        self.assertIn("https://erp.example/login", sent)
        for secret in SECRETS:
            self.assertNotIn(secret, sent)

    def test_scrub(self):
        self.assertEqual(hubdetail.scrub("see http://a:b@h.example:81/x?k=1#z: timeout"), "see http://h.example:81/x timeout")
        self.assertEqual(hubdetail.scrub("8.8.8.8: 33% loss (5/15)"), "8.8.8.8: 33% loss (5/15)")


class Hostile(Base):
    def test_what_isnt_a_batch(self):
        self.report()
        bomb = gzip.compress(b'{"v":1,"windows":[' + b" " * (hubdetail.MAX_RAW + 10) + b"]}")
        self.assertLess(len(bomb), 64 * 1024)
        for body in (b"", b"hello", gzip.compress(b"[1]"), gzip.compress(b'{"v":2}'), gzip.compress(b"[" * 200000), bomb,
                     hubdetail.pack({"v": 1, "docs": {}}), hubdetail.pack({"v": 1, "docs": [], "print": "x"})):
            with self.assertRaises(hubdetail.DetailError):
                self.post(body)

    def test_odd_rows_are_left_out(self):
        self.report()
        t = self.now - 60
        self.post(hubdetail.pack({"v": 1, "windows": [[t, 30, "ok", None], [t, 30, "<b>", None], [self.now + 9e6, 30, "ok", None], [t], "x",
                                                      [True, 30, "ok", None], [None, None, None, None]],
                                  "samples": [[t, "anchor", "1.1.1.1", 15, 15, 1, 1, 1, 0, 1], [t, "anchor", "x", 1, 5, 1, 1, 1, 1, 1],
                                              [t, {}, [], "1", None, "a", 1, 1, 1, 1]], "link": [[t, "x", None, 5, 1e99, 2], 3]}))
        docs = {k: [["x"] * 8, [1] * 8, [None] * 7, {}, 5] for k in hubdetail.LIMITS}
        docs["settings"] = {"tunnels": [{"name": "t", "evil": 1}, 4], "devices": "x", "window": "x", "speedtest": {"budget_gb": "x", "enabled": 1},
                            "link": [], "business_hours": {"enabled": True, "days": 3}, "auth_mode": "none", "alerts": {"a": 1}}
        self.post(hubdetail.pack({"v": 1, "docs": docs, "print": "abc"}))
        with self.sites.details.open(self.sid) as copy:
            self.assertEqual(counts(copy), [1, 1, 1, 0, 0, 0, 0])
            s = settings.load(copy)
            self.assertEqual(([x.name for x in s.tunnels], s.devices, s.window, s.auth_mode), (["t"], [], 30, "local"))
            self.assertIsNone(copy.get_setting("alerts"))


@unittest.skipUnless(HAVE_WEB, "web extra not installed")
class View(Base):
    create_admin, login = WebAppBase.create_admin, WebAppBase.login

    def setUp(self):
        from isitmyisp.webapp import create_app
        super().setUp()
        self.app = create_app(self.store, data_dir=Path(self.tmp.name), hub=True, default_lang="en")
        self.client = self.app.test_client()
        self.create_admin()
        self.now = time.time()
        self.base = f"/sites/{self.sid}/panel/"

    def page(self, path="", status=200, client=None):
        r = (client or self.client).get(self.base + path)
        self.assertEqual(r.status_code, status, path)
        return r.get_data(as_text=True)

    def test_the_same_dashboard_about_somebody_else(self):
        self.sync()
        html = self.page()
        for text in ("<b>Kiosco</b>", "Last 24 hours", "What is known", settings.load(self.monitor).services[0].name, "Their network", "Contact and history"):
            self.assertIn(text, html)
        for text in ("Your network", "/settings", "run-now", 'href="/phone'):
            self.assertNotIn(text, html)
        self.assertIn(f'href="{self.base}incidents"', html)
        self.assertIn('href="/static/style.css', html)
        self.assertIn(f'href="{self.base}"', self.client.get(f"/sites/{self.sid}").get_data(as_text=True))
        for path in ("chart?span=6h", "chart?span=30d", "incidents?who=isp", "tunnels", "report?since=30d"):
            self.page(path)
        self.assertIn("script-src 'self'", self.client.get(self.base + "chart").headers["Content-Security-Policy"])
        self.assertNotIn("script-src", self.client.get(self.base).headers["Content-Security-Policy"])

    def test_only_to_look_and_only_what_it_shows(self):
        self.sync()
        for path in ("settings", "settings/access", "metrics", "api/status", "login", "setup", "tv", "phone", "check", "nope", "healthz",
                     "static/style.css", "..%2f..%2fsettings"):
            self.page(path, 404)
        for path in ("", "speedtest/run", "logout", "settings/users/invite"):
            self.assertIn(self.client.post(self.base + path).status_code, (400, 404, 405), path)
        self.page("", 302, self.app.test_client())                                     # nobody without a session
        self.assertIn("/login", self.app.test_client().get(self.base + "incidents").headers["Location"])
        self.assertEqual(self.client.get("/sites/99/panel/").status_code, 404)

    def test_log_out_from_there(self):
        self.sync()
        r = self.client.post("/logout", data={"csrf_token": csrf(self.page())})
        self.assertEqual(r.status_code, 302)
        self.page("", 302)

    def test_folding_a_card_comes_back_to_the_same_site(self):
        self.sync()
        r = self.client.get(self.base + f"fold?card=calls&to=open&next={self.base}%23calls")
        self.assertEqual(r.headers["Location"], self.base + "#calls")
        self.assertIn('id="calls" open', self.page())
        self.assertIn(f"next={self.base}".replace("/", "%2F"), self.page().replace("next=/", "next=%2F").replace(self.base[1:], self.base[1:].replace("/", "%2F")))

    def test_two_sites_are_never_mixed_up(self):
        self.sync()
        other, _ = self.sites.add("Clinic")
        self.assertEqual(self.client.get(f"/sites/{other}/panel/").status_code, 302)    # nothing from it yet
        self.sites.record(other, hubpush.payload(self.monitor, self.now), self.now)
        self.assertEqual(self.client.get(f"/sites/{other}/panel/").status_code, 302)
        self.assertIn("on their way", self.client.get(f"/sites/{other}").get_data(as_text=True))

    def test_says_why_there_is_no_full_dashboard(self):
        self.report(detail=False)
        self.assertIn("only sends the summary", self.client.get(f"/sites/{self.sid}").get_data(as_text=True))
        raw = hubpush.payload(self.monitor, self.now)
        del raw["detail"]
        self.sites.record(self.sid, raw, self.now)
        self.assertIn("update isitmyisp", self.client.get(f"/sites/{self.sid}").get_data(as_text=True))

    def test_quiet_site_shows_what_it_measured_until_then(self):
        self.sync()
        self.store.db.execute("UPDATE hub_sites SET last_seen = ?", (self.now - 4000,))
        hub.Watcher(self.sites, started=0).check(self.now)
        with self.sites.details.open(self.sid) as copy:
            copy.db.executescript("UPDATE windows SET ts = ts - 4000; UPDATE samples SET ts = ts - 4000")
        html = self.page()
        self.assertIn("this is what it measured until", html)
        self.assertIn("No internet, no power, or the monitor is off", html)
        for wrong in ("Is `isitmyisp monitor` running", "it isn&#39;t measuring", 'class="sys'):
            self.assertNotIn(wrong, html)

    def test_data_the_pages_cant_draw(self):
        self.sync()
        with self.sites.details.open(self.sid) as copy:
            copy.db.execute("UPDATE networks SET data = '{\"path\": 5, \"isp_name\": [1]}'")
            copy.commit()
        self.app.config["PROPAGATE_EXCEPTIONS"] = False
        r = self.client.get(self.base)
        self.assertIn(r.status_code, (200, 500))
        self.assertNotIn("Traceback", r.get_data(as_text=True))


@unittest.skipUnless(HAVE_WEB, "web extra not installed")
class OverHttp(WebAppBase):
    """A monitor's own thread and a real panel."""

    def test_connect_measure_and_untick(self):
        from isitmyisp.webapp import WebServer, create_app
        self.create_admin()
        hub_store = Store(Path(self.tmp.name) / "hub.db")
        sites = hub.Sites(hub_store)
        sid, token = sites.add("Kiosco")
        server = WebServer(create_app(hub_store, data_dir=Path(self.tmp.name), hub=True), "127.0.0.1:0").start()
        self.addCleanup(hub_store.close)
        self.addCleanup(server.stop)

        def save(**form):
            page = self.client.get("/settings/access?lang=en").get_data(as_text=True)
            return self.client.post("/settings/hub", data={"csrf_token": csrf(page), "action": "join", **form}).status_code
        self.assertEqual(save(code=f"http://127.0.0.1:{server.port}#{token}", detail="1"), 302)
        self.store.db.execute("UPDATE windows SET ts = ts - 10")
        pusher = hubpush.Pusher(self.store)
        pusher.tick(1000.0)
        self.assertAlmostEqual(sites.details.have(sid)["until"], self.store.last_window()[0], places=3)
        self.assertEqual(save(code=""), 302)                   # unticked, with the same connection
        self.assertEqual(hubpush.load(self.store)["token"], token)
        self.assertNotIn(sid, sites.details)
        pusher.tick(9000.0)
        self.assertNotIn(sid, sites.details)


if __name__ == "__main__":
    unittest.main()
