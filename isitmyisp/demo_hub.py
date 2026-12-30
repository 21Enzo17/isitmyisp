"""The central panel's demo: invented businesses, each with its own synthetic monitor (demo.py).

Their reports go straight into the panel's database, in the same format a monitor sends. Two of them
stopped reporting a while ago. NOTHING here is a real business or a real measurement.
"""

from __future__ import annotations

import time
from pathlib import Path

from . import hubdetail, hubpush
from . import settings as settings_mod
from .demo import Simulator
from .hub import Sites, Watcher
from .store import Store

DARK = 25 * 60.0        # how long ago the quiet ones went quiet
# name, place, what's happening there now, an eventful day behind it (or a calm one), gone quiet
SITES = {
    "es": [("Farmacia Belgrano", "Centro", "healthy", True, False), ("Farmacia Belgrano", "Alto Comedero", "healthy", False, True),
           ("Estudio Contable Ríos", "", "isp", False, False), ("Ferretería El Tornillo", "", "wifi", False, False),
           ("Clínica San Roque", "Guardia", "healthy", False, True), ("Distribuidora Norte", "Depósito", "failover", False, False),
           ("Librería Punto y Coma", "", "healthy", False, False)],
    "en": [("Belgrano Pharmacy", "Downtown", "healthy", True, False), ("Belgrano Pharmacy", "East side", "healthy", False, True),
           ("Rivers Accounting", "", "isp", False, False), ("The Bolt Hardware", "", "wifi", False, False),
           ("San Roque Clinic", "Emergency", "healthy", False, True), ("Northern Supplies", "Warehouse", "failover", False, False),
           ("Semicolon Books", "", "healthy", False, False)],
}
# site number (as listed above): who to call, phone, notes. Invented, like everything here
CONTACTS = {2: {"es": ("Marta, encargada", "388 555-0142", "Cliente 40718 en Example ISP.\nEl monitor está en el rack del depósito."),
                "en": ("Marta, manager", "388 555-0142", "Customer 40718 at Example ISP.\nThe monitor is in the storeroom rack.")},
            3: {"es": ("Julio Ríos", "388 555-0177", "Cliente 51902 en Example ISP."),
                "en": ("Julio Rivers", "388 555-0177", "Customer 51902 at Example ISP.")},
            5: {"es": ("Guardia, mesa de entrada", "388 555-0119", ""), "en": ("Emergency, front desk", "388 555-0119", "")}}
SEEN = {5: "soporte"}
WAITING = {"es": "Panadería La Espiga", "en": "Golden Ear Bakery"}      # added, not connected yet


class HubDemo:
    def __init__(self, work: Path, lang: str = "en", hours: float = 24.0, detail: bool = True):
        """`detail`: with the measurements too, for each business's own dashboard (the static demo has none)."""
        self.detail = detail
        lang = lang if lang in SITES else "en"
        self.store = Store(Path(work) / "hub.db")
        self.store.set_settings({"_demo": True}, bump=False)
        settings_mod.save(self.store, {"lang": lang})
        self.sites = Sites(self.store)
        self.live: list[tuple[int, str, Simulator]] = []
        now = time.time()
        for k, (name, place, scenario, eventful, dark) in enumerate(SITES[lang]):
            site_id, _ = self.sites.add(name, place)
            if k + 1 in CONTACTS:
                self.sites.set_contact(site_id, *CONTACTS[k + 1][lang])
            sim = Simulator(Store(Path(work) / f"site{k}.db"), lang=lang, seed=7 + k, calm=not eventful)
            last = sim.history(hours, scenario, end=now - (DARK if dark else 0))
            sim.store.set_settings({"_demo": True}, bump=False)
            self._report(site_id, sim, last)
            if dark:
                sim.store.close()
            else:
                self.live.append((site_id, scenario, sim))
        self.sites.add(WAITING[lang])
        self.watcher = Watcher(self.sites, started=0)
        self.watcher.check(now)
        for k, who in SEEN.items():
            self.sites.set_seen(k, who, now - 600)

    def step(self, now: float | None = None) -> None:
        """One more window at every site that still reports."""
        now = now or time.time()
        for site_id, scenario, sim in self.live:
            sim.step(now, sim.scenario_state(scenario, now))
            self._report(site_id, sim, now)
        self.watcher.check(now)

    def _report(self, site_id: int, sim: Simulator, now: float) -> None:
        """What a monitor's Pusher does, without the network in between."""
        have = self.sites.record(site_id, hubpush.payload(sim.store, now, self.detail), now)
        if have:
            hubdetail.sync(sim.store, have, lambda body: self.sites.add_detail(site_id, body, now),
                           now=now + hubdetail.SETTLED_S, batches=None)

    def close(self) -> None:
        for _, _, sim in self.live:
            sim.store.close()
        self.store.close()
