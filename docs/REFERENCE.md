# BindManager — technical reference

Everything about running, configuring and extending BindManager in one
place. New here? Start with the [README](../README.md) for an overview,
then the install guide for your OS.

**Contents:** [Tech Stack](#tech-stack) · [Prerequisites](#prerequisites) ·
[First-Time Setup](#first-time-setup) · [Project Structure](#project-structure) ·
[Docker Services](#docker-services) · [DNS Zone Sync](#dns-zone-sync) ·
[Let's Encrypt](#lets-encrypt-dns-01-for-managed-zones) · [REST API](#rest-api) ·
[Running Tests](#running-tests) · [Security](#security) ·
[Audit Log & Syslog](#audit-log--syslog) · [Monitoring](#monitoring) ·
[White-Label Branding](#white-label-branding) · [SSO](#sso-optional) ·
[Updating](#updating) · [Common Commands](#common-commands) ·
[Networking Notes](#networking-notes)

---

## Tech Stack

| Layer | Technology |
|---|---|
| Backend | Django 5.2 LTS + Django REST Framework |
| Auth | Django session auth + SSO (Okta / Authentik); API: personal API tokens, JWT (SimpleJWT) or session |
| Database | MySQL 8.0 / MariaDB 10.11 **or** PostgreSQL 16 (selectable via `DB_ENGINE` in `.env`) |
| DB driver | `mysqlclient` (MySQL/MariaDB) or `psycopg2-binary` (PostgreSQL) |
| Cache / Broker | Redis 7.4 — the `redis` service in `docker-compose.yml` (nothing to install on the host) |
| Background Tasks | Celery + Celery Beat (schedule stored in the DB via `django-celery-beat`, not hardcoded — see [DNS Zone Sync](#dns-zone-sync)) |
| Frontend | Custom CSS (CSS variables, light/dark tokens) + vanilla JS + GSAP (vendored, no CDN) |
| Web Server | Nginx (port 81) → Gunicorn |
| Containers | Docker + Docker Compose |
| Tests | pytest + pytest-django (SQLite in-memory) |

---

## Prerequisites

- Docker and Docker Compose installed on the VM
- A running **MySQL 8.0** / **MariaDB 10.11** or **PostgreSQL 16** instance reachable from the VM
- BIND9 installed on the target nameserver(s) with `rndc` access

---

## First-Time Setup

### 1. Clone the Repository

```bash
git clone <repo-url> bindmanager
cd bindmanager
```

### 2. Prepare the Database

`DB_ENGINE` controls which database backend is used. It defaults to `mysql` — even if the variable is not present in `.env` at all. Only set it when using PostgreSQL.

---

**Option A — MySQL (default)**

No `DB_ENGINE` change needed. Run the init script once:

```bash
sudo mysql -u root < docker/mysql/init.sql
```

Run as root/sudo, no `-p` — a default MariaDB install authenticates local
`root` by OS user over the Unix socket, not by password.

Creates: database `bindmanager` (utf8mb4) + user `bindmanager@'%'` with full privileges.

---

**Option B — PostgreSQL**

Add to `.env`:

```ini
DB_ENGINE=postgresql
# DB_PORT=5432  (only needed if using a non-standard port)
```

Then run the init script once:

```bash
sudo -u postgres psql -f docker/postgres/init.sql
```

Run as the `postgres` OS user — Postgres uses local peer auth, so
`psql -U postgres` run as any other user fails with `Peer authentication
failed`.

Creates: role `bindmanager` + database `bindmanager` (UTF8) owned by that role.

---

> **Security note:** Both scripts use `bindmanager` as the default password. Change it in the init script **and** in `.env` (`DB_PASSWORD`) before deploying to any non-local environment.

### 3. Configure Environment

```bash
cp .env.example .env
```

Edit `.env` — minimum required changes:

```ini
# Generate a strong secret key, e.g.:
#   python3 -c "import secrets; print(secrets.token_urlsafe(50))"
DJANGO_SECRET_KEY=change-me

# Your VM's IP or hostname (used by Django and Nginx)
DJANGO_ALLOWED_HOSTS=localhost,<your-server-ip>
CSRF_TRUSTED_ORIGINS=http://<your-server-ip>:81

# MySQL — use host.docker.internal to reach the VM host from inside Docker,
# or replace with the actual IP if MySQL is on a separate machine
DB_HOST=host.docker.internal
DB_PASSWORD=<your-mysql-password>
```

Redis needs no settings: the stack runs its own `redis` service.

See `.env.example` for the full list of options including SSO and branding configuration.

Optional security overrides:

```ini
# Session lifetime (seconds). Default is 8 hours.
SESSION_COOKIE_AGE=28800

# Proxies in front of the app (default 1 = the bundled nginx). Only raise it
# if you put another proxy or load balancer in front of nginx; it decides
# which X-Forwarded-For entry is the real client IP (login lockout, API rate
# limits, audit log). A proxy on the same host should instead forward to
# 127.0.0.1:8082 and set X-Forwarded-For and X-Forwarded-Proto: that port
# passes them through, so this stays 1 while :81 remains usable directly.
TRUSTED_PROXY_COUNT=1

# Longest expiry users may choose for personal API tokens (days, default 90;
# 0 also allows tokens that never expire — not recommended). Superusers can
# always choose "No expiry".
API_TOKEN_MAX_DAYS=90

# Optional: send every audit log entry to a syslog server / SIEM as well
# (see "Audit Log & Syslog"). Leave unset to keep the audit log in the app only.
# AUDIT_SYSLOG_ADDRESS=syslog.example.com:514
# AUDIT_SYSLOG_PROTOCOL=udp
```

### 4. Build and Start

```bash
docker compose up --build -d
```

On first start the `web` container automatically runs:
- `python manage.py migrate` — creates all database tables
- `python manage.py collectstatic` — gathers static assets for Nginx

Check it started cleanly:

```bash
docker compose logs -f web
```

### 5. Create a Superuser

```bash
docker compose exec web python manage.py createsuperuser
```

### 6. Access the App

| URL | Description |
|---|---|
| `http://<host>:81/` | Zone list (login required) |
| `http://<host>:81/dashboard/` | Staff dashboard |
| `http://<host>:81/manage/zones/` | Zone & record management |
| `http://<host>:81/manage/audit/` | Audit log |
| `http://<host>:81/manage/users/` | User management (`is_superuser` only) |
| `http://<host>:81/api/v1/` | Interactive API reference (`is_superuser` only) |
| `http://<host>:81/account/api-tokens/` | Your personal API tokens (any logged-in user — also via the user menu) |
| `http://<host>:81/api/token/` | Obtain JWT token (POST; local accounts with a password) |
| `http://<host>:81/admin/` | Django admin panel (`is_superuser` only) |

The footer of every page after login shows the running version (e.g.
`v0.2.7`), read from the `VERSION` file — see [Versioning](#versioning).

### Roles

| Role | Can |
|---|---|
| **User** | Log in and view zones (read-only); read-only API |
| **Staff** | Everything above, plus the Dashboard and **Manage** (zones, records, nameservers, audit log) and API writes |
| **Superuser** | Everything above, plus **Users**, the API reference page and `/admin/`. A superuser is always saved as staff too |

Every role can create personal API tokens (user menu → **API tokens**); a
token has exactly its owner's role. The role is shown in the user menu
(top right) and in **Manage → Users**.
`createsuperuser` makes a superuser; users added in Manage → Users get
whatever boxes you tick; first-time SSO users become Staff (see [SSO](#sso-optional)).

---

## Project Structure

```
bindmanager/
├── apps/
│   ├── accounts/               # Auth: login, lockout, SSO backends, personal API tokens
│   │   ├── backends.py         # AuthentikOpenIdConnect — OIDC backend for Authentik
│   │   ├── context_processors.py  # Injects SSO flags, branding vars (logo, favicon, app name) and APP_VERSION into all templates
│   │   ├── pipeline.py         # SSO pipeline: ignore_session_user (no linking to a logged-in account), set_staff_flag
│   │   ├── signals.py          # Audits login / logout / failed login (with client IP); superuser ⇒ staff
│   │   ├── client_ip.py        # Real client IP from X-Forwarded-For (TRUSTED_PROXY_COUNT from the right)
│   │   ├── lockout.py          # Per-IP failed-login lockout (Redis), shared by login page and /api/token/
│   │   ├── migrations/
│   │   │   └── 0001_api_tokens.py
│   │   ├── models.py           # ApiToken — personal API tokens (hash only)
│   │   ├── token_auth.py       # DRF auth for "Authorization: Token bmt_…"
│   │   └── views.py            # SmartLoginView, LockoutTokenObtainPairView, API tokens page
│   ├── api/
│   │   ├── urls.py             # Mounts v1 at /api/v1/, JWT endpoints at /api/token/
│   │   └── v1/
│   │       ├── views.py        # ZoneViewSet, RecordViewSet, NameServerViewSet, AuditLogViewSet
│   │       ├── serializers.py
│   │       ├── agent_auth.py   # NameServerKeyAuthentication + IsNameServerAgent — API-key auth for pull agents
│   │       ├── agent_views.py  # AgentZoneListView / AgentZoneDetailView — what agents/bindmanager_agent.py polls
│   │       └── urls.py         # Custom API docs at /api/v1/; DRF router for REST endpoints
│   └── dns_manager/
│       ├── admin.py            # NameServerAdmin, ZoneAdmin (+ Record inline, mark_dirty action), RecordAdmin, AuditLogAdmin
│       ├── audit.py            # Writes audit entries (old → new values, client IP), audits /admin/ changes, sends each committed entry to the log
│       ├── syslog.py           # AuditSyslogHandler — RFC 5424 over UDP/TCP for AUDIT_SYSLOG_ADDRESS; never blocks startup
│       ├── forms.py            # NameServerForm, ZoneForm, RecordForm, UserCreateForm, UserEditForm
│       ├── manage_views.py     # Staff CRUD views
│       ├── management/commands/
│       │   └── sync_zones.py   # CLI: python manage.py sync_zones
│       ├── migrations/
│       │   ├── 0001_initial.py
│       │   ├── 0002_alter_auditlog_action_maxlength.py
│       │   ├── 0003_nameserver_api_key.py
│       │   ├── 0004_zone_published_version.py      # last validated zone file served to agents
│       │   ├── 0005_zone_sync_lock_optional_creator.py  # per-zone sync lock; creator optional
│       │   ├── 0006_nameserver_agent_checkin.py    # agent version + last check-in per nameserver
│       │   ├── 0007_serving_status.py              # serial each nameserver serves; zone published_at
│       │   ├── 0008_zone_soa_overrides_ns_from_records.py  # per-zone SOA primary/contact; zone's own NS records
│       │   ├── 0009_auditlog_ip_address.py         # client IP on audit log entries
│       │   ├── 0010_retiredserial.py               # last serial of deleted/renamed zones, so a recreated zone never reuses one
│       │   ├── 0011_auditlog_username.py            # user's name on each audit entry
│       │   └── 0012_published_name_agent_alerted.py  # name a renamed zone is still published under; alert sent for a silent agent
│       ├── models.py           # Zone, Record, NameServer, AuditLog, RetiredSerial
│       ├── tasks.py            # Celery: sync_dirty_zones dispatcher (+ central cleanup) + per-zone sync_zone task
│       ├── templatetags/
│       │   └── dns_tags.py     # rtype_class filter + url_replace tag
│       ├── urls.py             # All URL patterns
│       ├── ptr.py              # Subnet → reverse zone name; create/update the PTR for an A/AAAA record
│       ├── validators.py       # Zone/record name, value, target, priority checks + conflict/duplicate checks (UI, admin, API)
│       ├── views.py            # Public read-only zone/record views
│       └── zone_engine/
│           ├── generator.py    # Builds BIND zone file content via Jinja2
│           └── writer.py       # Atomic file write, named-checkzone, rndc reload/addzone/delzone
├── agents/                     # Runs on each nameserver, not in Docker
│   ├── bindmanager_agent.py    # Pull agent (stdlib only); AGENT_VERSION, --version
│   ├── update-agent.sh         # Updates the installed agent (backup, dry-run check, rollback)
│   ├── config.example.ini
│   ├── systemd/                # bindmanager-agent.service + .timer (every 2 min)
│   └── README.md
├── config/
│   ├── __init__.py             # celery_app export + optional PyMySQL shim (no-op — mysqlclient is the driver)
│   ├── settings/
│   │   ├── base.py             # Core settings; reads VERSION (APP_VERSION) and the agent's AGENT_VERSION
│   │   ├── development.py
│   │   ├── production.py       # Optional: base + HSTS (set DJANGO_SETTINGS_MODULE)
│   │   └── test.py             # SQLite :memory: + local-memory cache for pytest
│   ├── celery.py
│   └── urls.py
├── branding/                   # Your logo + favicon (not in git — create it; see White-Label Branding)
├── frontend/
│   ├── static/
│   │   ├── css/theme.css       # All styles — CSS variable tokens for light/dark
│   │   ├── js/vendor/gsap.min.js  # Vendored GSAP 3.12 (no CDN) — animation engine
│   │   ├── js/app.js           # Delete modal, toasts, live search, user menu, progress bar, pinned table actions; GSAP motion (skipped under reduced motion)
│   │   └── js/theme.js         # Theme toggle (shows the theme it switches to), persists to localStorage
│   └── templates/
│       ├── base.html           # App shell: topbar, nav, footer (with version), toasts, delete modal
│       ├── dashboard.html      # Staff dashboard (standalone, no sidebar; incl. zones not live on every nameserver)
│       ├── accounts/
│       │   └── api_tokens.html # Create / list / revoke your personal API tokens (token shown once)
│       ├── registration/
│       │   └── login.html      # Custom split-panel login page
│       ├── api/
│       │   └── docs.html       # Custom API reference page
│       ├── dns_manager/
│       │   ├── zone_list.html    # Public read-only zone list
│       │   └── zone_detail.html  # Public read-only zone detail
│       └── manage/
│           ├── audit_log.html
│           ├── base.html       # Manage sidebar layout
│           ├── confirm_delete.html  # Shared confirm page for zone/record/nameserver/user deletes
│           ├── nameserver_form.html / nameserver_list.html
│           ├── record_form.html
│           ├── user_form.html  # User create / edit form (+ the user's API tokens, Revoke all)
│           ├── user_list.html  # User manager list (superuser only)
│           └── zone_detail.html / zone_form.html / zone_list.html
├── tests/
│   ├── conftest.py             # Shared fixtures (staff_user, regular_user, zone, nameserver)
│   ├── test_agent_api.py       # NameServer API key + pull-agent endpoints (published versions) + agent rate limit (16 tests)
│   ├── test_serving_status.py  # Agent reports served serials; live/updating/behind per nameserver; zone page, dashboard + API (24 tests)
│   ├── test_agent_stage.py     # Agent --stage: writes and checks files + include, never reloads named; refused once switched; first normal run after the switch changes nothing; files 0644 whatever the umask (8 tests)
│   ├── test_agent_version.py   # Agent reports its version; check-in recorded; Outdated/Unknown/Stale/Never shown; API key masked, shown once, regenerate (18 tests)
│   ├── test_api_tokens.py      # Personal API tokens: SSO use, roles, hash-only, expiry, revoke, show-once (26 tests)
│   ├── test_audit_trail.py     # Audit old → new values (UI, API, /admin/), client IP, log lines after commit only, syslog handler (30 tests)
│   ├── test_e2e_fixes.py       # Live-test fixes: long TXT split, named load check (app + agent), CAA/host-name/CNAME-target rules, orphan PTRs (50 tests)
│   ├── test_bug_sweep.py       # Re-sync on zone/NS changes, name/priority/SRV validation, sync lock + audit de-dup, central cleanup, agent partial failure (67 tests)
│   ├── test_bug_sweep_2.py     # One-line values, inactive nameservers kept on zone edit, sync_zones publishes, TTL 0, no password-reset pages (15 tests)
│   ├── test_bug_sweep_3.py     # Agent reload retry, zone save vs sync, /admin/ bulk delete + lockout, serial reuse, blocking input, record paging (40 tests)
│   ├── test_bug_sweep_4.py     # Secure cookies, audit API access, usernames on audit entries, form errors, API 400s, null MX/SRV, null bytes, landing page (48 tests)
│   ├── test_bug_sweep_5.py     # Zone rename/delete, Docker nameservers, /healthz/, silent-agent alerts, certbot hook, DEBUG (39 tests)
│   ├── test_generator.py       # Zone engine: _bump_serial, _quote_txt, build_zone, file layout (33 tests)
│   ├── test_login_lockout.py   # Real client IP despite fake X-Forwarded-For; lockout before password; /api/token/ shares it (15 tests)
│   ├── test_models.py          # Zone, Record, AuditLog, NameServer (12 tests)
│   ├── test_permissions.py     # IsStaffOrReadOnly (21 tests)
│   ├── test_ptr.py             # Subnet → reverse zone name; PTR create/update/move with A/AAAA records, reverse zone auto-create, rollback on failure, form rows shown per type (UI + API) (48 tests)
│   ├── test_record_targets.py  # CNAME/NS/PTR/MX/SRV targets: missing trailing dot fixed or rejected (25 tests)
│   ├── test_sso_pipeline.py    # SSO never links to the session user or by email (4 tests)
│   ├── test_superuser_staff.py # Superuser always saved as staff (4 tests)
│   ├── test_template_tags.py   # rtype_class, url_replace (21 tests)
│   ├── test_update_agent_script.py # agents/update-agent.sh in a sandbox: update, no-op, rollback, downgrade guard (6 tests)
│   ├── test_user_menu_role.py  # User-menu role badge: Superuser / Staff / User (3 tests)
│   ├── test_validators.py      # Record value, CNAME-conflict and duplicate validation (form + API) + named-checkzone error text (49 tests)
│   ├── test_version.py         # VERSION file → APP_VERSION → template context (2 tests)
│   ├── test_zone_publish.py    # Sync publishes validated files; mid-sync edits re-sync; migration backfill (6 tests)
│   └── test_zone_soa_ns_overrides.py # SOA primary/contact and own NS records: rendering, validation, re-sync, reverse zones inherit, zone pages (43 tests)
├── pytest.ini
├── nginx/nginx.conf
├── docker/mysql/init.sql       # One-time MySQL database + user creation
├── bind_zones/                 # Generated BIND zone files (host-mounted volume)
├── staticfiles/                # collectstatic output (host-mounted volume, shared by web + nginx)
├── VERSION                     # App version shown in the footer (MAJOR.MINOR.PATCH)
├── UPDATING.md                 # How to update an install + how to release a version
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── requirements.txt
```

---

## Docker Services

| Service | Role |
|---|---|
| `bind` | Hidden BIND primary — answers no DNS queries; exists only so the `worker`'s `rndc reload` has a real `named` to talk to (see [DNS Zone Sync](#dns-zone-sync)) |
| `redis` | Celery broker and the cache behind the login lockout and API rate limits. Only reachable inside the stack's Docker network (no host port), no persistence — queued syncs are re-dispatched by beat. `web`, `worker` and `beat` get `REDIS_URL=redis://redis:6379/0` from the compose file, which overrides any `REDIS_URL` in `.env` |
| `web` | Gunicorn app server — runs migrations and collectstatic on startup |
| `worker` | Celery worker — processes the `zone_sync` queue |
| `beat` | Celery Beat — schedules periodic zone sync |
| `nginx` | Reverse proxy on port 81, serves `/static/` and `/branding/` |
| `certbot` | Not started by `up` (`profiles: ["acme"]`) — one-shot DNS-01 cert issuance, see [Let's Encrypt](#lets-encrypt-dns-01-for-managed-zones) |

> **Important:** Source code is baked into the Docker image at build time — it is **not** volume-mounted. After any code or template change you must rebuild:
> ```bash
> docker compose build && docker compose up -d
> ```

---

## DNS Zone Sync

Zone files are written to `./bind_zones/` on the host, mounted into containers at `/etc/bind/zones`.

> **Required one-time setup:** Celery Beat's schedule is stored in the database (`django-celery-beat`), not hardcoded — nothing seeds it automatically. Before `sync_dirty_zones` will ever run, create a Periodic Task in `/admin/django_celery_beat/periodictask/` pointing at `apps.dns_manager.tasks.sync_dirty_zones` on whatever interval you want (e.g. every minute) — or run the one-liner in [`INSTALL-DEBIAN.md` Part 3](../INSTALL-DEBIAN.md#part-3--turn-on-the-sync-engine-do-not-skip-this--verify-it). Without this step the `beat` container runs but never dispatches syncs, and nothing reports an error.

Any change that affects a zone file sets `is_dirty = True` (shown as *Pending Sync*): adding, editing, moving or deleting records, editing the zone's SOA settings, assigning or removing nameservers, and renaming or deleting a nameserver. The Celery Beat scheduler triggers `sync_dirty_zones` on the configured schedule, which dispatches an independent `sync_zone` task for each dirty zone. Each per-zone task:

1. Takes the zone's sync lock, so two syncs of one zone never run at once
2. Renders the zone file from a Jinja2 template
3. Validates it with `named-checkzone`
4. Atomically replaces the central file and runs `rndc reload <zone>` on the hidden primary (`rndc addzone` for a brand-new zone)
5. **Publishes** that exact file and its serial — this is the only version the nameserver agents are ever given
6. Clears the dirty flag (unless the zone was edited while it ran — then it syncs again next round) and writes an audit log entry

If a sync fails, the zone stays *Pending Sync* and is retried on every scheduled run; the audit log records the failure (with `named-checkzone`'s reason) once, not on every retry. **Meanwhile the nameservers keep serving the last published version** — a pending or broken edit never reaches them and never removes the zone from them. Each run also removes the central files of deleted or renamed zones.

**Renaming a zone:** the nameservers keep serving the last published version under the **old** name until the new name has synced; the next agent run then swaps them. If the renamed zone can't sync, the old name stays up.

**Deleting a zone** (Manage or the API) also deletes the PTR records of its hosts: those at the address of one of its `A`/`AAAA` records that point exactly at that record's name. A PTR is kept if another zone still gives the name that address. Deletes in `/admin/` leave PTR records alone.

**Serials** are `YYYYMMDDnn` and only go up. Agents fetch a zone when its serial changes, so the last serial of a deleted or renamed zone is kept: a zone created again under that name continues after it. The serial, published version and pending flag belong to the sync; they are read-only in `/admin/`, where *Mark selected zones as dirty* queues a re-sync.

**Validation on save:** the Manage UI, Django admin and REST API all check zones and records before they reach the sync pipeline:

- **Zone names** are lower-cased, lose a trailing dot and must be a valid domain name.
- **Nameserver names** lose a trailing dot and must be a valid host name (letters, digits and `-`; no `_` or spaces), because the name becomes an `NS` record in every zone the server is assigned to.
- **Record names** are stored relative to the zone: `www`, `www.example.com` and `www.example.com.` all become `www` (`@` for the apex). Spaces, invalid characters and names outside the zone are rejected. `*` wildcards and `_` labels (`_dmarc`, `_sip._tcp`) are fine. The name and zone together can have at most 253 characters.
- **Values** must be on one line — line breaks, tabs and other control characters are rejected (a line break in a TXT value would make BIND reject the whole zone). Join a long TXT value such as a DKIM key into one line; it's split into 255-character strings for you. `A`/`AAAA` must be real IPv4/IPv6 addresses, without an interface (`%eth0`); `NS`/`CNAME`/`PTR`/`MX` must be hostnames, not IPs. `SRV` values must be `weight port target`. A target of `.` means "no mail here" (`MX`, priority 0, and it must be the only `MX` at that name) or "no such service" (`SRV`, e.g. `0 0 .`). `MX` and `SRV` need a priority. SOA records can't be added (the zone's settings generate the SOA).
- **Quotes:** type TXT text without surrounding quotes; they are added for you. If you do quote it, the quotes must match up (inside them, write `\"` for a quote and `\\` for a backslash). A `CAA` value is one word or one quoted string, e.g. `0 issue "letsencrypt.org"`; anything with a `;` needs the quotes (`0 issue ";"`), because an unquoted `;` starts a comment.
- **Hostname targets** (CNAME/MX/NS/PTR/SRV): a name without a trailing dot is relative to the zone, so a target ending with the zone's own name gets the missing dot (`www.example.com` → `www.example.com.`); `www` is fine as is; any other dotted name without a dot (`www.other.org`) is rejected with a message, because it would silently become `www.other.org.example.com.`.
- **Conflicts:** a CNAME at a name that has other records (or at the apex), any record at a name that is already a CNAME, and exact duplicates are rejected. Several `A`/`AAAA` records with the same name are fine — that's how a name returns multiple IPs. Inactive records are ignored by these checks, since they aren't written to the zone file.
- **TTL:** leave it blank to use the zone's default TTL. `0` is a real TTL (don't cache) and is written as `0`.
- **Nameservers on a zone:** *Add Zone* offers only active nameservers. *Edit Zone* also lists inactive ones the zone already has, marked *(inactive)*, so saving the form doesn't unassign a nameserver you've only switched off for a while.

Everything else is still validated by `named-checkzone` at sync time.

**Zone contents you don't enter yourself:** each zone's `NS` records come from its assigned nameservers (their `name` field), the SOA primary is the first assigned nameserver, and the SOA contact is `hostmaster.<zone>.`. If that name is inside the zone (e.g. `ns1.example.com` for `example.com`), add an `A` record for it — `named-checkzone` rejects the zone without that glue.

Three optional zone settings (Edit Zone → *SOA Parameters*, or the API) change that, for example to keep a zone exactly as another system published it:

- **SOA primary server:** the host name written as the SOA primary.
- **SOA contact:** an e-mail address such as `hostmaster@example.com`; it's written as `hostmaster.example.com.` (a dot before the `@` is escaped).
- **Use the zone's own NS records:** the zone's NS set is the `NS` records you add at `@`, instead of one per assigned nameserver. Assigned nameservers still receive and serve the zone, so a server can serve a zone without being listed, and the list can name hosts that aren't BindManager nameservers. Add the `@` NS records first: the setting can't be turned on without them, because the zone would have no NS records. With this on and no SOA primary set, the SOA primary is the first of those NS records.

Left blank or off, they change nothing. A reverse zone created automatically for an `A`/`AAAA` record copies the forward zone's three settings, including its own NS records.

**Reverse zones and PTR records:**

- **Create a reverse zone from a subnet:** in *Add Zone*, leave the name blank and enter the subnet in *Subnet* — `192.0.2.0/24` becomes `2.0.192.in-addr.arpa`, `2001:db8::/32` becomes `8.b.d.0.1.0.0.2.ip6.arpa`, and the zone type and IP version are set for you. Reverse zones follow label boundaries, so IPv4 subnets must be `/8`, `/16` or `/24` and IPv6 prefixes a multiple of 4. The API takes the same thing as `"subnet"` on `POST /api/v1/zones/`.
- **PTR with an A/AAAA record:** tick *Create or update the PTR record* when adding or editing an `A`/`AAAA` record (`"sync_ptr": true` in the API). The PTR goes into the most specific reverse zone that covers the address, pointing at the record's full name, with the same TTL. If the address already has one PTR it is updated; if it has several, they're left alone with a warning. When an edit changes the IP, this record's PTR at the old address is removed. If no reverse zone covers the address, one is created for its `/24` (IPv4) or `/64` (IPv6), served by the same nameservers as the record's zone; an existing wider reverse zone (e.g. a `/16`) is used instead when there is one. If the record's zone has no nameservers, the new reverse zone has none either and you're warned that it can't sync until you assign some. The record, its PTR and any new reverse zone are saved together: if one fails, none is saved. On the add form the type starts as `A`, so the checkbox shows straight away; the checkbox only appears for `A`/`AAAA` (and *Priority* only for `MX`/`SRV`). PTR changes are written to the audit log; the API response lists them under `"ptr"`.

**Manual sync via CLI:** `sync_zones` runs the same `sync_zone` step as the scheduled sync — validate, write, reload, then publish to the nameserver agents — right away instead of on the next beat run. A zone that fails stays *Pending Sync*. Run it in the `worker` container: it's the one with the `rndc` key for the hidden primary.

```bash
# Sync all dirty zones
docker compose exec worker python manage.py sync_zones

# Force sync a specific zone (ignores dirty flag)
docker compose exec worker python manage.py sync_zones --zone example.com

# Force sync all zones (ignores dirty flag)
docker compose exec worker python manage.py sync_zones --all
```

---

## Let's Encrypt (DNS-01) for managed zones

BindManager doesn't run an ACME client itself — it's a DNS manager, not a
certificate manager. But `docker/certbot/` wires up
[certbot](https://certbot.eff.org/)'s manual DNS plugin to BindManager's own
REST API, so you can issue certs (including wildcards) for any zone
BindManager manages, via DNS-01.

**One-time setup:**

1. Create a dedicated BindManager user with `is_staff=True` (writes require
   staff) — don't reuse a personal admin login.
2. Set `ACME_API_USERNAME` / `ACME_API_PASSWORD` in `.env` to that account.

**Issue a cert:**

```bash
docker compose run --rm certbot certonly \
  --manual --preferred-challenges dns \
  --manual-auth-hook /opt/acme_dns_hook.py \
  --manual-cleanup-hook "/opt/acme_dns_hook.py cleanup" \
  -d example.com -d '*.example.com'
```

The hook script (`docker/certbot/acme_dns_hook.py`):

1. Logs into `/api/token/` as the service account.
2. Matches the domain being validated to a zone by name (most specific zone
   wins if you manage both `example.com` and a subdomain zone).
3. Creates a `_acme-challenge` TXT record via `/api/v1/records/`.
4. Asks the zone's own nameservers until every one that replies has the
   record, before letting certbot proceed — this covers the gap between the record existing in the database
   and the next `sync_dirty_zones` run actually writing the zone file and
   `rndc reload`-ing it (see [DNS Zone Sync](#dns-zone-sync)). It waits
   up to 10 minutes (`ACME_DNS_PROPAGATION_TIMEOUT`, in seconds) and usually
   needs 1–3. Set `ACME_DNS_NAMESERVER` to ask only one server, e.g. if the
   container can't reach the public ones.
5. On cleanup, or if the wait times out, deletes the TXT record it created.

Certs land in `./certbot/conf/live/<domain>/`. Renewal isn't automated by
this service (`docker compose run` is a one-shot job) — either re-run the
command above via cron/your own scheduler, or call
`docker compose run --rm certbot renew` on a schedule once your first cert
is issued.

---

## REST API

Full interactive documentation is available at `/api/v1/` in the app.

Every endpoint needs authentication — there are three ways:

| Method | Header | For |
|---|---|---|
| **Personal API token** | `Authorization: Token bmt_…` | Scripts and tools; **the only option for SSO (Authentik/Okta) users** |
| JWT | `Authorization: Bearer <access>` | Local accounts with a password (`/api/token/`) |
| Session | (login cookie) | The browser, while logged in |

**Personal API tokens:** user menu (top right) → **API tokens** → name it,
pick an expiry (up to `API_TOKEN_MAX_DAYS`, default 90 days; superusers can
also pick **No expiry**) → copy the
token, which is shown only once. It acts as that user with their role,
shows when and from where it was last used, and can be revoked there.
Deactivating a user stops all their tokens; a superuser can revoke all of
a user's tokens from **Manage → Users → Edit**. Only a hash is stored.
BindManager isn't told when someone is disabled in Authentik/Okta, so their
tokens keep working until they expire or are revoked — revoke them when
offboarding.

```bash
curl http://<host>:81/api/v1/zones/ -H "Authorization: Token bmt_…"
```

**JWT** (local accounts only): obtain a token first, then pass it as a Bearer header:

```bash
# Get token
curl -X POST http://<host>:81/api/token/ \
  -H "Content-Type: application/json" \
  -d '{"username": "admin", "password": "yourpassword"}'

# Use token
curl http://<host>:81/api/v1/zones/ \
  -H "Authorization: Bearer <access_token>"
```

**Permissions:** All endpoints require authentication. Write operations (POST / PUT / PATCH / DELETE) additionally require `is_staff=True`. Read operations are available to any authenticated user. The `/api/v1/agent/` endpoints authenticate with a nameserver's Agent API key instead and return the last validated version of each zone assigned to that nameserver (edits still pending sync are never served). Each agent run also records the agent's version and check-in time, shown in **Manage → Nameservers**.

**Rate limiting:** Anonymous requests 20/min, authenticated requests 300/min, pull-agent requests 300/min per nameserver key — applied to every endpoint, counted per real client IP (a faked `X-Forwarded-For` doesn't help). `/api/token/` also shares the login page's failed-login lockout (see [Security](#security)).

**Endpoints:**

| Method | Endpoint | Description |
|---|---|---|
| GET / POST | `/api/v1/zones/` | List or create zones |
| GET / PATCH / DELETE | `/api/v1/zones/{id}/` | Retrieve, update, or delete a zone |
| GET | `/api/v1/zones/{id}/records/` | List records for a specific zone |
| GET / POST | `/api/v1/records/` | List or create records |
| GET / PATCH / DELETE | `/api/v1/records/{id}/` | Retrieve, update, or delete a record |
| GET / POST | `/api/v1/nameservers/` | List or create nameservers |
| GET / PATCH / DELETE | `/api/v1/nameservers/{id}/` | Retrieve, update, or delete a nameserver |
| GET | `/api/v1/audit/` | Audit log (read-only; staff only), with old → new values and the client IP — see [Audit Log & Syslog](#audit-log--syslog) |
| GET | `/api/v1/agent/zones/` | Pull agent: zones assigned to this nameserver (`Authorization: ApiKey <key>`, not JWT) |
| GET | `/api/v1/agent/zones/{name}/` | Pull agent: the last validated (published) zone file for one assigned zone |
| POST | `/api/v1/agent/status/` | Pull agent (0.2.13+): `{"serving": {"<zone>": <serial or null>}}`, what named serves after each run |
| POST | `/api/token/` | Obtain JWT access + refresh tokens |
| POST | `/api/token/refresh/` | Refresh JWT access token |

**Reverse DNS through the API:** `POST /api/v1/zones/` accepts `"subnet": "192.0.2.0/24"` in place of `name` and fills in `name`, `zone_type` and `ip_version`. `POST`/`PATCH /api/v1/records/` accepts `"sync_ptr": true` on an `A`/`AAAA` record to create or update its PTR record (and the reverse zone if needed); the response then lists what changed under `"ptr"`. See [Reverse zones and PTR records](#dns-zone-sync).

**JWT lifetimes:** access token 15 minutes, refresh token 1 day (rotation enabled).

---

## Running Tests

```bash
# All tests (674 total)
pytest

# One module
pytest tests/test_generator.py

# One test
pytest tests/test_generator.py::TestBuildZone::test_txt_record_is_quoted

# Stop on first failure
pytest -x
```

Tests use SQLite `:memory:` — no database server required. Test settings live in `config/settings/test.py` and are picked up automatically via `pytest.ini`.

---

## Security

The following controls are active out of the box:

| Control | Detail |
|---|---|
| HTTP security headers | CSP, `Referrer-Policy`, `Permissions-Policy`, `X-Content-Type-Options`, `X-Frame-Options` set by Nginx on every response |
| Session timeout | 8 hours (configurable via `SESSION_COOKIE_AGE` in `.env`) |
| Login rate limiting | Per client IP, shared by the login page, `/admin/login/` and `/api/token/`: after 10 failed attempts within 5 minutes every attempt gets HTTP 429 — checked before the password, so even the right one is refused until it expires. The IP is the one nginx saw (`TRUSTED_PROXY_COUNT`, default 1), so a faked `X-Forwarded-For` can't dodge it or fake the IP in the audit log. Counted in Redis, shared by all workers |
| API rate limiting | DRF throttling — 20/min anonymous, 300/min authenticated, 300/min per pull-agent key, applied to every REST endpoint |
| Audit log integrity | Append-only from application code; add/change/delete disabled in the Django admin. Every change records old → new values and the client IP, including changes made in `/admin/`; entries can also be sent to syslog / a SIEM (see [Audit Log & Syslog](#audit-log--syslog)) |
| API docs | `/api/v1/` requires `is_superuser=True` — staff-only users are redirected to login |
| Personal API tokens | Only a SHA-256 hash is stored; shown once at creation; expire after at most `API_TOKEN_MAX_DAYS` (default 90), except that a superuser may create one that never expires (it stops working if they lose superuser); refused for deactivated users; revocable by the owner, or all at once by a superuser; create/revoke audited without the token |
| No password reset by email | Only `/accounts/login/` and `/accounts/logout/` are routed — Django's password reset/change pages aren't exposed (no mail server is configured, and SSO users have no local password). A superuser sets local passwords in `/admin/` or with `manage.py changepassword` |
| Dependency pinning | All packages pinned to exact versions in `requirements.txt` |
| Least privilege | Container drops to a non-root `django` user at runtime via `gosu` |

With HTTPS:
- **Secure cookies** (`SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`) turn on by themselves when every `CSRF_TRUSTED_ORIGINS` entry is `https://`. Signing in over plain HTTP then no longer works; `SECURE_COOKIES=True` or `False` in `.env` overrides it.
- **Debug pages** are always off with `DJANGO_SETTINGS_MODULE=config.settings.production`. Otherwise `DJANGO_DEBUG` decides (default off): never turn it on where others can reach the app, because error pages then show settings and code.
- **HSTS** is off unless you set `DJANGO_SETTINGS_MODULE=config.settings.production` in `.env`: one year, with subdomains and preload. Browsers remember it, so turn it on only once HTTPS works for good.

Known gaps (require additional tooling or infrastructure decisions):
- First-time SSO users get Staff automatically — anyone who can sign in through your Okta/Authentik application can manage DNS. Restrict who may use that application in the identity provider
- No MFA support
- No audit log archival/retention policy in the app (forward it to syslog / a SIEM to keep it elsewhere)
- TLS termination is the deployer's responsibility

---

## Audit Log & Syslog

Every action is written to the audit log (**Manage → Audit Log**,
`GET /api/v1/audit/`, read-only in `/admin/`):

| Area | Events |
|---|---|
| Sign-in | Login, logout, failed login (username tried) |
| Zones | Created, updated, deleted |
| Records | Added, updated, deleted, including PTR records changed automatically |
| Sync | Zone synced (serial), sync failed (BIND's reason) |
| Nameservers | Added, updated, deleted, API key regenerated; *Alert* when its agent stops checking in, and when it is back |
| Users | Created, updated (including role changes), deleted |
| API tokens | Created, revoked |

Each entry has the time, action, user (`system` for syncs and alerts; the name is kept
when the user is deleted), the client IP
and what was changed. Updates list **old → new** values, for example
`Updated A "www" in example.com: value: 192.0.2.10 → 192.0.2.20; TTL: zone default → 300`;
deletions keep what the object was. Changes made through the API start with
`[API]`, and changes made in the Django admin (`/admin/`, any model) with
`[admin]`. Passwords, API tokens and nameserver API keys are never written —
only that a password changed.

### Sending it to syslog / a SIEM

Each entry is also written as one line to the container log
(`docker compose logs web worker`), once its change is committed. To send
the same lines to a syslog server, set in `.env` and restart
(`docker compose up -d`):

| Variable | Default | Meaning |
|---|---|---|
| `AUDIT_SYSLOG_ADDRESS` | *(unset: off)* | `host` or `host:port` (port 514 by default); `[2001:db8::5]:514` for IPv6 |
| `AUDIT_SYSLOG_PROTOCOL` | `udp` | `udp` or `tcp` (TCP messages end with a newline, which rsyslog and syslog-ng expect) |
| `AUDIT_SYSLOG_FACILITY` | `local0` | Syslog facility: `local0` … `local7`, `user`, `auth`, … |
| `AUDIT_SYSLOG_HOSTNAME` | container hostname | Host name written in each message — set it to the app server's name |
| `AUDIT_LOG_FORMAT` | `kv` | `kv` (key=value) or `json`; applies to the container log too |

Messages are RFC 5424, app name `bindmanager`, message ID `audit`, severity
info:

```
<134>1 2026-12-08T01:13:49.962Z dns-app bindmanager - audit - audit_id=9 time=2026-12-08T01:13:49+00:00 action=update user=admin ip=198.51.100.7 entity=record id=3 detail="Updated A \"api\" in example.com: value: 192.0.2.20 → 192.0.2.21; TTL: zone default → 600"
```

With `AUDIT_LOG_FORMAT=json` the part after `audit - ` is one JSON object
with the keys `audit_id`, `time`, `action`, `user`, `ip`, `entity`, `id`,
`detail` and `app`.

Good to know:

- **TLS is not built in.** To encrypt, send to an rsyslog or syslog-ng on the
  app host (or nearby) and forward from there over TLS.
- **Syslog can't take the app down.** Nothing connects at startup, every
  send has a 2-second timeout, and after a failure lines are dropped for 30
  seconds at a time, with one warning in the container log, until the server
  answers again. Anything not sent is still in the audit log in the
  database, which stays the full record. A wrong setting (e.g.
  `AUDIT_SYSLOG_PROTOCOL=tls`) stops the app at startup with a clear error.
- A very long detail is cut at 4,000 characters in the log line only.
- Docker containers send from the host's address; allow it on the syslog
  server's firewall.

---

## Monitoring

Two addresses for a monitoring system (Uptime Kuma, Zabbix, …). They need no
sign-in and answer `200` when all is well, `503` when not:

| URL | `503` when |
|---|---|
| `/healthz/` | the database or Redis can't be reached, or the scheduled sync hasn't run for 5 minutes (`SYNC_STALE_AFTER_MINUTES`) |
| `/healthz/agents/` | any of those, or an active nameserver's agent hasn't checked in for 10 minutes |

```json
{"status": "ok", "checks": {"database": "ok", "cache": "ok", "sync": "ok", "agents": "ok"}}
```

They don't say which nameserver or why; that is under **Manage →
Nameservers** and in the container log. Use the app's normal host name:
others are refused with `400`. After a restart, `/healthz/` can report
`sync` as an error for up to a minute, until the first sync has run.

**Silent agents** are also reported in the audit log: one *Alert* entry when an
agent hasn't checked in for 10 minutes, and one when it is back. Each is a log
line too and goes to syslog / Graylog if set up, where you can alert on
`action=alert`. An agent that has never checked in isn't reported. After the app itself was
down, it waits 10 minutes before reporting any, so the agents can check in
first. These alerts
come from the scheduled sync, so monitor `/healthz/` as well.

---

## White-Label Branding

BindManager is designed to be sold and deployed under a customer's own brand. The logo, favicon, and application name are all configurable without modifying or rebuilding the image — each customer deployment is fully white-labelled through their `.env` file and a `branding/` folder.

### What changes

| Variable / File | Where it appears |
|---|---|
| `BRANDING_APP_NAME` | Browser tab title, login page heading, login page subtitle, footer (topbar always shows "DNS Manager"; the footer also shows the version from `VERSION`) |
| Logo file / `BRANDING_LOGO_URL` | Topbar (next to app name), login page |
| Favicon file / `BRANDING_FAVICON_URL` | Browser tab icon |

### Option A — File drop (recommended)

Create `./branding/` in the checkout (it isn't in git, so your files are never committed or overwritten by an update) and put the customer's files in it — Nginx serves them directly with no Django involvement and no restart needed.

```
branding/
  logo.webp       ← customer logo (.svg / .png / .webp / .jpg accepted)
  favicon.ico     ← customer favicon (.ico or .png accepted)
```

> **No built-in default logo is shipped.** Until you add one (here or via
> `BRANDING_LOGO_URL`), the topbar and login page show just the app name
> and the browser shows no favicon.

The app picks up the new files automatically on the next page load. Delete the old file if switching formats (e.g. replacing `logo.webp` with `logo.png`).

### Option B — Environment variables

Set these in the customer's `.env` to use externally hosted assets (e.g. from a CDN) or to override the app name:

```ini
# Customer's application name
BRANDING_APP_NAME=Acme DNS Manager

# Externally hosted assets (optional — use Option A instead if self-hosting)
BRANDING_LOGO_URL=https://cdn.acme.com/logo.png
BRANDING_FAVICON_URL=https://cdn.acme.com/favicon.ico
```

### Priority chain

```
BRANDING_*_URL env var  →  ./branding/ file  →  built-in default
```

Env-var URLs take priority over volume files. Customers who prefer CDN delivery can set the env-var URLs and skip the folder entirely.

---

## SSO (Optional)

SSO users are automatically created with `is_staff=True` (granting access to `/manage/` and `/dashboard/`). `is_superuser=True` can be granted via the User Manager page (`/manage/users/`) by an existing superuser. `/admin/` requires `is_superuser=True`. A superuser is always saved as staff too.

Each SSO identity gets its own account. It is never linked to an existing local account, whether by matching email or because someone was already logged in when the SSO sign-in completed. To give an SSO user more rights, edit their own account in **Manage → Users**.

SSO accounts have no BindManager password, so `/api/token/` (JWT) isn't available to them. To use the API they create a **personal API token** (user menu → **API tokens**) — see [REST API](#rest-api). When someone leaves, deactivate them in **Manage → Users** (or revoke their tokens there): BindManager isn't told when an account is disabled in Authentik/Okta.

SSO is disabled by default. When enabled, a branded **"Continue with Okta / Authentik"** button appears on the login page. To enable, set the relevant vars in `.env`:

**Okta:**
```ini
OKTA_ENABLED=true
OKTA_BASE_URL=https://company.okta.com
OKTA_CLIENT_ID=<client-id>
OKTA_CLIENT_SECRET=<client-secret>
```

**Authentik:**
```ini
AUTHENTIK_ENABLED=true
AUTHENTIK_OIDC_ENDPOINT=https://auth.example.com/application/o/bindmanager/
AUTHENTIK_CLIENT_ID=<client-id>
AUTHENTIK_CLIENT_SECRET=<client-secret>
```

Then rebuild:
```bash
docker compose build && docker compose up -d
```

### Authentik Provider Setup

When creating the OAuth2/OpenID provider in Authentik:

1. **Client type:** Confidential
2. **Redirect URI:** `http(s)://<your-host>:<port>/auth/complete/authentik/`
   - Example (dev): `http://192.0.2.10:81/auth/complete/authentik/`
   - Example (prod): `https://dns.example.com/auth/complete/authentik/`
   - The redirect URI field is a tag input — type the URI then press **Enter** to confirm it as a chip before saving, otherwise Authentik silently discards it
3. **Signing Key:** Under *Advanced protocol settings*, assign a signing key (e.g. `authentik Self-signed Certificate`). Without this the JWKS endpoint returns `{}` and login fails with a `KeyError: 'keys'` error.

---

## Updating

Full steps, including backups, nameserver agents and rollback, are in
[`UPDATING.md`](../UPDATING.md). The short version, on the app host:

```bash
git pull
docker compose up -d --build
docker compose restart nginx     # otherwise nginx may serve 502s after the rebuild
```

Database migrations and `collectstatic` run automatically when `web`
starts. Afterwards, the page footer should show the new version.

Nameservers only need updating when a release changes the agent:
**Manage → Nameservers** marks any agent older than the one the app ships
as *Outdated* (or *Unknown*). On each of those, as root:
`cd /root/bindmanager && git pull && ./agents/update-agent.sh`.

### Versioning

The app version lives in the one-line `VERSION` file at the top of the repo
(`MAJOR.MINOR.PATCH`). Django reads it at startup into `APP_VERSION`, and
every page's footer shows it (after login — not on the login page). Each
release is also a git tag (`v0.2.0`, …).

- **Which version am I running?** Look at the footer, or `cat VERSION` in
  the checkout. `git show origin/main:VERSION` (after `git fetch`) shows the
  latest.
- **Releasing:** bump `VERSION` (patch = fixes, minor = features, major =
  needs manual steps), commit, then `git tag -a vX.Y.Z -m "vX.Y.Z"` and
  `git push && git push --tags`. Details in
  [`UPDATING.md`](../UPDATING.md#releasing-a-new-version-maintainers).
- **The agent** has its own `AGENT_VERSION` (in `agents/bindmanager_agent.py`),
  set to the release number whenever the agent changes. Each agent reports
  it on every run; Manage → Nameservers shows it with the last check-in and
  flags *Outdated*, *Unknown* (agents before 0.2.4), *Never* and *Stale*
  (no check-in for 10 minutes) — the dashboard shows a notice too.
- **Is my change live?** Agents 0.2.13+ also report the serial named is
  serving for each zone (`rndc zonestatus`). The zone page shows each
  nameserver as ✓ live, ⏳ updating (its agent hasn't run since the change)
  or ✗ behind (it ran and still serves an older version, or has been silent
  for 10 minutes since); the dashboard lists every zone that is behind, and
  `GET /api/v1/zones/{id}/` returns the same as `serving`. Older agents show
  as *?* until updated.

---

## Common Commands

```bash
# View logs
docker compose logs -f
docker compose logs -f web

# Run a Django management command
docker compose exec web python manage.py <command>

# Open a Django shell
docker compose exec web python manage.py shell

# Apply migrations after a model change
docker compose exec web python manage.py migrate

# Stop all containers
docker compose down

# Full reset — with no Docker-managed volumes left, this is now equivalent to `docker compose down`.
# ./staticfiles/, ./bind_zones/, and ./branding/ are host folders and survive regardless; delete
# ./staticfiles/ manually and re-run collectstatic if you want to force-regenerate it.
docker compose down -v
```

---

## Networking Notes

Containers use `host.docker.internal` (mapped via `extra_hosts: host-gateway`) to reach services on the VM host. If MySQL runs on a **separate machine**, replace `host.docker.internal` in `.env` with that machine's IP.

To confirm MySQL grants allow Docker connections:

```sql
SELECT user, host FROM mysql.user WHERE user = 'bindmanager';
-- 'host' should show '%' or the Docker subnet (172.x.x.x)
```
