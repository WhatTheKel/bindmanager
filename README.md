# BindManager

**Manage your BIND DNS from a web browser instead of editing zone files by hand.**

Website: <https://whatthekel.github.io/bindmanager/>

BindManager gives your team one place to add, change and review DNS
records. It checks every change before it goes out, pushes it to all your
nameservers automatically, and keeps a record of who changed what.

![Dashboard](docs/screenshots/dashboard.png)

---

## Why use it?

- **No more hand-editing zone files.** Add a record in a form. BindManager
  writes the zone file, bumps the serial and reloads BIND for you.
- **Mistakes are caught before they go live.** Every change is checked, then
  tested with BIND's own `named-checkzone`. A broken change never reaches
  your nameservers, which keep serving the last good version.
- **All your nameservers stay in step.** Each nameserver runs a small agent
  that fetches its zones from BindManager. You can see at a glance which
  servers are serving the latest version of each zone.
- **You know who changed what.** Every edit (with old and new values), sync
  and login is written to an audit log, which can also be sent to syslog.
- **Safe to hand to your team.** Read-only users, staff who can make
  changes, and admins who manage users. Sign in with a local account or
  through Okta / Authentik.

## Features

| | |
|---|---|
| 🌐 **Zones & records** | Forward and reverse zones; A, AAAA, CNAME, MX, TXT, NS, PTR, SRV and CAA records; search and filter |
| 🔁 **Reverse DNS made easy** | Create a reverse zone from a subnet (`192.0.2.0/24`), and keep PTR records in step with A/AAAA records in one click |
| 🖥️ **Multiple nameservers** | Pull agents on each nameserver, with live status: last check-in, agent version and the serial each server is serving |
| ✅ **Built-in checks** | Valid names and values, CNAME conflicts and duplicates are rejected with a clear message before anything is saved |
| 📜 **Audit log** | Every change with old → new values, user, IP and time, including sign-ins and syncs; can be sent to syslog / your SIEM |
| 🔌 **REST API** | Zones, records, nameservers and the audit log over a REST API, with personal API tokens and an interactive reference page |
| 🔒 **Let's Encrypt** | Issue certificates, wildcards included, for any zone you manage (DNS-01) |
| 🎨 **Your brand** | Light and dark themes; your own logo, favicon and app name without rebuilding |

## Screenshots

| Zones | Zone records (dark mode) |
|---|---|
| ![Zones list](docs/screenshots/zones.png) | ![Zone records](docs/screenshots/zone.png) |

| Nameservers | Sign in |
|---|---|
| ![Nameservers](docs/screenshots/nameservers.png) | ![Sign-in page](docs/screenshots/login.png) |

## How it works

```mermaid
flowchart LR
    U["👤 You<br/>(browser or API)"] --> A["BindManager app<br/>checks and publishes zones"]
    A -.-|agents fetch their zones| N1["Nameserver 1<br/>BIND + agent"]
    A -.- N2["Nameserver 2<br/>BIND + agent"]
    A -.- N3["Nameserver …<br/>BIND + agent"]
    N1 & N2 & N3 --> I(("🌍 DNS clients"))
```

1. You make a change in the web UI or through the API.
2. BindManager checks it, builds the zone file and validates it with BIND.
3. The agent on each nameserver picks up the new version within a couple of
   minutes and reloads BIND. If anything fails, the old version stays live.

## Getting started

You need:

- A Linux server with **Docker** for the app
- A **MySQL 8 / MariaDB 10.11** or **PostgreSQL 16** database
- One or more **BIND 9** nameservers. The first one can be the same server.

Then follow the guide for your OS. Each one takes you from a fresh server
to a working setup with a test zone:

| Your server | Guide |
|---|---|
| RHEL 8, 9 or 10 | [INSTALL-RHEL.md](INSTALL-RHEL.md) |
| Debian / Ubuntu | [INSTALL-DEBIAN.md](INSTALL-DEBIAN.md) |

Adding more nameservers later is covered in
[INSTALL-NAMESERVER-RHEL.md](INSTALL-NAMESERVER-RHEL.md), or run one in
Docker with [docker/bind9-node](docker/bind9-node/README.md).

## Documentation

| I want to… | Read |
|---|---|
| Install from scratch | [INSTALL-RHEL.md](INSTALL-RHEL.md) or [INSTALL-DEBIAN.md](INSTALL-DEBIAN.md) |
| Repeat an install quickly (copy-paste steps only) | [INSTALL-CHECKLIST.md](INSTALL-CHECKLIST.md) |
| Add another RHEL nameserver | [INSTALL-NAMESERVER-RHEL.md](INSTALL-NAMESERVER-RHEL.md) |
| Run a nameserver in Docker (BIND + agent) | [docker/bind9-node/README.md](docker/bind9-node/README.md) |
| Keep BIND on the host, run only the agent in Docker | [docker/bind9-agent/README.md](docker/bind9-agent/README.md) |
| Configure the nameserver agent | [agents/README.md](agents/README.md) |
| Upgrade to a new version | [UPDATING.md](UPDATING.md) |
| Configuration, REST API, SSO, branding, security, tech stack | [docs/REFERENCE.md](docs/REFERENCE.md) |

## Built with

Django 5.2 · Django REST Framework · Celery + Redis · BIND 9 · Docker

Current version: see [`VERSION`](VERSION) or the
[releases / tags](../../tags).

## License

Licensed under the [Apache License 2.0](LICENSE). You can use, change and
share it freely, including commercially. Keep the copyright and license
notice, and note any files you change.
