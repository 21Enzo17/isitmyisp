---
title: Central panel
description: Every site you look after on one screen, with an alert when one stops reporting.
---
# Central panel

If you look after several businesses' networks, the central panel puts them on one screen: **which one has a problem, whose fault it is, and which one went quiet**. It's the same program in another mode: it measures nothing, it receives what the monitors send.

Each monitor goes on measuring and keeping its own data even with the panel down.

You can [see it with invented businesses](/en/hub/), or on your own machine with `isitmyisp demo --hub`.

## Run the panel

On a server every site can reach:

```bash
docker run -d --name isitmyisp-hub --restart unless-stopped \
  -p 127.0.0.1:8080:8080 -v isitmyisp-hub:/data \
  -e TZ=America/Argentina/Jujuy -e ISITMYISP_SECURE_COOKIES=1 \
  21enzo03/isitmyisp hub --bind 0.0.0.0:8080
```

The logs (`docker logs isitmyisp-hub`) show the link to create the admin account.

- **HTTPS is required over the internet.** Put a reverse proxy in front (Caddy, nginx, a Cloudflare tunnel) that passes the original `Host` header. With `http://`, monitors only accept addresses on your network or a VPN such as Tailscale.
- **Fill in the panel's address** in **Settings → Alerts**. The connection codes are made with it.
- **`TZ` matters:** each site's opening hours are read in the panel's local time.

## Connect a site

1. On the panel, press **Add a site** and name it. You get a **connection code**, shown only once.
2. On that site's monitor, open **Settings → Access → Central panel**, paste the code and press **Connect**.

The connection always goes out from the monitor: no port to open at the site. If the code gets lost or leaks, make another one on the site's page: the previous one stops working at once.

## Use the panel

- **The summary is at the top**, in three groups: sites not reporting, sites with failing internet, and sites to check (a tunnel, a device, a service). Press a group to see only those. With nine sites or more there's a search by name, location or ISP.
- **Press a row** to see what is known about the problem, the evidence and what was ruled out. The panel gives you the information; what to do is up to you.
- **Contact and notes:** keep who to call, the phone and whatever you need at hand (customer number, where the monitor is). The name and phone also go in that site's alerts.
- **I'm on it:** tells the others someone is dealing with it and moves the site down the list. If something else breaks, it's news again.
- **See the full dashboard:** opens that site's dashboard as it looks over there: the chart with its zoom, destinations, services, devices, tunnels, calls, incidents and the report for the ISP. It's only to look at: settings are changed on the site's monitor. When it isn't reporting you see what it measured until then, and once it's back the gap fills by itself.
- **When a site isn't reporting**, its figures read "no data": the last ones it sent no longer say how it is.
- **If no alert is set up**, the panel says so at the very top.

## What it alerts about

Alerts are set up as on a monitor ([Alerts](alerts.md)) and start with the site's name.

- **Each site's incidents**, with the cause, what is known, the evidence and the contact you saved.
- **A site that stopped reporting**, after 3 minutes. From outside nobody can tell whether it's the internet, the power or the monitor unplugged, and the alert says so. When it's back, the monitor tells what it measured meanwhile: the cause of the cut, or that its machine restarted, the sign of a power cut.
- **No site reporting.** If three or more go quiet at once, the likely culprit is the panel's own connection: one alert, not one per site.

**Shops that switch everything off at night:** set the opening hours on the monitor and turn on *Hold alerts while closed*. The panel honours it: no alerts while closed, and a few minutes to start up after opening.

## What is sent

Every minute, and as soon as an incident changes: the verdict, the last 7 days' incidents with up to three lines of evidence (they can include IPs of your network and of the path) and, when it's the ISP's fault, what was ruled out and how busy the link was, the ISP's name, availability and latency, the version and how long the machine has been on. If you turned on quiet hours, the opening hours too. No passwords.

It also sends **its measurements**, compressed, so you can see its full dashboard: what each destination answered, the incidents with all their evidence, path changes, speed tests, and the names and addresses of its services, devices and tunnels. Passwords, the SNMP community, the alert channels and whatever a URL carries after the `?` never go. The panel keeps 7 days of measurements (some 6 MB a day per site) and 31 of incidents and availability, one file per site in the `sites` folder next to its database.

**To send only the summary**, untick the option on the monitor, in **Settings → Access → Central panel**: the panel deletes the measurements it had from that site. If the monitor's clock is wrong, measurements aren't sent until it's right.

The contact and notes stay on the panel.

## Limits of this version

- Every user of the panel sees every site. Don't give a client access.
- The monthly report is still made on each monitor, and the full dashboard's report goes back 7 days at most.
