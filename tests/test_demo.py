import tempfile
import time
import unittest
from pathlib import Path

from isitmyisp.demo import SCENARIOS, build
from isitmyisp.report import build_report
from isitmyisp.store import Store
from tests._web import HAVE_WEB


class Scenarios(unittest.TestCase):
    def test_each_scenario_ends_in_its_state_and_keeps_it_live(self):
        expected = {"healthy": ("ok", set()), "isp": ("isp", {"internet"}), "loop": ("loop", {"internet"}),
                    "failover": ("ok", {"failover"}), "wifi": ("local", {"internet"})}
        for sc in SCENARIOS:
            with self.subTest(scenario=sc), tempfile.TemporaryDirectory() as d:
                sim = build(Path(d) / "d.db", hours=3, scenario=sc)
                code, scopes = expected[sc]
                self.assertEqual(sim.store.last_window()[2], code)
                # the tunnel's scheduled rekey drops (every 2 h, 2.5 min) belong to every scenario: a run that
                # happens to land on one must not fail; nor the unstable stretch those drops make (#99)
                self.assertEqual({i.scope for i in sim.store.active_incidents()
                                  if not i.scope.startswith(("tunnel:", "unstable:tunnel:"))}, scopes)
                now = sim.store.last_window()[0]
                for k in range(4):                          # the live feed keeps the scenario going
                    sim.step(now + 30 * (k + 1), sim.scenario_state(sc, now + 30 * (k + 1)))
                self.assertEqual(sim.store.last_window()[2], code)
                sim.store.close()

    def test_nothing_points_at_a_real_network(self):
        with tempfile.TemporaryDirectory() as d:
            sim = build(Path(d) / "d.db", hours=1, lang="es")
            targets = {s["target"] for s in sim.store.latest_samples()}
            for t in targets:   # documentation ranges, the public anchors, or .example services
                self.assertTrue(t.startswith(("192.168.", "203.0.113.", "198.51.100.", "10.10.", "1.1.1.1",
                                              "8.8.8.8", "9.9.9.9", "tcp://", "https://", "dns://192.168.",
                                              "dns://1.1.1.1")) or ".example" in t, t)
            for s in sim.services:
                self.assertIn(".example", s.target)
            sim.store.close()

    def test_reports_from_a_demo_database_say_so(self):
        with tempfile.TemporaryDirectory() as d:
            sim = build(Path(d) / "d.db", hours=2)
            doc = build_report(sim.store, time.time() - 7200, time.time(), lang="en")
            self.assertIn("Synthetic demo data", doc)
            self.assertIn("@top-center", doc)                        # on every printed page too
            sim.store.close()
            real = Store(Path(d) / "real.db")
            self.assertNotIn("Synthetic demo data", build_report(real, 0, time.time()))
            real.close()


@unittest.skipUnless(HAVE_WEB, "web extra not installed")
class DemoWeb(unittest.TestCase):
    def setUp(self):
        from isitmyisp.webapp import create_app
        self.tmp = tempfile.TemporaryDirectory()
        self.sim = build(Path(self.tmp.name) / "d.db", hours=2, scenario="isp", speed=True)

        def app(demo):
            a = create_app(self.sim.store, data_dir=Path(self.tmp.name), demo=demo)
            a.config["WTF_CSRF_ENABLED"] = False                     # prove the gate itself refuses writes
            return a.test_client()
        self.demo, self.normal = app(True), app(False)

    def tearDown(self):
        self.sim.store.close()
        self.tmp.cleanup()

    def test_no_login_read_only_and_a_banner(self):
        html = self.demo.get("/?lang=en").get_data(as_text=True)
        self.assertIn("Demo data.", html)
        self.assertIn("Your ISP&#39;s network is failing", html)
        self.assertNotIn("Test the speed now", self.demo.get("/settings/connection?lang=en").get_data(as_text=True))
        for path in ("/settings/general", "/speedtest/run", "/settings/isp/asn", "/logout", "/setup"):
            self.assertEqual(self.demo.post(path, data={"confirm": "1"}).status_code, 403, path)

    def test_detail_is_folded_with_its_figure_in_sight(self):
        html = self.demo.get("/?lang=es").get_data(as_text=True)
        self.assertIn('id="calls" aria-labelledby', html)            # folded…
        self.assertRegex(html, r'class="fold-fact bad">[^<]*MOS ')   # …but it says how it is
        self.assertRegex(html, r"ahora \d+ ms")                      # the 24 h median next to right now
        self.assertIn("Abrir todo", html)
        self.demo.get("/fold?card=all&to=open")
        html = self.demo.get("/?lang=es").get_data(as_text=True)
        for card in ("calls", "link", "month"):
            self.assertIn(f'id="{card}" open', html)
        self.demo.get("/fold?card=link&to=closed")                   # one card's own choice wins
        self.assertIn('id="link" aria-labelledby', self.demo.get("/?lang=es").get_data(as_text=True))
        self.demo.get("/fold?card=all&to=closed")
        self.assertIn('id="calls" aria-labelledby', self.demo.get("/?lang=es").get_data(as_text=True))

    def test_incidents_by_who_was_at_fault(self):
        html = self.demo.get("/incidents?lang=en&who=isp").get_data(as_text=True)
        self.assertIn('aria-current="true">Your ISP', html)
        self.assertNotIn("Problem on your side", html)
        self.assertIn("Problem on your side", self.demo.get("/incidents?lang=en&who=you").get_data(as_text=True))
        self.assertIn("More evidence", html)

    def test_evidence_is_said_in_spanish(self):
        from isitmyisp.report import localize_evidence
        for en, es in (("11 drops inside the tunnel since the stretch started, 1 too short to count as an outage",
                        "11 cortes dentro del túnel desde que empezó, 1 demasiado cortos para contar como caída"),
                       ("they repeat every 2 h (within 10%)", "se repiten cada 2 h (con 10% de margen)"),
                       ("198.51.100.20 (outside the tunnel): clean during 10 of them", "198.51.100.20 (por fuera del túnel): sin pérdida en 10 de ellos"),
                       ("192.168.1.60 (ping): no reply to ping (3/3 checks failed)", "192.168.1.60 (ping): no responde ping (3/3 chequeos fallidos)"),
                       ("your network: OK at the same time (your router answered)", "tu red: bien al mismo tiempo (tu router respondió)")):
            self.assertEqual(localize_evidence(en, "es"), es)
            self.assertEqual(localize_evidence(en, "en"), en)

    def test_the_database_flag_never_turns_off_login(self):
        # the demo database carries _demo, but only create_app(demo=True) skips authentication
        r = self.normal.get("/")
        self.assertEqual(r.status_code, 302)
        self.assertNotIn("Demo data.", self.normal.get("/setup").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_WEB, "web extra not installed")
class DemoHub(unittest.TestCase):
    def test_invented_businesses_read_only(self):
        from isitmyisp.demo_hub import HubDemo
        from isitmyisp.webapp import create_app
        with tempfile.TemporaryDirectory() as d:
            panel = HubDemo(Path(d), lang="es", hours=2)
            app = create_app(panel.store, data_dir=Path(d), demo=True, hub=True, default_lang="es")
            app.config["WTF_CSRF_ENABLED"] = False
            client = app.test_client()
            html = client.get("/").get_data(as_text=True)
            self.assertIn("Datos de demostración.", html)
            self.assertIn("4 de 8 empresas con fallas", html)
            order = [html.index(x) for x in ("<b>No reporta<", "<b>Problema en la red del ISP<", "<b>Funcionando por el enlace", "<b>Sin conectar", "<b>Bien</b>")]
            self.assertEqual(order, sorted(order))
            self.assertNotIn("Agregar empresa", html)
            for path in ("/sites/new", "/sites/1", "/api/hub/report", "/settings/language"):
                self.assertEqual(client.post(path, data={"action": "delete"}).status_code, 403, path)
            self.assertEqual(client.get("/sites/new").status_code, 403)
            before = {s.id: s.last_seen for s in panel.sites.all()}
            panel.step(time.time() + 30)
            moved = [s.id for s in panel.sites.all() if s.last_seen != before[s.id]]
            self.assertEqual(len(moved), 5)                 # the quiet two and the one never connected stay put
            panel.close()


@unittest.skipUnless(HAVE_WEB, "web extra not installed")
class StaticSite(unittest.TestCase):
    def test_links_are_rewritten_to_the_static_layout(self):
        from isitmyisp.demo_static import rewrite
        html = ('<a href="/">x</a><a href="/incidents">x</a><a href="/report?since=7d">x</a>'
                '<a href="/report.pdf?since=7d">x</a><a href="/settings#link">x</a><a href="?lang=en">x</a>'
                '<a href="/static/style.css">x</a><a href="#main">x</a><form action="/logout"></form>'
                '<a href="/es/failover/">x</a>')
        out = rewrite(html, "es", "isp", "settings/")
        for expected in ('href="/es/isp/"', 'href="/es/isp/incidents/"', 'href="/es/isp/report/"',
                         'href="/es/isp/settings/#link"', 'href="/en/isp/settings/"', 'href="/static/style.css"',
                         'href="#main"', 'action="/es/isp/"', 'href="/es/failover/"'):
            self.assertIn(expected, out)

    def test_every_link_resolves_and_every_page_has_one_csp(self):
        import re
        from isitmyisp.demo_static import export
        with tempfile.TemporaryDirectory() as d:
            site = Path(d) / "site"
            pages = export(site, langs=("es",), scenarios=("isp", "healthy"), hours=1)
            self.assertEqual(len(pages), 144 + 12)    # (11 + 2 TV + 29 chart zooms + 6 destinations × 5 zooms) × 2 scenarios + the panel and its 8 businesses
            for f in site.rglob("*.html"):
                for url in re.findall(r'(?:href|src|action)="(/[^"#?]*)', f.read_text()):
                    if url.startswith("/docs/"):          # the docs are built by scripts/build_docs.py (tests/test_docs.py)
                        continue
                    target = site / url.lstrip("/")
                    self.assertTrue((target / "index.html" if url.endswith("/") else target).exists(), (f, url))
            headers = (site / "_headers").read_text()
            for p in pages:
                self.assertEqual(headers.count(f"\n{p}\n") + headers.startswith(f"{p}\n"), 1, p)
            report = headers.split("/es/isp/report/\n", 1)[1].split("\n\n", 1)[0]
            self.assertIn("style-src 'unsafe-inline'", report)          # the report keeps its inline styles
            dash = headers.split("/es/isp/\n", 1)[1].split("\n\n", 1)[0]
            self.assertIn("style-src 'self';", dash)
            page = (site / "es" / "isp" / "index.html").read_text()
            self.assertIn("Probá otra situación", page)
            self.assertIn('href="/docs/es/"', page)                    # the demo leads to the docs
            self.assertNotIn('http-equiv="refresh"', page)
            self.assertNotIn("report.pdf", page)
            hub = (site / "es" / "hub" / "index.html").read_text()
            self.assertIn('href="/es/hub/sites/1/"', hub)
            self.assertIn('href="/es/hub/"', page)
            self.assertNotIn('http-equiv="refresh"', hub)
            self.assertNotRegex(page + hub, r'<a href="/es/[a-z]+/"[^>]*></a>')      # every situation has a name
