"""Evidence report: one self-contained HTML file (inline CSS + SVG, no JS, no external assets).

Written for two readers at once:
  * you, in plain language: what happened and whose fault it was;
  * your ISP's support/NOC: timestamps, where loss starts, mtr captures, methodology.
Print it to PDF from any browser, or attach the HTML to your ticket.
"""

from __future__ import annotations

import html
import re
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import __version__
from .routes import change_line, diagnosis_lines
from .store import Capture, Incident, Store
from .texts import VERDICT, remote_summary
from .tunnels import find_drops, periodic_interval

ISP_CODES = ("access", "isp")
YOU_CODES = ("local", "loop", "saturation")   # your side: rules the ISP out
TUNNEL_COLORS = {"path_local": "#ef4444", "path_remote": "#64748b", "config": "#f59e0b", "unknown": "#94a3b8"}
COLORS = {   # the dashboard's palette: green fine, orange your side, red the ISP, slate others
    "ok": "#22c55e", "local": "#f59e0b", "access": "#ef4444", "isp": "#dc2626",
    "remote": "#64748b", "dns": "#2563eb", "no_data": "#cbd5e1", "saturation": "#f97316", "loop": "#d97706",
}
MARK = ('<svg class="mark" viewBox="0 0 64 64" aria-hidden="true"><path d="M17 32H24.5M39.5 32H47" stroke="#525d73" '
        'stroke-width="4" stroke-linecap="round" fill="none"/><circle cx="32" cy="32" r="12" fill="#3b82f6" opacity=".22"/>'
        '<circle cx="11" cy="32" r="6" fill="none" stroke="#525d73" stroke-width="4"/><circle cx="53" cy="32" r="6" '
        'fill="none" stroke="#525d73" stroke-width="4"/><circle cx="32" cy="32" r="7.5" fill="#3b82f6"/></svg>')
ICON_OK = ('<svg class="ri" viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5" fill="none" '
           'stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>')
ICON_Q = ('<svg class="ri" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5" fill="none" '
          'stroke="currentColor" stroke-width="2"/><path d="M12 7.5v5.5M12 16.2v.2" stroke="currentColor" '
          'stroke-width="2.2" stroke-linecap="round"/></svg>')

R = {
    "en": {
        "title": "Connection evidence report",
        "plural": lambda n: {"incidents": "incident" if n == 1 else "incidents", "were": "was" if n == 1 else "were"},
        "period": "Period", "generated": "Generated", "isp": "ISP", "connection": "Measured over",
        "wifi": "Wi-Fi", "cable": "cable", "cgnat": "CGNAT", "yes": "yes", "no": "no",
        "measured": "Time measured", "healthy": "Healthy", "incidents": "Incidents",
        "sum_title": "Summary for you",
        "fig_ok": "Worked fine", "fig_cuts": "Outages", "fig_open": "Problems while open", "fig_speed": "Speed",
        "fig_speed_v": "{pct} of your plan",
        "cmp": "The {span} before: {n} outages, {dur} with problems, working fine {pct} of the time.",
        "cmp_better": "This period was better.", "cmp_worse": "This period was worse.", "cmp_same": "About the same as before.",
        "top_title": "The outages that hit you most", "top_open": " ({dur} while open)", "top_closed": " (while closed)",
        "who": {"isp": "in your ISP's network", "you": "on your side", "other": "on other sites or DNS"},
        "times": ("time", "times"),
        "dev_line": "{name} stopped answering {n} {times} ({dur} in total) while your network was fine: it was the device.",
        "svc_line": "{name} was unreachable {n} {times} ({dur} in total) while your internet was fine: it was that service.",
        "todo_title": "What to do.",
        "todo_isp": "There were {k} {cortes} inside your ISP's network. Tell their support: the technical annex opens with a message ready to send, and has the evidence.",
        "todo_home": "Most problems were on your side (Wi-Fi, network or router): check that equipment and its cabling before calling your ISP.",
        "todo_other": "The problems were in single sites or services, not in your ISP: there's nothing to tell them.",
        "todo_none": "Nothing to do: your connection worked fine.",
        "remote_line": "Only some destinations failed {n} {times}: your connection was fine (details in the annex).",
        "annex_title": "Technical annex",
        "annex_sub": "For your ISP's support and NOC: the detail of every incident, the charts, and the mtr captures.",
        "calls_more": "and {n} shorter periods.",
        "days": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
        "months": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
        "degraded": "Time with problems", "peak": "Worst loss", "open_tile": "Problems while open",
        "open_line": "Business hours: {open} open in this period, {bad} of it with problems ({pct}).",
        "open_inc": "{dur} while open", "closed_inc": "while closed",
        "hero_none": "No incidents in this period. Your connection was healthy {pct} of the time measured.",
        "hero_some": "{n} {incidents}, {dur} in total. {k} of them {were} inside your ISP's network.",
        "hero_home": "Most problems ({k} of {n}) were on your side (Wi-Fi, LAN or your router), not your ISP's.",
        "by_segment": "Where the problems were",
        "seg": {"local": "Your side (Wi-Fi, LAN, router)", "access": "ISP access network",
                "isp": "ISP backbone / upstream", "remote": "Remote destinations only", "dns": "DNS resolver",
                "saturation": "Link full: your own traffic",
                "loop": "Loop or broadcast storm on your LAN"},
        "count": "Count", "duration": "Duration",
        "daily": "Availability day by day", "daily_hint": "Out of each day's measured time: how much of it your internet worked, and how much of it the ISP's network had no trouble.", "col_day": "Day", "col_internet": "Your internet", "col_isp": "ISP network", "col_down": "Without internet", "col_cause": "Mostly", "not_measured": "Not measured", "partial": "partial", "seg_other": {"no_data": "No measurement", "stale": "No measurement"},
        "timeline": "Timeline", "status": "Status per window", "loss_chart": "Packet loss to the internet (%)",
        "lat_chart": "Latency to the internet (median, ms)",
        "legend": {"ok": "healthy", "local": "your side", "access": "ISP access", "isp": "ISP backbone",
                   "remote": "remote", "dns": "DNS", "saturation": "link full (yours)", "loop": "LAN loop",
                   "no_data": "not measuring (start-up, re-discovery, settings change)"},
        "routes": "Path changes", "routes_intro": "Times your ISP moved your traffic to another path. "
        "Latency is the median in the hour before and since then.", "routes_what": "What changed", "routes_lat": "Latency",
        "incident_list": "Incidents", "start": "Start", "end": "End", "where": "Where", "evidence": "Evidence",
        "ongoing": "ongoing", "capture": "mtr",
        "message": "Message for your ISP",
        "message_hint": "Copy and paste this into your support ticket. It only includes incidents inside the ISP's network.",
        "doc_title": "Checked on the customer side",
        "doc_intro": "What isitmyisp checked in the customer's own network ({when}), so it can be ruled out before looking at the ISP.",
        "doc_status": {"ok": "Fine", "warn": "Look at it", "bad": "Wrong", "skip": "Not measured"},
        "dc_title": "Tested from {n} devices", "dc_title_1": "Tested from 1 device",
        "dc_intro": "Checks run from the customer's own PCs and phones, compared with the probe in the same minutes.",
        "msg_none": "In this period there were no incidents attributable to the ISP's network.",
        "msg_intro": ("Hello. Between {start} and {end} my connection had {n} {incidents} that the evidence places "
                      "in your network, {dur} in total. They were measured continuously from my premises with isitmyisp: "
                      "loss was confirmed with both ICMP and TCP, several independent destinations were affected at once, "
                      "my own network (router and LAN) answered normally at the same time{sat}, and an mtr was captured "
                      "during each incident."),
        "msg_sat": ", and my link usage read from my router was below {pct}% of the contracted speed",
        "msg_item": "- {start} to {end} ({dur}): {where}{hop}.",
        "intermittent": "intermittent: dropped and came back {n} times",
        "msg_hop": "; loss starts at hop {i} ({host}{asn})",
        "msg_outro": "Full report with every capture attached. Please escalate it to your network team.",
        "appendix": "Technical appendix: mtr captures",
        "appendix_none": "No captures in this period.",
        "hop": "Hop", "host": "Host", "loss": "Loss", "avg": "Avg", "result": "Result", "asn": "AS",
        "st": {"ok": "ok", "real_loss": "REAL LOSS", "icmp_deprioritized": "ignored: ICMP deprioritized",
               "no_reply": "no reply"},
        "cap_ok": "Destination reached with {l}% loss.",
        "cap_bad": "Real loss of {l}% to the destination, starting at hop {h} ({host}).",
        "cap_err": "Capture failed: {e}",
        "method": "Methodology",
        "method_items": [
            "Every few seconds the monitor pings your router(s), your ISP's first hop and three public anchors "
            "(1.1.1.1, 8.8.8.8, 9.9.9.9), opens TCP connections to port 443 of the anchors and queries your DNS resolvers.",
            "Loss counts only when it is statistically significant (95% Wilson interval above 1.5%). Latency is "
            "compared with each target's own baseline.",
            "An anchor is considered affected only if ICMP and TCP agree, so routers that deprioritize ICMP are not "
            "mistaken for loss.",
            "An incident opens after two consecutive bad windows and closes after two good ones.",
            "In mtr captures, loss on an intermediate hop is only real if it persists to the destination.",
            "A verdict places the problem in a segment of the path; it is strong evidence, not legal proof. Each "
            "ISP-side incident lists what the evidence rules out and what it cannot.",
        ],
        "tunnels": "Tunnels",
        "tun_cause": {"path_local": "Loss on your connection", "path_remote": "Far site or path to it",
                      "config": "Tunnel configuration (path was clean)", "unknown": "Undetermined (far end filters ICMP)"},
        "tun_none": "No tunnel drops in this period.",
        "tun_unstable": "Instability inside the tunnels",
        "tun_unstable_intro": ("Every drop inside a tunnel, even one too short to count as an outage. Many drops close "
                               "together make an unstable stretch, with its likely cause."),
        "tun_drops": "Drops", "tun_micro": "Too short for an outage", "tun_unstable_for": "Unstable for",
        "tun_likely": "Likely cause",
        "speed": "Measured speed",
        "speed_plan": "Contracted: {down} Mbps down / {up} Mbps up. ",
        "speed_intro": ("Each test's best figure, from speed.cloudflare.com and, when on, M-Lab and your own iperf3 servers "
                        "(a server can only measure less than the line, never more). A test over Wi-Fi measures the Wi-Fi as well."),
        "speed_down": "Download", "speed_up": "Upload", "speed_loaded": "Latency under load", "speed_via": "Measured over",
        "speed_wifi": "Wi-Fi", "speed_cable": "cable",
        "sw_title": "Inside and outside the ISP",
        "sw_intro": ("Each test also measured iperf3 servers chosen by the user, each one marked inside or outside the ISP's "
                     "network by its autonomous system (ASN): comparing both shows whether the limit is the access or the ISP's exit."),
        "sw_server": "Server", "sw_side": "Where",
        "sw_exits": "In {n} of {m} tests the ISP's exit was the bottleneck.",
        "back": "Back to the dashboard", "pdf_dl": "Download PDF",
        "demo_banner": "Synthetic demo data: this is not a measurement of any real network and is not evidence.",
        "demo_page": "SYNTHETIC DEMO DATA - NOT EVIDENCE",
        "calls": "Call quality",
        "calls_fit": "Fit for calls {pct} of the time measured. Periods when it wasn't:",
        "calls_all_fit": "Calls would have sounded acceptable or better the whole time.",
        "calls_worst_col": "Worst MOS",
        "calls_method": "Estimated with the ITU-T G.107 E-model (G.711 with loss concealment) from latency, jitter and loss; fit for calls means R >= 70 (MOS 3.6). It is an estimate from ping, not a measured call.",
        "failover": "Backup link in use",
        "fo_intro": "During these periods your router sent the traffic through the backup link because the main ISP was down or failing ({dur} in total). Measurements in those periods describe the backup link.",
        "fo_col": "Went out through",
        "services": "Your services: it wasn't your internet",
        "svc_intro": "These services were unreachable while your own connection was healthy: the problem was on their side.",
        "svc_col": "Service",
        "devices": "Devices on your network",
        "dev_intro": "These devices stopped answering while your router and your network were fine: the problem was the device itself (power, cable, Wi-Fi or the device). Not your ISP.",
        "dev_col": "Device",
        "tun_periodic": ("{name}: drops repeat every {every} with a clean path. That is the fingerprint of "
                         "mismatched IKE/IPsec lifetimes or rekey timers between both ends: compare them."),
        "tun_config_hint": ("{name}: {k} drop(s) happened while the path outside the tunnel was clean. Check DPD "
                            "timeouts, IKE/IPsec lifetimes, NAT-T and MTU/MSS on both ends."),
        "footer": "Generated by isitmyisp {v} · open source · times shown in {tz}",
        "no_data": "No measurements in this period. Run `isitmyisp monitor` first.",
        "no_data_range": "No measurements in this period. Measurements go from {first} to {last}.",
    },
    "es": {
        "title": "Informe de evidencia de conexión",
        "plural": lambda n: {"incidents": "incidente" if n == 1 else "incidentes", "were": "fue" if n == 1 else "fueron"},
        "period": "Período", "generated": "Generado", "isp": "ISP", "connection": "Medido por",
        "wifi": "Wi-Fi", "cable": "cable", "cgnat": "CGNAT", "yes": "sí", "no": "no",
        "measured": "Tiempo medido", "healthy": "Sana", "incidents": "Incidentes",
        "sum_title": "Resumen para vos",
        "fig_ok": "Funcionó bien", "fig_cuts": "Cortes", "fig_open": "Problemas en horario", "fig_speed": "Velocidad",
        "fig_speed_v": "{pct} de lo contratado",
        "cmp": "Los {span} anteriores: {n} cortes, {dur} con problemas, funcionó bien el {pct} del tiempo.",
        "cmp_better": "Este período fue mejor.", "cmp_worse": "Este período fue peor.", "cmp_same": "Parecido al anterior.",
        "top_title": "Los cortes que más te afectaron", "top_open": " ({dur} con el local abierto)", "top_closed": " (con el local cerrado)",
        "who": {"isp": "en la red de tu ISP", "you": "de tu lado", "other": "en otros sitios o DNS"},
        "times": ("vez", "veces"),
        "dev_line": "{name} dejó de responder {n} {times} ({dur} en total) mientras tu red andaba: era el aparato.",
        "svc_line": "{name} no respondió {n} {times} ({dur} en total) mientras tu internet andaba: era ese servicio.",
        "todo_title": "Qué hacer.",
        "todo_isp": "Hubo {k} {cortes} dentro de la red de tu ISP. Avisale a su soporte: el anexo técnico empieza con un mensaje listo para mandar, y tiene la evidencia.",
        "todo_home": "La mayoría de los problemas fueron de tu lado (Wi-Fi, red o router): revisá esos equipos y su cableado antes de llamar a tu ISP.",
        "todo_other": "Los problemas fueron en sitios o servicios puntuales, no en tu ISP: no hay nada que avisarle.",
        "todo_none": "Nada que hacer: tu conexión anduvo bien.",
        "remote_line": "Solo fallaron algunos destinos {n} {times}: tu conexión anduvo bien (el detalle está en el anexo).",
        "annex_title": "Anexo técnico",
        "annex_sub": "Para el soporte y el NOC de tu ISP: el detalle de cada incidente, los gráficos y las capturas de mtr.",
        "calls_more": "y {n} períodos más cortos.",
        "days": ("lun", "mar", "mié", "jue", "vie", "sáb", "dom"),
        "months": ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"),
        "degraded": "Tiempo con problemas", "peak": "Peor pérdida", "open_tile": "Problemas en horario",
        "open_line": "Horario de atención: {open} abierto en este período, {bad} de eso con problemas ({pct}).",
        "open_inc": "{dur} en horario", "closed_inc": "fuera de horario",
        "hero_none": "Sin incidentes en este período. Tu conexión estuvo sana el {pct} del tiempo medido.",
        "hero_some": "{n} {incidents}, {dur} en total. {k} {were} dentro de la red de tu ISP.",
        "hero_home": "La mayoría de los problemas ({k} de {n}) fueron de tu lado (Wi-Fi, LAN o tu router), no de tu ISP.",
        "by_segment": "Dónde estuvieron los problemas",
        "seg": {"local": "Tu lado (Wi-Fi, LAN, router)", "access": "Red de acceso del ISP",
                "isp": "Red troncal / salida del ISP", "remote": "Solo destinos remotos", "dns": "Servidor DNS",
                "saturation": "Enlace lleno: tu propio tráfico",
                "loop": "Loop o tormenta de broadcast en tu red"},
        "count": "Cantidad", "duration": "Duración",
        "daily": "Disponibilidad por día", "daily_hint": "Sobre el tiempo medido de cada día: cuánto funcionó tu internet y cuánto estuvo sin problemas la red del ISP.", "col_day": "Día", "col_internet": "Tu internet", "col_isp": "Red del ISP", "col_down": "Sin internet", "col_cause": "Sobre todo", "not_measured": "Sin medir", "partial": "parcial", "seg_other": {"no_data": "Sin medición", "stale": "Sin medición"},
        "timeline": "Línea de tiempo", "status": "Estado por ventana", "loss_chart": "Pérdida de paquetes hacia internet (%)",
        "lat_chart": "Latencia hacia internet (mediana, ms)",
        "legend": {"ok": "sana", "local": "tu lado", "access": "acceso ISP", "isp": "troncal ISP",
                   "remote": "remoto", "dns": "DNS", "saturation": "enlace lleno (tuyo)", "loop": "loop en tu red",
                   "no_data": "sin medir (arranque, redescubrimiento, cambio de configuración)"},
        "routes": "Cambios de camino", "routes_intro": "Las veces que tu proveedor movió tu tráfico por otro camino. "
        "La latencia es la mediana de la hora anterior y la de después.", "routes_what": "Qué cambió", "routes_lat": "Latencia",
        "incident_list": "Incidentes", "start": "Inicio", "end": "Fin", "where": "Dónde", "evidence": "Evidencia",
        "ongoing": "en curso", "capture": "mtr",
        "message": "Mensaje para tu ISP",
        "message_hint": "Copialo y pegalo en tu reclamo. Solo incluye los incidentes dentro de la red del ISP.",
        "doc_title": "Revisado del lado del cliente",
        "doc_intro": "Lo que isitmyisp revisó en la red del propio cliente ({when}), para descartarlo antes de mirar al ISP.",
        "doc_status": {"ok": "Bien", "warn": "Para mirar", "bad": "Mal", "skip": "Sin medir"},
        "dc_title": "Probado desde {n} equipos", "dc_title_1": "Probado desde 1 equipo",
        "dc_intro": "Chequeos hechos desde las PC y los celulares del propio cliente, comparados con la sonda en los mismos minutos.",
        "msg_none": "En este período no hubo incidentes atribuibles a la red del ISP.",
        "msg_intro": ("Hola. Entre el {start} y el {end} mi conexión tuvo {n} {incidents} que la evidencia ubica "
                      "en su red, {dur} en total. Los medí de forma continua desde mis instalaciones con isitmyisp: la "
                      "pérdida se confirmó por ICMP y por TCP, fallaban varios destinos independientes a la vez, mi propia "
                      "red (router y LAN) respondía normal al mismo tiempo{sat}, y se capturó un mtr durante cada incidente."),
        "msg_sat": ", y el uso de mi enlace leído de mi router estaba por debajo del {pct}% de la velocidad contratada",
        "msg_item": "- {start} a {end} ({dur}): {where}{hop}.",
        "intermittent": "intermitente: se cortó y volvió {n} veces",
        "msg_hop": "; la pérdida empieza en el salto {i} ({host}{asn})",
        "msg_outro": "Adjunto el informe completo con todas las capturas. Les pido que lo escalen al área de red.",
        "appendix": "Anexo técnico: capturas mtr",
        "appendix_none": "No hay capturas en este período.",
        "hop": "Salto", "host": "Host", "loss": "Pérdida", "avg": "Prom.", "result": "Resultado", "asn": "AS",
        "st": {"ok": "ok", "real_loss": "PÉRDIDA REAL", "icmp_deprioritized": "ignorado: ICMP despriorizado",
               "no_reply": "no responde"},
        "cap_ok": "El destino llega con {l}% de pérdida.",
        "cap_bad": "Pérdida real de {l}% hasta el destino, empezando en el salto {h} ({host}).",
        "cap_err": "La captura falló: {e}",
        "method": "Metodología",
        "method_items": [
            "Cada pocos segundos se hace ping a tu(s) router(s), al primer salto de tu ISP y a tres destinos públicos "
            "(1.1.1.1, 8.8.8.8, 9.9.9.9), se abren conexiones TCP al puerto 443 de esos destinos y se consultan tus DNS.",
            "La pérdida solo cuenta si es estadísticamente significativa (intervalo de Wilson al 95% por encima de 1,5%). "
            "La latencia se compara con la línea base propia de cada destino.",
            "Un destino se considera afectado solo si ICMP y TCP coinciden, así los routers que despriorizan ICMP "
            "no se confunden con pérdida.",
            "Un incidente se abre tras dos ventanas malas seguidas y se cierra tras dos buenas.",
            "En las capturas mtr, la pérdida en un salto intermedio solo es real si sigue hasta el destino.",
            "Un veredicto ubica el problema en un tramo del camino: es evidencia sólida, no una prueba legal. Cada "
            "incidente atribuido al ISP indica qué descarta la evidencia y qué no puede descartar.",
        ],
        "tunnels": "Túneles",
        "tun_cause": {"path_local": "Pérdida en tu conexión", "path_remote": "Sitio remoto o camino hacia él",
                      "config": "Configuración del túnel (camino limpio)", "unknown": "Indeterminado (el otro extremo filtra ICMP)"},
        "tun_none": "Sin caídas de túneles en este período.",
        "tun_unstable": "Inestabilidad dentro de los túneles",
        "tun_unstable_intro": ("Cada corte dentro de un túnel, aunque sea demasiado corto para contar como caída. Muchos "
                               "cortes seguidos son un tramo inestable, con su causa probable."),
        "tun_drops": "Cortes", "tun_micro": "Muy cortos para ser caída", "tun_unstable_for": "Inestable durante",
        "tun_likely": "Causa probable",
        "speed": "Velocidad medida",
        "speed_plan": "Contratado: {down} Mbps de bajada / {up} Mbps de subida. ",
        "speed_intro": ("La mejor cifra de cada prueba, entre speed.cloudflare.com y, si están activados, M-Lab y tus servidores "
                        "iperf3 (un servidor solo puede medir menos que la línea, nunca más). Una prueba por Wi-Fi mide también el Wi-Fi."),
        "speed_down": "Bajada", "speed_up": "Subida", "speed_loaded": "Latencia con carga", "speed_via": "Medido por",
        "speed_wifi": "Wi-Fi", "speed_cable": "cable",
        "sw_title": "Dentro y fuera del ISP",
        "sw_intro": ("Cada prueba midió también servidores iperf3 elegidos por el usuario, cada uno marcado dentro o fuera de la red "
                     "del ISP por su sistema autónomo (ASN): comparar los dos muestra si el límite es el acceso o la salida del ISP."),
        "sw_server": "Servidor", "sw_side": "Dónde",
        "sw_exits": "En {n} de {m} pruebas el cuello de botella fue la salida del ISP.",
        "back": "Volver al panel", "pdf_dl": "Descargar PDF",
        "demo_banner": "Datos sintéticos de demostración: no es una medición de ninguna red real ni sirve como evidencia.",
        "demo_page": "DATOS SINTÉTICOS DE DEMOSTRACIÓN - NO ES EVIDENCIA",
        "calls": "Calidad para llamadas",
        "calls_fit": "Apta para llamadas el {pct} del tiempo medido. Períodos en que no lo fue:",
        "calls_all_fit": "Las llamadas se habrían escuchado aceptable o mejor todo el tiempo.",
        "calls_worst_col": "Peor MOS",
        "calls_method": "Estimado con el modelo E de la UIT (G.107, G.711 con ocultamiento de pérdidas) a partir de latencia, jitter y pérdida; apta para llamadas significa R >= 70 (MOS 3,6). Es una estimación a partir de ping, no una llamada medida.",
        "failover": "Enlace de respaldo en uso",
        "fo_intro": "En estos períodos tu router mandó el tráfico por el enlace de respaldo porque el ISP principal estaba caído o fallando ({dur} en total). Las mediciones de esos períodos describen al respaldo.",
        "fo_col": "Salió por",
        "services": "Tus servicios: no era tu internet",
        "svc_intro": "Estos servicios no respondían mientras tu propia conexión andaba bien: el problema era de ellos.",
        "svc_col": "Servicio",
        "devices": "Dispositivos del local",
        "dev_intro": "Estos aparatos dejaron de responder mientras tu router y tu red andaban bien: el problema era el propio aparato (corriente, cable, Wi-Fi o el equipo). No tu ISP.",
        "dev_col": "Dispositivo",
        "tun_periodic": ("{name}: las caídas se repiten cada {every} con el camino limpio. Esa es la huella de "
                         "lifetimes o timers de rekey IKE/IPsec distintos en los dos extremos: comparalos."),
        "tun_config_hint": ("{name}: {k} caída(s) ocurrieron con el camino por fuera del túnel limpio. Revisá timeouts "
                            "de DPD, lifetimes IKE/IPsec, NAT-T y MTU/MSS en ambos extremos."),
        "footer": "Generado por isitmyisp {v} · código abierto · horarios en {tz}",
        "no_data": "No hay mediciones en este período. Corré `isitmyisp monitor` primero.",
        "no_data_range": "No hay mediciones en este período. Hay mediciones del {first} al {last}.",
    },
}


# ------------------------------------------------------------------ helpers

# Windows in which your internet worked: all fine, or only some destinations failing (that's on them,
# not on your connection). A DNS failure isn't here: with no resolver answering, nothing loads.
AVAILABLE = ("ok", "remote")
# Windows that say nothing about your internet: a speed test filling the link, or the monitor unable to
# measure at all (the computer unplugged, starting up). Neither healthy nor a problem: not measured time.
UNMEASURED = ("speedtest", "no_data")


def is_cut(code: str) -> bool:
    """Whether an incident with this code is time your internet didn't work."""
    return code not in AVAILABLE and code not in UNMEASURED


def availability(windows) -> float | None:
    """Share (0-100) of the measured time in which your internet worked; None if nothing was measured.
    `windows` are (ts, seconds, code) rows; UNMEASURED ones are neither available nor a problem."""
    measured = sum(w[1] for w in windows if w[2] not in UNMEASURED)
    return 100 * sum(w[1] for w in windows if w[2] in AVAILABLE) / measured if measured else None


def fmt_pct(p: float | None) -> str:
    return f"{p:.1f}%" if p is not None else "—"


def union(incidents, start: float, end: float) -> list[tuple[float, float]]:
    """The stretches with at least one problem, clipped to [start, end]: overlapping incidents count once."""
    spans = sorted((max(i.opened, start), min(i.closed or end, end)) for i in incidents)
    out: list[list[float]] = []
    for a, b in spans:
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


@dataclass
class Day:
    """One calendar day (local time) of availability: over the measured time only."""
    start: float
    end: float
    measured: float = 0.0
    internet: float | None = None      # % of the measured time your internet worked (see availability())
    isp: float | None = None           # % of it without trouble in the ISP's network (access/isp windows)
    down: float = 0.0                  # seconds your internet didn't work
    culprit: str | None = None         # the code with most of that time
    partial: bool = False              # measured for less than the day (or the part of it already gone)
    before: bool = False               # before measuring began: not a gap, there was nothing yet


def _midnight(ts: float, days: int = 0) -> float:
    d = date.fromtimestamp(ts) + timedelta(days=days)
    return datetime(d.year, d.month, d.day).timestamp()   # local midnight, right across DST changes


def daily(store: Store, start: float, end: float) -> list[Day]:
    """Availability day by day for the days touching [start, end], oldest first. A window counts on
    the day its middle fell on."""
    first = store.first_and_last_window()[0]
    windows = [w for w in store.windows_between(_midnight(start), end) if w[0] - w[1] / 2 >= _midnight(start)]
    out, a, i = [], _midnight(start), 0
    while a < end:
        b = _midnight(a, 1)
        day = Day(a, b, before=first is None or b <= first - 1)
        mine = []
        while i < len(windows) and windows[i][0] - windows[i][1] / 2 < b:
            mine.append(windows[i])
            i += 1
        day.before = day.before and not mine    # the first window's middle can fall on the day before its end
        bad: dict[str, float] = defaultdict(float)
        for _, s, code in mine:
            if code not in UNMEASURED:
                day.measured += s
                if code not in AVAILABLE:
                    bad[code] += s
        if day.measured:
            day.internet = availability(mine)
            day.isp = 100 * (day.measured - sum(bad.get(c, 0) for c in ISP_CODES)) / day.measured
            day.down = sum(bad.values())
            day.culprit = max(bad, key=bad.get) if bad else None
            day.partial = day.measured < .9 * (min(b, end) - max(a, first or a))
            day.partial |= first is not None and first > a + 600    # measuring began that day
        out.append(day)
        a = b
    return out


def _day(ts: float, t: dict) -> str:
    lt = time.localtime(ts)
    return f"{t['days'][lt.tm_wday]} {lt.tm_mday} {t['months'][lt.tm_mon - 1]}"


def _tint(hex_color: str, amount: float) -> str:
    """hex_color mixed with white (amount = share of the colour), resolved here so the PDF engine needs no color-mix()."""
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{round(255 - (255 - c) * amount):02x}" for c in (r, g, b))


def _hero(color: str, text: str) -> str:
    return (f'<div class="hero" style="--c:{color};--ct:{_tint(color, .09)};--cb:{_tint(color, .3)}">'
            f'{_e(text)}</div>')


def _e(s: object) -> str:
    return html.escape(str(s))


def _dt(ts: float, with_date: bool = True) -> str:
    return time.strftime("%Y-%m-%d %H:%M" if with_date else "%H:%M", time.localtime(ts))


def _dt_html(ts: float) -> str:
    """Date on top (small), time below: fits narrow table columns."""
    lt = time.localtime(ts)
    return f'<small>{time.strftime("%Y-%m-%d", lt)}</small><br>{time.strftime("%H:%M", lt)}'


def fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min" + (f" {s} s" if s and m < 10 else "")
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(h, 24)
    return f"{d} d {h} h" if h else f"{d} d"


def _anchor_series(samples: list[dict]) -> list[tuple[float, float, float | None]]:
    """[(ts, mean loss % across anchors, median latency)] per window."""
    by_ts: dict[float, list[dict]] = defaultdict(list)
    for s in samples:
        by_ts[s["ts"]].append(s)
    out = []
    for ts in sorted(by_ts):
        rows = [r for r in by_ts[ts] if r["sent"]]
        if not rows:
            continue
        loss = statistics.fmean(100.0 * (r["sent"] - r["received"]) / r["sent"] for r in rows)
        lats = [r["rtt_median"] for r in rows if r["rtt_median"] is not None]
        out.append((ts, loss, statistics.median(lats) if lats else None))
    return out


def _downsample(points: list[tuple], buckets: int) -> list[tuple]:
    if len(points) <= buckets:
        return points
    size = len(points) / buckets
    out = []
    for i in range(buckets):
        chunk = points[int(i * size):int((i + 1) * size)] or [points[-1]]
        ts = chunk[len(chunk) // 2][0]
        loss = max(p[1] for p in chunk)  # keep spikes visible
        lats = [p[2] for p in chunk if p[2] is not None]
        out.append((ts, loss, statistics.median(lats) if lats else None))
    return out


# ------------------------------------------------------------------ SVG charts

W, PAD_L, PAD_R = 920, 46, 12


def _x(ts: float, start: float, end: float) -> float:
    return PAD_L + (ts - start) / max(1.0, end - start) * (W - PAD_L - PAD_R)


def _time_axis(start: float, end: float, y: float) -> str:
    """Interior ticks only (edges would collide with neighbours). Dates appear when the span is long."""
    span = end - start
    long_span = span > 86400 * 1.5
    ticks = 6
    parts = []
    for i in range(1, ticks):
        ts = start + span * i / ticks
        label = time.strftime("%m-%d %H:%M" if long_span else "%H:%M", time.localtime(ts))
        parts.append(f'<text x="{_x(ts, start, end):.1f}" y="{y}" text-anchor="middle" class="axis">{_e(label)}</text>')
    return "".join(parts)


def svg_status_strip(windows: list[tuple[float, float, str]], start: float, end: float,
                     labels: dict[str, str] | None = None) -> str:
    """Verdict per window. `labels` (code -> text) adds a hover tooltip to every stretch, no JS needed."""
    h = 26
    # Merge consecutive windows with the same verdict into one rectangle (a day is ~2,880 windows).
    runs: list[list] = []  # [begin, end, code]
    for ts, secs, code in windows:
        begin = ts - secs
        if runs and 0 <= begin - runs[-1][1] <= secs:  # contiguous (small gaps are measurement overhead)
            if runs[-1][2] == code:
                runs[-1][1] = ts
                continue
            begin = runs[-1][1]
        runs.append([begin, ts, code])
    rects = []
    for begin, finish, code in runs:
        x0, x1 = _x(begin, start, end), _x(finish, start, end)
        tip = ""
        if labels:
            tip = (f'<title>{_e(_dt(begin, False))}–{_e(_dt(finish, False))} · '
                   f'{_e(labels.get(code, code))} ({fmt_duration(finish - begin)})</title>')
        rects.append(f'<rect x="{x0:.2f}" y="0" width="{max(0.6, x1 - x0):.2f}" height="{h}" '
                     f'fill="{COLORS.get(code, COLORS["no_data"])}">{tip}</rect>')
    if labels and "no_data" in labels:  # make the gaps explain themselves too
        rects.insert(0, f'<rect x="{PAD_L}" y="0" width="{W - PAD_L - PAD_R}" height="{h}" fill="transparent">'
                        f'<title>{_e(labels["no_data"])}</title></rect>')
    return (f'<svg viewBox="0 0 {W} {h + 18}" class="chart" role="img">'
            f'<rect x="{PAD_L}" y="0" width="{W - PAD_L - PAD_R}" height="{h}" fill="{COLORS["no_data"]}" opacity=".35"/>'
            + "".join(rects) + _time_axis(start, end, h + 14) + "</svg>")


def svg_line(points: list[tuple[float, float]], start: float, end: float, color: str,
             y_max: float | None = None, unit: str = "") -> str:
    h, top, bottom = 120, 8, 20
    if not points:
        return ""
    ymax = y_max or max(1.0, max(p[1] for p in points) * 1.15)
    def y(v: float) -> float:
        return top + (1 - min(v, ymax) / ymax) * (h - top - bottom)
    grid = []
    for frac in (0, 0.5, 1):
        val = ymax * frac
        grid.append(f'<line x1="{PAD_L}" x2="{W - PAD_R}" y1="{y(val):.1f}" y2="{y(val):.1f}" class="grid"/>'
                    f'<text x="{PAD_L - 6}" y="{y(val) + 4:.1f}" text-anchor="end" class="axis">'
                    f'{val:.{0 if ymax >= 10 else 1}f}{unit}</text>')
    pts = " ".join(f"{_x(ts, start, end):.1f},{y(v):.1f}" for ts, v in points)
    area = f"{_x(points[0][0], start, end):.1f},{y(0):.1f} {pts} {_x(points[-1][0], start, end):.1f},{y(0):.1f}"
    return (f'<svg viewBox="0 0 {W} {h}" class="chart" role="img">' + "".join(grid)
            + f'<polygon points="{area}" fill="{color}" opacity=".12"/>'
            + f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="1.6" stroke-linejoin="round"/>'
            + _time_axis(start, end, h - 4) + "</svg>")


# ------------------------------------------------------------------ report

EVIDENCE_ES = [
    ("your network: OK at the same time (your router answered)", "tu red: bien al mismo tiempo (tu router respondió)"),
    ("home router", "tu router"), ("ISP first hop", "primer salto del ISP"),
    ("% loss", "% de pérdida"), ("latency", "latencia"), ("vs usual", "vs. habitual"),
    ("your internet: OK at the same time", "tu internet: bien al mismo tiempo"), ("checks failed", "chequeos fallidos"),
    ("DNS failure", "falla de DNS"), ("timeout", "sin respuesta (timeout)"), ("connection refused", "conexión rechazada"),
    ("TLS error", "error de TLS"), ("connection dropped", "se cortó la conexión"),
    ("network unreachable", "red inalcanzable"), ("network error", "error de red"), ("through the tunnel", "por dentro del túnel"), ("outside the tunnel", "por fuera del túnel"),
    ("never answers ICMP", "nunca responde ICMP"), ("all anchors degraded (worst", "todos los destinos afectados (peor"),
    ("duplicate replies (DUP) out of", "respuestas duplicadas (DUP) de"), ("gateway ping", "ping al gateway"),
    ("broadcast on your network card", "broadcast en tu placa de red"), ("broadcast on your router", "broadcast en tu router"),
    ("packets/s", "paquetes/s"), ("(usual", "(habitual"), ("gateway MAC changed", "la MAC del gateway cambió"),
    (" times:", " veces:"), ("no reply to ping", "no responde ping"), ("provider: ", "proveedor: "),
    ("the path to the far site changed just before it started", "el camino al otro sitio cambió justo antes de que empezara"),
    (": OK", ": bien"),
]


# what older versions stored as a service's reason: a Python class name, said now in plain words
_LEGACY_REASON = re.compile(r"(?<=: )(RemoteDisconnected|ConnectionResetError|ConnectionAbortedError|BrokenPipeError"
                            r"|IncompleteRead|OSError|ValueError|URLError|[A-Z]\w*(?:Error|Exception))(?= \(|$)")


def _legacy_reason(m: re.Match) -> str:
    name = m.group(1)
    return ("connection dropped" if name in ("RemoteDisconnected", "ConnectionResetError", "ConnectionAbortedError",
                                             "BrokenPipeError", "IncompleteRead") else "network error")


# whole sentences, whose words change places (tunnels.instability_details)
_EVIDENCE_ES_RE = [
    (re.compile(r"^(\d+) drops inside the tunnel since the stretch started"), r"\1 cortes dentro del túnel desde que empezó"),
    (re.compile(r", (\d+) too short to count as an outage"), r", \1 demasiado cortos para contar como caída"),
    (re.compile(r"^they repeat every (.+?) \(within 10%\)"), r"se repiten cada \1 (con 10% de margen)"),
    (re.compile(r"\(outside the tunnel\): clean during (\d+) of them"), r"(por fuera del túnel): sin pérdida en \1 de ellos"),
    (re.compile(r"\(outside the tunnel\): losing too during (\d+) of them"), r"(por fuera del túnel): también con pérdida en \1 de ellos"),
    (re.compile(r"never answers ping outside the tunnel"), "nunca responde ping por fuera del túnel"),
]


def localize_evidence(line: str, lang: str) -> str:
    line = _LEGACY_REASON.sub(_legacy_reason, line)
    if lang == "es":
        for pattern, es in _EVIDENCE_ES_RE:
            line = pattern.sub(es, line)
        for en, es in EVIDENCE_ES:
            line = line.replace(en, es)
    return line


def describe_link(link: dict | None) -> str:
    if not link:
        return ""
    def part(mbps, pct):
        return f"{mbps:.0f} Mbps" + (f" ({pct:.0f}%)" if pct is not None else "")
    return f"↓ {part(link['down_mbps'], link.get('down_pct'))} · ↑ {part(link['up_mbps'], link.get('up_pct'))}"


def ruled_out_html(inc: Incident, lang: str) -> str:
    """'What the evidence rules out / can't rule out' for ISP-side incidents."""
    from .texts import NOT_RULED, RULED
    d = inc.details or {}
    if inc.code not in ISP_CODES or not d:
        return ""
    link = d.get("link") or {}
    ok = [RULED[lang][c].format(link=describe_link(link), cpu=link.get("cpu_pct", "?"))
          for c in d.get("ruled_out", []) if c in RULED[lang]]
    no = [NOT_RULED[lang][c] for c in d.get("not_ruled_out", []) if c in NOT_RULED[lang]]
    out = ""
    if ok:
        out += '<div class="ruled">' + "".join(f"<div>{ICON_OK}{_e(x)}</div>" for x in ok) + "</div>"
    if no:
        out += '<div class="notruled">' + "".join(f"<div>{ICON_Q}{_e(x)}</div>" for x in no) + "</div>"
    return out


def compress_evidence(lines: list[str]) -> list[str]:
    """'1.1.1.1: 33.3% loss (5/15)', '8.8.8.8: 33.3% loss (5/15)' -> '1.1.1.1, 8.8.8.8: 33.3% loss (5/15)'."""
    groups: dict[str, list[str]] = {}
    order: list[str] = []
    for line in lines:
        target, sep, why = line.partition(": ")
        key = why if sep and " " not in target else line
        if key not in groups:
            groups[key], _ = [], order.append(key)
        if sep and " " not in target:
            groups[key].append(target)
    return [f"{', '.join(groups[k])}: {k}" if groups[k] else k for k in order]


def _capture_summary(c: Capture, t: dict) -> tuple[int | None, str, str]:
    """(hop index where loss starts, host, asn text) for the ISP message."""
    d = c.data
    i = d.get("loss_starts_at")
    if i is None:
        return None, "", ""
    hop = next((h for h in d.get("hops", []) if h["index"] == i), None)
    if not hop:
        return None, "", ""
    asn_txt = f", {hop['asn']} {hop['as_name']}" if hop.get("asn") else ""
    return i, hop["host"], asn_txt


def _capture_table(c: Capture, t: dict) -> str:
    d = c.data
    head = f'<h3 id="cap-{c.id}">{_e(t["capture"])} → {_e(c.target)} · {_e(_dt(c.ts))}</h3>'
    if "error" in d:
        return head + f'<p class="muted">{_e(t["cap_err"].format(e=d["error"]))}</p>'
    rows = []
    for h in d.get("hops", []):
        cls = {"real_loss": "bad", "icmp_deprioritized": "muted", "no_reply": "muted"}.get(h["status"], "")
        asn = f'{h["asn"]} {h["as_name"] or ""}' if h.get("asn") else ""
        rows.append(f'<tr class="{cls}"><td>{h["index"]}</td><td class="mono">{_e(h["host"])}</td>'
                    f'<td class="num">{h["loss"]:.1f}%</td><td class="num">{h["avg"]:.1f} ms</td>'
                    f'<td>{_e(t["st"].get(h["status"], h["status"]))}</td><td>{_e(asn)}</td></tr>')
    if d.get("loss_starts_at") is not None:
        hop = next((h for h in d["hops"] if h["index"] == d["loss_starts_at"]), {"host": "?"})
        verdict = t["cap_bad"].format(l=d["destination_loss"], h=d["loss_starts_at"], host=hop["host"])
    else:
        verdict = t["cap_ok"].format(l=d.get("destination_loss", 0))
    return (head + f'<div class="tscroll"><table class="mtr"><thead><tr><th>{t["hop"]}</th><th>{t["host"]}</th><th>{t["loss"]}</th>'
            f'<th>{t["avg"]}</th><th>{t["result"]}</th><th>{t["asn"]}</th></tr></thead><tbody>'
            + "".join(rows) + f'</tbody></table></div><p class="verdict-line">{_e(verdict)}</p>')


def tunnel_section(incidents: list[Incident], t: dict, now: float) -> str:
    parts = [f'<h2>{_e(t["tunnels"])}</h2>']
    if not incidents:
        return parts[0] + f'<p class="muted">{_e(t["tun_none"])}</p>'
    by_tunnel: dict[str, list[Incident]] = defaultdict(list)
    for inc in incidents:
        by_tunnel[inc.tunnel or "?"].append(inc)
    hints = []
    rows = []
    for name, incs in by_tunnel.items():
        agg: dict[str, list[Incident]] = defaultdict(list)
        for inc in incs:
            agg[inc.code].append(inc)
        for code, group in agg.items():
            color = TUNNEL_COLORS.get(code, "#9aa0a6")
            rows.append(f'<tr><td>{_e(name)}</td><td><span class="dot" style="background:{color}"></span>'
                        f'{_e(t["tun_cause"].get(code, code))}</td><td class="num">{len(group)}</td>'
                        f'<td class="num">{fmt_duration(sum(i.duration(now) for i in group))}</td></tr>')
        config = [i.opened for i in agg.get("config", [])]
        every = periodic_interval(config)
        if every:
            hints.append(t["tun_periodic"].format(name=name, every=fmt_duration(every)))
        elif config:
            hints.append(t["tun_config_hint"].format(name=name, k=len(config)))
    parts.append(f'<table><thead><tr><th></th><th></th><th class="num">{t["count"]}</th>'
                 f'<th class="num">{t["duration"]}</th></tr></thead><tbody>{"".join(rows)}</tbody></table>')
    parts += [f'<p class="verdict-line">{_e(h)}</p>' for h in hints]
    return "".join(parts)


def unstable_section(store: Store, names: list[str], start: float, end: float, t: dict, lang: str,
                     now: float) -> str:
    """Per tunnel: drops in the period (incident or not), how long it was unstable and why (#99)."""
    unstable = store.incidents_between(start, end, scope="unstable")
    rows = []
    for name in names:
        drops = find_drops(store, name, start, min(end, now))
        mine = [i for i in unstable if i.scope == f"unstable:tunnel:{name}"]
        if not drops and not mine:
            continue
        span = sum(min(i.closed or now, end) - max(i.opened, start) for i in mine)
        codes = defaultdict(float)
        for i in mine:
            codes[i.code] += i.duration(now)
        cause = VERDICT[lang].get(max(codes, key=codes.get), "") if codes else "—"
        rows.append(f'<tr><td>{_e(name)}</td><td class="num">{len(drops)}</td>'
                    f'<td class="num">{sum(1 for d in drops if d.windows < 2)}</td>'
                    f'<td class="num">{fmt_duration(span) if mine else "—"}</td><td>{_e(cause)}</td></tr>')
    if not rows:
        return ""
    return (f'<h3>{_e(t["tun_unstable"])}</h3><p class="muted">{_e(t["tun_unstable_intro"])}</p>'
            f'<table><thead><tr><th></th><th class="num">{t["tun_drops"]}</th><th class="num">{t["tun_micro"]}</th>'
            f'<th class="num">{t["tun_unstable_for"]}</th><th>{t["tun_likely"]}</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


def isp_message(incidents: list[Incident], captures: dict[int, list[Capture]], t: dict,
                start: float, end: float, now: float, drops: dict[int, int] | None = None) -> str:
    isp = [i for i in incidents if i.code in ISP_CODES]
    if not isp:
        return t["msg_none"]

    total = sum(i.duration(now) for i in isp)
    sat_ok = all(i.details and "saturation" in i.details.get("ruled_out", []) for i in isp)
    from .classifier import CLEAN_LINK_PCT
    lines = [t["msg_intro"].format(start=_dt(start), end=_dt(end), n=len(isp), dur=fmt_duration(total),
                                 incidents=t["plural"](len(isp))["incidents"],
                                 sat=t["msg_sat"].format(pct=int(CLEAN_LINK_PCT)) if sat_ok else ""), ""]
    for inc in isp:
        hop_txt = ""
        for c in captures.get(inc.id, []):
            i, host, asn_txt = _capture_summary(c, t)
            if i is not None:
                hop_txt = t["msg_hop"].format(i=i, host=host, asn=asn_txt)
                break
        end_txt = _dt(inc.closed) if inc.closed else t["ongoing"]
        lines.append(t["msg_item"].format(start=_dt(inc.opened), end=end_txt, dur=fmt_duration(inc.duration(now)),
                                          where=t["seg"][inc.code]
                                          + (f' ({t["intermittent"].format(n=drops[inc.id])})' if (drops or {}).get(inc.id) else ""),
                                          hop=hop_txt))
    lines += ["", t["msg_outro"]]
    return "\n".join(lines)


CSS = """
:root { --ink:#0f172a; --ink2:#525d73; --muted:#6b7489; --line:#e4e8f0; --bg:#f5f7fb; --card:#ffffff; --soft:#f5f7fb;
        --blue:#2563eb; --good:#15803d; --warn:#b45309; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--ink);
       font: 14px/1.55 "IBM Plex Sans", -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
main { max-width: 1000px; margin: 28px auto; padding: 34px 38px 40px; background:var(--card); border:1px solid var(--line);
       border-radius:18px; box-shadow: 0 1px 2px rgba(16,24,40,.05), 0 2px 8px rgba(16,24,40,.05); }
header .brand { display:flex; align-items:center; gap:9px; font-weight:700; font-size:16px; letter-spacing:-.01em; color:var(--ink); }
header .mark { width:30px; height:30px; }
h1 { font-size: 27px; margin: 14px 0 10px; letter-spacing:-.02em; }
h2 { font-size: 18px; margin: 34px 0 12px; letter-spacing:-.01em; }
h3 { font-size: 14.5px; margin: 22px 0 6px; }
.meta { display:flex; flex-wrap:wrap; gap:6px 22px; color:var(--muted); font-size:13px; }
.meta b { color:var(--ink); font-weight:600; }
/* the verdict, with its colour as a dot, like the dashboard */
.hero { position:relative; margin:22px 0 8px; padding:16px 18px 16px 56px; border-radius:14px; font-size:16.5px; font-weight:600;
        background: var(--ct); border:1px solid var(--cb); }
.hero::before { content:""; position:absolute; left:18px; top:50%; width:22px; height:22px; margin-top:-11px; border-radius:50%;
                background:var(--c); border:5px solid var(--cb); box-sizing:content-box; margin-left:-5px; margin-top:-16px; }
.tiles { display:flex; flex-wrap:wrap; gap:12px; margin-top:16px; }
.tile { flex:1 1 140px; background:var(--soft); border:1px solid var(--line); border-radius:12px; padding:12px 14px; }
.tile .k { color:var(--ink2); font-size:12.5px; font-weight:500; }
.tile .v { font-size:22px; font-weight:700; letter-spacing:-.02em; font-variant-numeric: tabular-nums; margin-top:2px; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
th { color:var(--ink2); font-weight:600; font-size:12px; background:var(--soft); }
thead th:first-child { border-top-left-radius:8px; } thead th:last-child { border-top-right-radius:8px; }
td.num, th.num { text-align:right; font-variant-numeric: tabular-nums; }
td.num { white-space:nowrap; }
td.dt { text-align:right; font-variant-numeric: tabular-nums; line-height:1.3; }
td.dt small { color:var(--muted); }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size:12.5px; }
.dot { display:inline-block; width:10px; height:10px; border-radius:50%; margin-right:7px; vertical-align:-1px; }
.chart { width:100%; height:auto; display:block; margin:4px 0 2px; }
.chart .axis { font-size:10.5px; fill:var(--muted); }
.chart .grid { stroke:var(--line); stroke-width:1; }
.legend { display:flex; flex-wrap:wrap; gap:4px 16px; font-size:12px; color:var(--ink2); margin:4px 0 10px; }
.label { font-size:12px; color:var(--ink2); margin-top:14px; font-weight:500; }
pre.message { white-space:pre-wrap; background:var(--soft); border:1px solid var(--line); border-radius:12px; padding:16px;
              font: 13px/1.55 ui-monospace, Menlo, Consolas, monospace; }
tr.bad td { color:#b91c1c; font-weight:600; }
table.incidents { table-layout:fixed; }
table.incidents td.ev { font-size:12px; overflow-wrap:anywhere; }
tr.muted td, .muted { color:var(--muted); }
.verdict-line { font-weight:600; margin:6px 0 0; }
ul.method li { margin:4px 0; }
.ruled, .notruled { margin-top:6px; }
.ruled div, .notruled div { display:flex; gap:6px; align-items:flex-start; }
.ruled { color:var(--good); } .notruled { color:var(--warn); }
.ri { width:14px; height:14px; flex:none; margin-top:2px; }
a { color:var(--blue); }
/* the two parts: a summary for you, the detail for the ISP's technicians */
.part { margin-top: 30px; }
.part + .part { margin-top: 44px; padding-top: 6px; border-top: 2px solid var(--line); }
.part-h { font-size: 22px; margin: 18px 0 6px; letter-spacing: -.02em; }
.cmp { margin: 12px 0 0; color: var(--ink2); }
ul.top, ul.others { list-style: none; padding: 0; margin: 6px 0 0; }
ul.top li, ul.others li { padding: 7px 0; border-bottom: 1px solid var(--line); }
ul.others { margin-top: 14px; color: var(--ink2); }
.todo { margin-top: 18px; padding: 13px 16px; border-radius: 12px; background: #e4ecfe; color: #1e3a8a; }
.note { margin: 10px 0; padding: 10px 14px; border-radius: 10px; background: var(--soft); border: 1px solid var(--line); color: var(--ink2); }
footer { margin-top:38px; color:var(--muted); font-size:12px; border-top:1px solid var(--line); padding-top:12px; }
nav.bar { max-width: 1000px; margin: 18px auto -12px; padding: 0 4px; display: flex; justify-content: space-between; gap: 16px; }
nav.bar a { color: #2563eb; font-weight: 600; text-decoration: none; font-size: 14px; }
nav.bar a:hover { text-decoration: underline; }
/* a wide mtr scrolls inside itself on a phone, not the whole page */
.tscroll { overflow-x: auto; }
@media print {
  .tscroll { overflow: visible; }
  nav.bar { display: none; }
  body { background:#ffffff; }
  main { margin:0; padding:0; border:0; border-radius:0; box-shadow:none; max-width:none; }
  h2 { break-after: avoid; } table, svg, .tile, .hero, .todo { break-inside: avoid; }
  .part.annex { break-before: page; border-top: 0; margin-top: 0; }
}
@media (max-width: 720px) { nav.bar { margin: 12px 16px; } main { margin:0; border-radius:0; border:0; padding:22px 16px 30px; } }
"""


DOC_COLOR = {"ok": COLORS["ok"], "warn": COLORS["local"], "bad": COLORS["access"], "skip": COLORS["no_data"]}


DEV_STATUS = {"fine": "ok", "device_link": "bad", "device_path": "bad", "shared": "warn", "no_probe": "skip"}


def speed_where_section(tests: list[dict], t: dict, lang: str, plan_down: float = 0.0) -> str:
    """The tests that also measured iperf3 servers: each server inside or outside the ISP, and
    where the bottleneck was. Empty when no test used a server of its own."""
    from .speedtest import SERVER, locate
    from .texts import speed_side, speed_where_text
    with_servers = [r for r in tests if r.get("servers")]
    if not with_servers:
        return ""
    rows = []
    for r in with_servers:
        cells = [] if r.get("trigger") == "push" else [(SERVER, r.get("where"), None, r.get("down_mbps"), r.get("up_mbps"), None)]
        cells += [(x["name"], x.get("where"), x.get("asn"), x.get("down_mbps"), x.get("up_mbps"), x.get("error"))
                  for x in r["servers"]]
        for i, (name, where, asn_, down, up, err) in enumerate(cells):
            when = f'<td class="dt" rowspan="{len(cells)}">{_dt_html(r["ts"])}</td>' if i == 0 else ""
            speeds = (f'<td colspan="2" class="muted">{_e(err)}</td>' if err else
                      f'<td class="num">{(down or 0):.0f} Mbps</td><td class="num">{(up or 0):.0f} Mbps</td>')
            rows.append(f'<tr>{when}<td>{_e(name)}{(" " + _e(asn_)) if asn_ else ""}</td>'
                        f'<td>{_e(speed_side(where, lang))}</td>{speeds}</tr>')
    located = [w for r in with_servers if (w := locate(r, plan_down))]
    says = ""
    if located:
        says = f'<p>{_e(speed_where_text(located[-1], lang))}'
        exits = sum(1 for w in located if w["code"] == "exit")
        if exits and len(located) > 1:
            says += " " + _e(t["sw_exits"].format(n=exits, m=len(located)))
        says += "</p>"
    return (f'<h3>{_e(t["sw_title"])}</h3><p class="muted">{_e(t["sw_intro"])}</p>{says}'
            f'<table><thead><tr><th class="num">{t["start"]}</th><th>{_e(t["sw_server"])}</th><th>{_e(t["sw_side"])}</th>'
            f'<th class="num">{t["speed_down"]}</th><th class="num">{t["speed_up"]}</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


def device_section(checks: list[dict], t: dict, lang: str, limit: int = 20) -> str:
    """'Tested from N devices': the "Check from this device" results of the period (empty if none)."""
    if not checks:
        return ""
    from .texts import devcheck_text
    n = len({c.get("key") for c in checks})
    rows = []
    for c in checks[:limit]:
        st = DEV_STATUS.get(c["code"], "skip")
        rows.append(f'<tr><td class="num">{_e(_dt(c["ts"]))}</td><td>{_e(c.get("device", "?"))}</td>'
                    f'<td><span class="dot" style="background:{DOC_COLOR[st]}"></span>{_e(devcheck_text(c, lang)[0])}</td></tr>')
    title = t["dc_title_1"] if n == 1 else t["dc_title"].format(n=n)
    return f'<h2>{_e(title)}</h2><p class="muted">{_e(t["dc_intro"])}</p><table><tbody>{"".join(rows)}</tbody></table>'


def doctor_section(run: dict | None, t: dict, lang: str) -> str:
    """The latest `isitmyisp doctor` run: the customer's side, checked line by line (empty if never run)."""
    if not run:
        return ""
    from .doctor import from_dict
    from .texts import DOCTOR_NAME, DOCTOR_SCOPE, doctor_text
    names, scopes = DOCTOR_NAME.get(lang, DOCTOR_NAME["en"]), DOCTOR_SCOPE.get(lang, DOCTOR_SCOPE["en"])
    rows = []
    for c in sorted(from_dict(run), key=lambda c: c.scope != "network"):
        text, _ = doctor_text(c.key, c.params, lang)
        rows.append(f'<tr><td><span class="dot" style="background:{DOC_COLOR[c.status]}"></span>{_e(t["doc_status"][c.status])}</td>'
                    f'<td>{_e(names.get(c.id, c.id))}</td><td>{_e(text)}</td><td class="muted">{_e(scopes[c.scope])}</td></tr>')
    return (f'<h2>{_e(t["doc_title"])}</h2><p class="muted">{_e(t["doc_intro"].format(when=_dt(run["ts"])))}</p>'
            f'<table><tbody>{"".join(rows)}</tbody></table>')


def call_periods(store: Store, start: float, end: float, min_seconds: float = 120,
                 limit: int = 12) -> tuple[float, list[tuple[float, float, float]]] | None:
    """(% of windows fit for calls, [(start, end, worst MOS)] stretches that weren't, longest first).
    Judged against the calls provider when one was measured, otherwise against the anchors."""
    from .mos import quality_series
    rows = store.samples_between(start, end, role="voip")
    if not any(r["received"] for r in rows):
        rows = store.samples_between(start, end, role="anchor")
    marks = quality_series(rows)
    if not marks:
        return None
    step = statistics.median(b[0] - a[0] for a, b in zip(marks, marks[1:])) if len(marks) > 1 else 30.0
    bad: list[list[float]] = []
    for ts, q in marks:
        if q.fit:
            continue
        if bad and ts - bad[-1][1] <= 1.5 * step:
            bad[-1][1], bad[-1][2] = ts, min(bad[-1][2], q.mos)
        else:
            bad.append([ts - step, ts, q.mos])
    stretches = sorted((tuple(b) for b in bad if b[1] - b[0] >= min_seconds), key=lambda b: b[0] - b[1])[:limit]
    return 100.0 * sum(q.fit for _, q in marks) / len(marks), sorted(stretches)


def build_report(store: Store, start: float, end: float, lang: str = "en", now: float | None = None,
                 back: str | None = None, pdf: str | None = None) -> str:
    """The evidence report as one HTML page. `back` (and `pdf`) are links for the copy shown in the web
    app: a bar above the report, never printed and absent from the files that get attached or saved."""
    t = R.get(lang, R["en"])
    now = now or time.time()
    windows = store.windows_between(start, end)
    incidents = store.incidents_between(start, end)
    captures = store.captures_for([i.id for i in incidents])
    drops = {i.id: store.drops(i.opened, i.closed or now) for i in incidents   # a link that came and went
             if (i.details or {}).get("intermittent")}
    net = store.network_at(end) or {}
    tz = time.strftime("%Z (UTC%z)", time.localtime(end))

    asked = end - start      # the period asked for, before it's clipped to what was measured
    if windows:
        start = max(start, windows[0][0] - windows[0][1])
        end = min(end, windows[-1][0])
    measured = sum(w[1] for w in windows if w[2] not in UNMEASURED)  # neither healthy nor a problem
    pct = fmt_pct(availability(windows))
    total_bad = sum(i.duration(now) for i in incidents)
    from . import hours as hours_mod
    bh = hours_mod.load(store)
    bh_on = hours_mod.active(bh)

    def in_hours(i: Incident) -> float:         # the part of an incident inside business hours and the period
        return hours_mod.in_hours(bh, max(i.opened, start), min(i.closed or now, end)) if bh_on else 0.0

    meta = [f'<span>{t["period"]}: <b>{_e(_dt(start))} → {_e(_dt(end))}</b></span>',
            f'<span>{t["measured"]}: <b>{_e(fmt_duration(measured))}</b></span>',
            f'<span>{t["generated"]}: <b>{_e(_dt(now))}</b></span>']
    if net.get("isp_name"):
        meta.append(f'<span>{t["isp"]}: <b>{_e(net.get("isp_asn") or "")} {_e(net["isp_name"])}</b></span>')
    if net:
        meta.append(f'<span>{t["connection"]}: <b>{t["wifi"] if net.get("wireless") else t["cable"]}</b></span>')
        meta.append(f'<span>{t["cgnat"]}: <b>{t["yes"] if net.get("cgnat") else t["no"]}</b></span>')

    demo = bool(store.get_setting("_demo"))  # synthetic data: say so on screen and on every printed page
    demo_css = (f'\n.demo {{ margin:0 0 18px; padding:11px 14px; border-radius:10px; background:#e4ecfe; '
                f'color:#1e3a8a; font-weight:600; }}\n@page {{ @top-center {{ content: "{t["demo_page"]}"; '
                f'font: 600 10px sans-serif; color: #1d4ed8; }} }}') if demo else ""
    out = [f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=device-width, initial-scale=1">'
           f'<title>{_e(t["title"])}</title><style>{CSS}{demo_css}</style></head><body>'
           + (f'<nav class="bar"><a href="{_e(back)}">← {_e(t["back"])}</a>'
              + (f'<a href="{_e(pdf)}">{_e(t["pdf_dl"])}</a>' if pdf else "") + '</nav>' if back else "")
           + '<main>',
           (f'<div class="demo">{_e(t["demo_banner"])}</div>' if demo else "")
           + f'<header><div class="brand">{MARK}<span>isitmyisp</span></div><h1>{_e(t["title"])}</h1>'
           f'<div class="meta">{"".join(meta)}</div></header>']

    if not windows:
        first, last = store.first_and_last_window()
        when = (lambda ts: time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)))
        out.append(_hero(COLORS["no_data"], t["no_data_range"].format(first=when(first), last=when(last))
                         if first else t["no_data"]))   # the monitor has measured, just not then
        out.append(f'<footer>{_e(t["footer"].format(v=__version__, tz=tz))}</footer></main></body></html>')
        return "".join(out)

    # ======== 1. the summary for you: plain words, one page
    # a cut is time your internet didn't work: "only some destinations failed" isn't one (the annex lists it)
    # nor is time the monitor couldn't measure
    cuts = [i for i in incidents if is_cut(i.code)]
    n_remote = sum(1 for i in incidents if i.code in AVAILABLE)
    n = len(cuts)
    k_isp = sum(1 for i in cuts if i.code in ISP_CODES)
    k_home = sum(1 for i in cuts if i.code in YOU_CODES)
    bad_spans = union(cuts, start, end)
    total_bad = sum(b - a for a, b in bad_spans)
    if n == 0:
        hero, color = t["hero_none"].format(pct=pct), COLORS["ok"]
    elif k_home > n / 2:
        hero, color = t["hero_home"].format(k=k_home, n=n), COLORS["local"]
    else:
        hero = t["hero_some"].format(n=n, dur=fmt_duration(total_bad), k=k_isp, incidents=t["plural"](n)["incidents"],
                                     were=t["plural"](k_isp)["were"])
        color = COLORS["isp"] if k_isp else COLORS["remote"]
    out.append(f'<section class="part"><h2 class="part-h">{_e(t["sum_title"])}</h2>')
    out.append(_hero(color, hero))
    figs = [(t["fig_ok"], pct), (t["fig_cuts"], f"{n}" + (f" · {fmt_duration(total_bad)}" if n else ""))]
    bad_open = open_s = 0.0
    if bh_on:
        open_s = hours_mod.open_seconds(bh, start, end)
        bad_open = sum(hours_mod.in_hours(bh, a, b) for a, b in bad_spans)
        figs.append((t["fig_open"], fmt_duration(bad_open)))
    link_cfg = store.get_setting("link") or {}
    plan_d = float(link_cfg.get("down_mbps") or 0)
    from .speedtest import best
    tests_ok = [b["down"] for r in store.speedtests_between(start, end) if (b := best(r))["down"]]
    med_d = statistics.median(tests_ok) if tests_ok else None
    if med_d is not None and plan_d:
        figs.append((t["fig_speed"], t["fig_speed_v"].format(pct=f"{100 * med_d / plan_d:.0f}%")))
    out.append('<div class="tiles">' + "".join(
        f'<div class="tile"><div class="k">{_e(k)}</div><div class="v">{_e(v)}</div></div>' for k, v in figs) + "</div>")
    if bh_on:
        share = f"{100 * bad_open / open_s:.1f}%" if open_s else "—"
        out.append(f'<p class="muted">{_e(t["open_line"].format(open=fmt_duration(open_s), bad=fmt_duration(bad_open), pct=share))}</p>')
    # against the same stretch just before, when it was measured too
    span = end - start
    p_windows = store.windows_between(start - span, start)
    p_measured = sum(w[1] for w in p_windows if w[2] not in UNMEASURED)
    if p_measured >= .5 * measured > 0:
        p_inc = [i for i in store.incidents_between(start - span, start) if is_cut(i.code)]
        p_bad = sum(b - a for a, b in union(p_inc, start - span, start))
        p_pct = availability(p_windows)
        trend = (t["cmp_better"] if total_bad < p_bad * .8 else t["cmp_worse"] if total_bad > p_bad * 1.2 + 60
                 else t["cmp_same"])
        out.append(f'<p class="cmp">{_e(t["cmp"].format(span=fmt_duration(span), n=len(p_inc), dur=fmt_duration(p_bad), pct=f"{p_pct:.1f}%"))} '
                   f'<b>{_e(trend)}</b></p>')
    if cuts:
        def hurt(i: Incident) -> tuple[float, float]:   # what hit you most: time while open first, then length
            return (hours_mod.in_hours(bh, max(i.opened, start), min(i.closed or now, end)) if bh_on else 0.0,
                    i.duration(now))
        rows = []
        for i in sorted(cuts, key=hurt, reverse=True)[:3]:
            open_txt = ""
            if bh_on:
                o = hurt(i)[0]
                open_txt = t["top_open"].format(dur=fmt_duration(o)) if o >= 60 else t["top_closed"]
            group = "isp" if i.code in ISP_CODES else ("you" if i.code in YOU_CODES else "other")
            end_txt = time.strftime("%H:%M", time.localtime(i.closed)) if i.closed else t["ongoing"]
            rows.append(f'<li><span class="dot" style="background:{COLORS[i.code]}"></span><b>{_e(_day(i.opened, t))}, '
                        f'{_e(time.strftime("%H:%M", time.localtime(i.opened)))}–{_e(end_txt)}</b> · {_e(fmt_duration(i.duration(now)))}'
                        f'{_e(open_txt)} · {_e(t["who"][group])}</li>')
        out.append(f'<h3>{_e(t["top_title"])}</h3><ul class="top">{"".join(rows)}</ul>')
    # devices and services: not your internet, said in one line each
    others = [t["remote_line"].format(n=n_remote, times=t["times"][0 if n_remote == 1 else 1])] if n_remote else []
    for scope_kind, key in (("device:", "dev_line"), ("service:", "svc_line")):
        groups: dict[str, list[Incident]] = defaultdict(list)
        for i in store.incidents_between(start, end, scope=None):
            if i.scope.startswith(scope_kind):
                groups[i.scope.split(":", 1)[1]].append(i)
        for name, incs in groups.items():
            dur = sum(b - a for a, b in union(incs, start, end))
            others.append(t[key].format(name=name, n=len(incs), times=t["times"][0 if len(incs) == 1 else 1],
                                        dur=fmt_duration(dur)))
    if others:
        out.append('<ul class="others">' + "".join(f"<li>{_e(x)}</li>" for x in others) + "</ul>")
    todo = (t["todo_isp"].format(k=k_isp, cortes=t["plural"](k_isp)["incidents"]) if k_isp
            else t["todo_home"] if k_home else t["todo_other"] if n else t["todo_none"])
    out.append(f'<div class="todo"><b>{_e(t["todo_title"])}</b> {_e(todo)}</div></section>')

    # ======== 2. the technical annex, for the ISP's support and NOC
    out.append(f'<section class="part annex"><h2 class="part-h">{_e(t["annex_title"])}</h2><p class="muted">{_e(t["annex_sub"])}</p>')
    out.append(f'<h2>{_e(t["message"])}</h2><p class="muted">{_e(t["message_hint"])}</p>'
               f'<pre class="message">{_e(isp_message(incidents, captures, t, start, end, now, drops))}</pre>')
    out.append(doctor_section(store.last_doctor(until=end), t, lang))
    out.append(device_section(store.device_checks_between(start, end), t, lang))

    # ---- by segment
    if incidents:
        agg: dict[str, list[float]] = defaultdict(list)
        for i in incidents:
            agg[i.code].append(i.duration(now))
        rows = "".join(
            f'<tr><td><span class="dot" style="background:{COLORS[c]}"></span>{_e(t["seg"][c])}</td>'
            f'<td class="num">{len(agg[c])}</td><td class="num">{fmt_duration(sum(agg[c]))}</td></tr>'
            for c in ("local", "loop", "saturation", "access", "isp", "remote", "dns") if c in agg)
        out.append(f'<h2>{_e(t["by_segment"])}</h2><table><thead><tr><th></th><th class="num">{t["count"]}</th>'
                   f'<th class="num">{t["duration"]}</th></tr></thead><tbody>{rows}</tbody></table>')

    # ---- timeline
    series = _downsample(_anchor_series(store.samples_between(start, end, role="anchor")), 460)
    legend = "".join(f'<span><span class="dot" style="background:{COLORS[c]}"></span>{_e(lbl)}</span>'
                     for c, lbl in t["legend"].items())
    out.append(f'<h2>{_e(t["timeline"])}</h2><div class="label">{_e(t["status"])} · {_e(_dt(start))} → {_e(_dt(end))}</div>'
               + svg_status_strip(windows, start, end, labels=t["legend"]) + f'<div class="legend">{legend}</div>')
    if series:
        out.append(f'<div class="label">{_e(t["loss_chart"])}</div>'
                   + svg_line([(ts, l) for ts, l, _ in series], start, end, COLORS["access"], unit="%"))
        lat = [(ts, v) for ts, _, v in series if v is not None]
        out.append(f'<div class="label">{_e(t["lat_chart"])}</div>' + svg_line(lat, start, end, COLORS["dns"]))

    # ---- day by day, for a period of a few days up to a quarter
    days = daily(store, start, end) if 2 * 86400 <= asked and end - start <= 92 * 86400 else []
    if len(days) > 1:
        rows = []
        for x in reversed(days):
            if x.before:
                continue
            part = f' <small class="muted">({_e(t["partial"])})</small>' if x.partial else ""
            if x.internet is None:
                rows.append(f'<tr><td>{_e(_day(x.start, t))}</td><td class="num">—</td><td class="num">—</td>'
                            f'<td class="num">—</td><td class="muted">{_e(t["not_measured"])}</td></tr>')
                continue
            hit = x.down >= 60
            cause = ""
            if hit:
                c = x.culprit or ""
                cause = (f'<span class="dot" style="background:{COLORS.get(c, COLORS["no_data"])}"></span>'
                         f'{_e(t["seg"].get(c) or t["seg_other"].get(c, c))}')
            rows.append(f'<tr><td>{_e(_day(x.start, t))}{part}</td><td class="num">{x.internet:.1f}%</td>'
                        f'<td class="num">{x.isp:.1f}%</td><td class="num">{_e(fmt_duration(x.down)) if hit else "—"}</td>'
                        f'<td>{cause}</td></tr>')
        out.append(f'<h2>{_e(t["daily"])}</h2><p class="muted">{_e(t["daily_hint"])}</p><table><thead><tr>'
                   f'<th>{_e(t["col_day"])}</th><th class="num">{_e(t["col_internet"])}</th><th class="num">{_e(t["col_isp"])}</th>'
                   f'<th class="num">{_e(t["col_down"])}</th><th>{_e(t["col_cause"])}</th></tr></thead><tbody>{"".join(rows)}</tbody></table>')

    # ---- call quality (E-model estimate)
    calls = call_periods(store, start, end, limit=1000)
    if calls:
        fit_pct, bad_all = calls
        bad = bad_all[:5]
        rows = "".join(f'<tr><td class="dt">{_dt_html(a)}</td><td class="dt">{_dt_html(b)}</td>'
                       f'<td class="num">{fmt_duration(b - a)}</td><td class="num">{m:.1f}</td></tr>' for a, b, m in bad)
        table = (f'<table><thead><tr><th class="num">{t["start"]}</th><th class="num">{t["end"]}</th>'
                 f'<th class="num">{t["duration"]}</th><th class="num">{t["calls_worst_col"]}</th></tr></thead>'
                 f'<tbody>{rows}</tbody></table>') if bad else f'<p>{_e(t["calls_all_fit"])}</p>'
        more = (f'<p class="muted">{_e(t["calls_more"].format(n=len(bad_all) - len(bad)))}</p>'
                if len(bad_all) > len(bad) else "")
        out.append(f'<h2>{_e(t["calls"])}</h2><p>{_e(t["calls_fit"].format(pct=f"{fit_pct:.1f}%"))}</p>{table}{more}'
                   f'<p class="muted">{_e(t["calls_method"])}</p>')

    # ---- incidents
    def _open_note(inc: Incident) -> str:
        if not bh_on:
            return ""
        s = in_hours(inc)
        txt = t["open_inc"].format(dur=fmt_duration(s)) if s >= 60 else t["closed_inc"]
        return f'<br><span class="muted">{_e(txt)}</span>'

    if incidents:
        rows = []
        for idx, inc in enumerate(incidents, 1):
            caps = captures.get(inc.id, [])
            links = " ".join(f'<a href="#cap-{c.id}">{_e(t["capture"])} {_e(_dt(c.ts, False))}</a>' for c in caps)
            ev = "<br>".join(_e(localize_evidence(e, lang)) for e in compress_evidence(inc.evidence)[:3])
            if drops.get(inc.id):
                ev = f'<b>{_e(t["intermittent"].format(n=drops[inc.id]))}</b><br>' + ev
            if inc.code == "remote" and (summary := remote_summary(inc.evidence, lang)):
                ev = f'<b>{_e(summary)}</b><br>' + ev
            ev += "".join(f'<br><b>{_e(line)}</b>' for line in diagnosis_lines(store, inc, lang))
            ev += ruled_out_html(inc, lang)
            rows.append(
                f'<tr><td class="num">{idx}</td><td class="dt">{_dt_html(inc.opened)}</td>'
                f'<td class="dt">{_dt_html(inc.closed) if inc.closed else _e(t["ongoing"])}</td>'
                f'<td class="num">{fmt_duration(inc.duration(now))}{_open_note(inc)}</td>'
                f'<td class="where"><span class="dot" style="background:{COLORS[inc.code]}"></span>{_e(t["legend"][inc.code])}</td>'
                f'<td class="num">{inc.peak_loss:.1f}%</td><td class="ev">{ev}<br>{links}</td></tr>')
        out.append(f'<h2>{_e(t["incident_list"])}</h2><table class="incidents"><colgroup><col style="width:4%">'
                   f'<col style="width:12%"><col style="width:12%"><col style="width:10%"><col style="width:14%">'
                   f'<col style="width:10%"><col style="width:38%"></colgroup><thead><tr><th class="num">#</th>'
                   f'<th class="num">{t["start"]}</th><th class="num">{t["end"]}</th><th class="num">{t["duration"]}</th>'
                   f'<th>{t["where"]}</th><th class="num">{t["peak"]}</th><th>{t["evidence"]}</th></tr></thead>'
                   f'<tbody>{"".join(rows)}</tbody></table>')

    # ---- tunnels
    tun_incidents = store.incidents_between(start, end, scope="tunnels")
    tun_captures = store.captures_for([i.id for i in tun_incidents])
    if tun_incidents or (net.get("tunnels")):
        out.append(tunnel_section(tun_incidents, t, now))
    tun_names = store.tunnel_names_between(start, end)
    if tun_names:
        if not (tun_incidents or net.get("tunnels")):
            out.append(f'<h2>{_e(t["tunnels"])}</h2>')
        out.append(unstable_section(store, tun_names, start, end, t, lang, now))

    # ---- your services (outages that were NOT your internet)
    svc_incidents = [i for i in store.incidents_between(start, end, scope=None) if i.scope.startswith("service:")]
    if svc_incidents:
        rows = "".join(
            f'<tr><td>{_e(i.scope.split(":", 1)[1])}</td><td class="dt">{_dt_html(i.opened)}</td>'
            f'<td class="dt">{_dt_html(i.closed) if i.closed else _e(t["ongoing"])}</td>'
            f'<td class="num">{fmt_duration(i.duration(now))}</td><td class="ev">{_e(i.evidence[0] if i.evidence else "")}</td></tr>'
            for i in svc_incidents)
        out.append(f'<h2>{_e(t["services"])}</h2><p class="muted">{_e(t["svc_intro"])}</p>'
                   f'<table class="incidents"><thead><tr><th>{t["svc_col"]}</th><th class="num">{t["start"]}</th>'
                   f'<th class="num">{t["end"]}</th><th class="num">{t["duration"]}</th><th>{t["evidence"]}</th></tr>'
                   f'</thead><tbody>{rows}</tbody></table>')

    # ---- devices on your network (the card terminal, the printer…): not your internet either
    dev_incidents = [i for i in store.incidents_between(start, end, scope=None) if i.scope.startswith("device:")]
    if dev_incidents:
        rows = "".join(
            f'<tr><td>{_e(i.scope.split(":", 1)[1])}</td><td class="dt">{_dt_html(i.opened)}</td>'
            f'<td class="dt">{_dt_html(i.closed) if i.closed else _e(t["ongoing"])}</td>'
            f'<td class="num">{fmt_duration(i.duration(now))}</td><td class="ev">{_e(i.evidence[0] if i.evidence else "")}</td></tr>'
            for i in dev_incidents)
        out.append(f'<h2>{_e(t["devices"])}</h2><p class="muted">{_e(t["dev_intro"])}</p>'
                   f'<table class="incidents"><thead><tr><th>{t["dev_col"]}</th><th class="num">{t["start"]}</th>'
                   f'<th class="num">{t["end"]}</th><th class="num">{t["duration"]}</th><th>{t["evidence"]}</th></tr>'
                   f'</thead><tbody>{rows}</tbody></table>')

    # ---- measured speed (only if the user turned the speed test on)
    from .speedtest import best
    tests = [r for r in store.speedtests_between(start, end) if best(r)["down"]]
    if tests:
        link = store.get_setting("link") or {}
        cd, cu = float(link.get("down_mbps") or 0), float(link.get("up_mbps") or 0)

        def pct(v, c):
            return f" ({100 * v / c:.0f}%)" if v and c else ""
        rows = "".join(
            f'<tr><td class="dt">{_dt_html(r["ts"])}</td><td class="num">{(b["down"] or 0):.0f} Mbps{pct(b["down"], cd)}</td>'
            f'<td class="num">{(b["up"] or 0):.0f} Mbps{pct(b["up"], cu)}</td>'
            f'<td class="num">{_e(str(round(r["loaded_ms"])) + " ms" if r.get("loaded_ms") is not None else "—")}</td>'
            f'<td>{_e(t["speed_wifi"] if r.get("wireless") else t["speed_cable"])}</td></tr>'
            for r in tests for b in [best(r)])
        plan = t["speed_plan"].format(down=f"{cd:.0f}", up=f"{cu:.0f}") if cd else ""
        out.append(f'<h2>{_e(t["speed"])}</h2><p class="muted">{_e(plan + t["speed_intro"])}</p>'
                   f'<table><thead><tr><th class="num">{t["start"]}</th><th class="num">{t["speed_down"]}</th>'
                   f'<th class="num">{t["speed_up"]}</th><th class="num">{t["speed_loaded"]}</th><th>{t["speed_via"]}</th></tr>'
                   f'</thead><tbody>{rows}</tbody></table>')
        out.append(speed_where_section(tests, t, lang, cd))

    # ---- backup link (failover): the main ISP was not carrying the traffic
    fo_incidents = store.incidents_between(start, end, scope="failover")
    if fo_incidents:
        total = sum(min(i.closed or now, end) - max(i.opened, start) for i in fo_incidents)
        rows = "".join(
            f'<tr><td class="dt">{_dt_html(i.opened)}</td>'
            f'<td class="dt">{_dt_html(i.closed) if i.closed else _e(t["ongoing"])}</td>'
            f'<td class="num">{fmt_duration(i.duration(now))}</td>'
            f'<td>{_e(((i.details or {}).get("backup") or {}).get("name", ""))}</td>'
            f'<td class="ev">{_e("; ".join(i.evidence[:2]))}</td></tr>'
            for i in fo_incidents)
        out.append(f'<h2>{_e(t["failover"])}</h2><p class="muted">{_e(t["fo_intro"].format(dur=fmt_duration(total)))}</p>'
                   f'<table class="incidents"><thead><tr><th class="num">{t["start"]}</th><th class="num">{t["end"]}</th>'
                   f'<th class="num">{t["duration"]}</th><th>{t["fo_col"]}</th><th>{t["evidence"]}</th></tr>'
                   f'</thead><tbody>{rows}</tbody></table>')

    # ---- path changes (#97)
    route_evs = store.route_events_between(start, end, kinds=("changed", "restored"))
    if route_evs:
        def _lat(d: dict) -> str:
            imp = d.get("impact")
            return f'{imp["before_ms"]:.0f} → {imp["after_ms"]:.0f} ms' if imp else "—"
        rows = "".join(
            f'<tr><td class="dt">{_dt_html(e["ts"])}</td><td>{_e(e["data"].get("label", ""))}</td>'
            f'<td class="ev">{_e(change_line(e["data"], lang))}</td><td class="num">{_e(_lat(e["data"]))}</td></tr>'
            for e in route_evs[-40:])
        out.append(f'<h2>{_e(t["routes"])}</h2><p class="muted">{_e(t["routes_intro"])}</p>'
                   f'<table class="incidents"><thead><tr><th class="num">{t["start"]}</th><th>{t["where"]}</th>'
                   f'<th>{t["routes_what"]}</th><th class="num">{t["routes_lat"]}</th></tr></thead><tbody>{rows}</tbody></table>')

    # ---- appendix
    caps_all = [c for i in incidents for c in captures.get(i.id, [])]
    caps_all += [c for i in tun_incidents for c in tun_captures.get(i.id, [])]
    out.append(f'<h2>{_e(t["appendix"])}</h2>')
    out.append("".join(_capture_table(c, t) for c in caps_all) if caps_all
               else f'<p class="muted">{_e(t["appendix_none"])}</p>')

    # ---- methodology + footer
    out.append(f'<h2>{_e(t["method"])}</h2><ul class="method">'
               + "".join(f"<li>{_e(m)}</li>" for m in t["method_items"]) + "</ul>")
    out.append("</section>")
    out.append(f'<footer>{_e(t["footer"].format(v=__version__, tz=tz))}</footer></main></body></html>')
    return "".join(out)
