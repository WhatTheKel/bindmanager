# Updating BindManager

How to move an existing install to the latest code on `main`. There are two
halves, updated separately:

| Where | What you run | How often |
|---|---|---|
| **App host** (the Docker server) | `git pull` + rebuild the containers | Every update |
| **Each nameserver** (the pull agent) | Copy one file, only if it changed | Rarely — most updates don't touch the agent |

Your own settings and data are never in git, so an update leaves them alone:
`.env`, `.env.agent`, `.env.node`, `bind_zones/`, `staticfiles/`,
`branding/` logos, `/etc/bindmanager-agent/config.ini`, and the database
contents.

Paths below use `/opt/bindmanager` for the app checkout (as in
[`INSTALL-RHEL.md`](INSTALL-RHEL.md)) and `/root/bindmanager` for a
nameserver's checkout (as in
[`INSTALL-NAMESERVER-RHEL.md`](INSTALL-NAMESERVER-RHEL.md)). Use wherever
you actually cloned it.

---

## Part 0 — Before you update (app host)

### 0.1 See what's coming

```bash
cd /opt/bindmanager
git fetch
cat VERSION; git show origin/main:VERSION         # your version, then the latest
git log --oneline HEAD..origin/main              # the new commits (empty = already up to date)
git diff --stat HEAD origin/main                 # which files change
git diff --stat HEAD origin/main -- '*/migrations/*' .env.example agents/ docker/bind9-* docker-compose.*.yml
```

The last line tells you what needs extra attention:

| If it lists… | It means |
|---|---|
| `…/migrations/…` | The database structure changes. It's applied automatically when `web` starts, but **take the backup in 0.3** — you can't undo it without one |
| `.env.example` | A setting was added or changed. See step 1.2 |
| `agents/…` | The nameserver agent changed. Do Part 2 on every nameserver after the app is updated |
| `docker/bind9-…` or `docker-compose.agent.yml` / `.node.yml` | Only matters for Docker-based nameservers (Part 2.2 / 2.3) |

### 0.2 Check for local edits

```bash
git status --short
```

Empty output is what you want. If it lists files you changed yourself
(say `nginx/nginx.conf` or `docker-compose.yml`), `git pull` may refuse to
overwrite them. Set them aside, pull, then re-apply:

```bash
git stash          # before the pull
git stash pop      # after the pull — fix any conflicts it reports
```

### 0.3 Back up the database

Always worth doing; essential if 0.1 listed migrations. On the host that
runs MariaDB (the app host, in every install guide here):

```bash
mkdir -p /root/backups
mysqldump -u root --single-transaction --routines bindmanager \
  | gzip > /root/backups/bindmanager-$(date +%Y%m%d-%H%M%S).sql.gz
ls -lh /root/backups | tail -1        # should not be a few bytes
```

(On Debian/Ubuntu, prefix `sudo`. As OS root, `mysql`/`mysqldump -u root`
needs no password.)

---

## Part 1 — Update the app host

### 1.1 Pull the new code

```bash
cd /opt/bindmanager
git pull
```

### 1.2 Add any new settings to `.env`

Only needed if 0.1 showed `.env.example` changed. List setting names that
are in the example but missing from your `.env`:

```bash
comm -23 <(grep -o '^[A-Z_]*=' .env.example | sort) <(grep -o '^[A-Z_]*=' .env | sort)
```

Empty output = nothing to add. Otherwise copy each listed line from
`.env.example` into `.env` and set a real value. Read the comment above it in
`.env.example` — a setting may be optional.

Commented-out settings in `.env.example` (e.g. `# TRUSTED_PROXY_COUNT=1`)
are optional with safe defaults, so the command above doesn't list them.
Skim the diff of `.env.example` from 0.1 for any you might need.

> **Upgrading from 0.2.10 or older — Redis is now part of the stack.**
> `docker-compose.yml` runs its own `redis` service and points `web`,
> `worker` and `beat` at it, overriding `REDIS_URL` in `.env`. Nothing to
> do: 1.3's `up -d` starts it. Afterwards you can delete `REDIS_URL` and
> `REDIS_PASSWORD` from `.env`, and remove the host's Redis/Valkey if
> nothing else uses it. Queued tasks and lockout counters in the old Redis
> aren't carried over; beat re-dispatches dirty zones within a minute.

> **Upgrading from 0.2.11 or older — security release, rebuild from scratch.**
> 0.2.12 moves the `bind` image to Debian 13 (BIND 9.20) and nginx to 1.30.
> A plain `--build` reuses cached layers and keeps the old BIND, so run
> `docker compose build --pull --no-cache` before 1.3. No `.env` or config
> changes needed.

> **0.2.13 — update the agents to see whether changes are live.** The app
> now shows, per zone, which nameservers serve the latest version. Only
> agents 0.2.13+ report it; older ones keep working and show as *?* until
> you update them (Part 2). No config changes on the nameservers.

> **0.2.14 — per-zone SOA primary, SOA contact and own NS records.** One
> migration (0008) adds three zone settings, all blank or off, so every
> zone renders exactly as before: take the backup in 0.3. No agent update
> and no `.env` changes. See docs/REFERENCE.md, *DNS Zone Sync*, for what they do.

> **0.2.16 — agent `--stage`; port 444 no longer published.** Agent 0.2.16
> adds `--stage`, for preparing a nameserver that still serves its zones
> from another tool (`agents/README.md`), and always writes zone files and
> its include as `0644`, so a restrictive umask can't make them unreadable
> to named. Updating existing agents is optional, but until you do, Manage →
> Nameservers shows them as outdated. `docker-compose.yml` no longer
> publishes port 444, which nothing listened on. No migrations, no `.env`
> changes.

> **0.2.18 — audit trail with old → new values; optional syslog.** One
> migration (0009) adds the client IP to audit log entries: take the backup
> in 0.3. From this version every change records old → new values, changes
> made in `/admin/` are audited too, and each audit entry is also written to
> the container log. To send it to a syslog server or Graylog, add the
> commented `AUDIT_SYSLOG_*` settings from `.env.example` to `.env` (see
> docs/REFERENCE.md, *Audit Log & Syslog*); left out, nothing is sent. No
> agent update.

> **0.2.19 — bug fixes; update the agents too.** One migration (0010) adds a
> small table: take the backup in 0.3. No `.env` changes. Agent 0.2.19
> retries a failed `rndc reload` on the next run; older agents left BIND on
> the old version until the zone changed again, so update every nameserver
> (Part 2). Until then Manage → Nameservers shows them as outdated.
> Nameserver names, TXT/CAA quoting and over-long names are now checked when
> you save. Existing records aren't touched, but one that breaks these rules
> has to be corrected the next time you edit it. `/admin/login/` now has the
> same lockout as the login page.

> **0.2.20 — bug fixes; secure cookies.** One migration (0011) stores the
> user's name on each audit log entry, so it survives deleting the user: take
> the backup in 0.3. If every `CSRF_TRUSTED_ORIGINS` entry is `https://`, the
> session and CSRF cookies are now sent over HTTPS only, and signing in over
> plain HTTP (e.g. directly on port 81) stops working. Set
> `SECURE_COOKIES=False` in `.env` if you still need that.
> `GET /api/v1/audit/` now needs a staff account. AAAA values with an
> interface (`fe80::1%eth0`) are refused, because BIND rejects the whole zone
> over them. No agent update.

> **0.2.21 — Docker nameservers, zone rename and delete, health check; update
> the agents too.** One migration (0012): take the backup in 0.3. No `.env`
> changes needed. After a rename, nameservers keep serving the old name until
> the new one is published. Deleting a zone also deletes the PTR records of
> its hosts. `/healthz/` is new, for monitoring, and an agent that stops
> checking in writes an *Alert* to the audit log; one that is already silent
> does so within a minute of the update (docs/REFERENCE.md, *Monitoring*).
> With `config.settings.production`, `DJANGO_DEBUG` is now ignored and debug
> is always off. Agent 0.2.21 reloads BIND when its zone list was lost.
> **Docker agent only** (`docker-compose.agent.yml`): the include file moved,
> so follow *From a version before 0.2.21* in `docker/bind9-agent/README.md`.

### 1.3 Rebuild and restart

```bash
docker compose up -d --build
docker compose restart nginx
```

- `--build` rebuilds the image with the new code; containers are only
  recreated if something changed. The app is unavailable for a few seconds
  while `web` restarts.
- On start, `web` runs `migrate` (database changes) and `collectstatic`
  (CSS/JS) by itself — nothing to run by hand.
- `--build` reuses cached layers, so it does **not** pick up new Debian
  security packages (BIND, OpenSSL, …). For a security update, rebuild from
  scratch first: `docker compose build --pull --no-cache`, then run the
  `up` command above.
- **Always restart nginx afterwards.** nginx looks up the `web` container's
  address once, when it starts. A rebuild can give `web` a new address, and
  nginx then answers every page with **502 Bad Gateway** until restarted.

### 1.4 Check it

```bash
docker compose ps                                  # all running, none restarting
docker compose logs --since 5m web | grep -iE 'error|traceback|migrat'
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:81/accounts/login/   # 200
docker compose logs --since 5m worker | grep -iE 'error|traceback'
```

Then log in: the page footer shows the version (`vX.Y.Z`), which should now
match `cat VERSION`. Open a zone. Within a couple of minutes of an edit, the zone
should stop showing as unsynced — that confirms the worker and sync schedule
survived the update.

---

## Part 2 — Update each nameserver's agent

**Skip this entirely if 0.1 listed nothing under `agents/`** (or, for Docker
nameservers, `docker/bind9-…` and their compose file). The agent talks to a
stable API, so app-only updates never require touching nameservers.

**Which agents need it:** after updating the app, open **Manage →
Nameservers**. The *Agent* column shows the version each nameserver's agent
last reported (it checks in every 2 minutes), and the subtitle shows the
latest agent version the app ships. Anything marked **Outdated** or
**Unknown** (agents from before 0.2.4 don't report a version)
should be updated below. **Stale** means the agent stopped checking in —
look at its timer and journal.

Pick the section that matches how that nameserver was installed.

### 2.1 Agent installed on the host (systemd timer — the install guides' default)

Run the update script as root:

```bash
cd /root/bindmanager
git pull                          # fetches the latest update-agent.sh too
./agents/update-agent.sh          # add --check to only see whether an update is due
```

It finds the installed agent, its Python (e.g. `python3.9` on RHEL 8) and
`config.ini` from the systemd unit, checks the new agent runs, backs up the
old one, installs the new one, dry-runs it against the app — **putting the
old one back if that fails** — and runs it once so **Manage → Nameservers**
shows the new version straight away. It never changes `config.ini` or the
systemd units (it tells you if the units changed; see below).

**No clone on the nameserver?** Download the script and let it download the agent:

```bash
curl -fsSLO https://raw.githubusercontent.com/WhatTheKel/bindmanager/main/agents/update-agent.sh
bash update-agent.sh              # --ref v0.2.4 installs a specific release
```

No internet on the nameserver? Copy `bindmanager_agent.py` over (e.g. `scp`
from the app host) and run `bash update-agent.sh --source ./bindmanager_agent.py`.

<details><summary>Doing it by hand instead</summary>

```bash
cd /root/bindmanager && git pull
cmp agents/bindmanager_agent.py /opt/bindmanager-agent/bindmanager_agent.py \
  && echo "agent already current" \
  || \cp -f agents/bindmanager_agent.py /opt/bindmanager-agent/
```

No restart needed: the timer starts the script fresh every run, so the next
run (within 2 minutes) uses the new version.

</details>

Check it by hand if you like:

```bash
python3 /opt/bindmanager-agent/bindmanager_agent.py --version    # RHEL 8: python3.9
python3 /opt/bindmanager-agent/bindmanager_agent.py \
  --config /etc/bindmanager-agent/config.ini --dry-run -v
journalctl -u bindmanager-agent --since '-5 min'
```

**Only if `agents/systemd/` changed too** (0.1 shows it), re-install the unit
files. On RHEL 8, re-apply the Python 3.9 edit — copying the unit resets it:

```bash
\cp -f agents/systemd/bindmanager-agent.{service,timer} /etc/systemd/system/
sed -i 's|/usr/bin/python3 |/usr/bin/python3.9 |' /etc/systemd/system/bindmanager-agent.service   # RHEL 8 only
systemctl daemon-reload
```

**If `agents/config.example.ini` changed,** compare it with your
`/etc/bindmanager-agent/config.ini` and add any new settings by hand. Never
copy the example over your config — it would wipe your API key and paths.

### 2.2 Agent in Docker, BIND on the host (`docker-compose.agent.yml`)

```bash
cd /root/bindmanager
git pull
docker compose --env-file .env.agent -f docker-compose.agent.yml up -d --build
```

### 2.3 BIND and agent together in Docker (`docker-compose.node.yml`)

```bash
cd /root/bindmanager
git pull
docker compose -f docker-compose.node.yml up -d --build
```

For BIND security updates, first run
`docker compose -f docker-compose.node.yml build --pull --no-cache`; `--build`
alone reuses the cached packages.

This restarts the container, so this nameserver stops answering for a few
seconds. With more than one nameserver, update them one at a time.

### 2.4 Single-server installs

If the app and BIND are on the same machine
([`INSTALL-RHEL.md`](INSTALL-RHEL.md) or
[`INSTALL-DEBIAN.md`](INSTALL-DEBIAN.md)), the agent was installed from the
same checkout. Part 1's `git pull` already fetched the new agent; just run
`./agents/update-agent.sh` in `/opt/bindmanager` (it pulls again, harmlessly).

---

## Rolling back

If an update misbehaves, go back to the commit you were on.

```bash
cd /opt/bindmanager
git log --oneline -10               # find the commit before the update
git checkout <old-commit>
```

**If the update had no migrations** (0.1 listed none), just rebuild:

```bash
docker compose up -d --build && docker compose restart nginx
```

**If it had migrations,** the database has already moved to the new
structure, and the old code may fail against it. Restore the backup from 0.3
first:

```bash
docker compose stop web worker beat
gunzip -c /root/backups/bindmanager-<timestamp>.sql.gz | mysql -u root bindmanager
docker compose up -d --build && docker compose restart nginx
```

Anything changed in the app after that backup (zones, records, users) is lost
by the restore, so keep the gap short.

To return to the latest code later: `git checkout main && git pull`, then
Part 1 again.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `git pull` says *Your local changes would be overwritten* | You edited tracked files. Use `git stash` / `git stash pop` as in 0.2 |
| Build fails at `apt-get … exit code: 100` | Usually a temporary failure downloading Debian packages. Re-run `docker compose up -d --build`; the old containers keep running until a build succeeds |
| Every page is **502 Bad Gateway** after the rebuild | nginx still points at the old `web` container. `docker compose restart nginx` |
| `web` keeps restarting; logs show a migration error | Read the error in `docker compose logs web`. Don't loop restarts — roll back (restore the backup, check out the old commit) and report the error |
| Zones stay unsynced after the update | `docker compose logs worker` for errors; check the "Sync dirty zones" periodic task is still enabled in `/admin/` → **Periodic tasks** |
| One zone stays **Pending Sync**; the audit log shows `NS 'ns3.example.com' has no address records` | A nameserver assigned to the zone has a name inside that zone but no `A`/`AAAA` record there. Add it (e.g. `ns3 A <its address>`) in the zone; the next sync publishes it and everything pending. Until then the nameservers keep serving the last good version |
| A reverse zone made by *Create or update the PTR record* stays **Pending Sync** | The forward zone had no nameservers, so neither does the new reverse zone. Assign nameservers under **Edit Zone** |
| Login page says *Too many failed login attempts* | 10 failed logins from that IP in 5 minutes; it clears 5 minutes after the last one. To clear it now: `docker compose exec web python manage.py shell -c "from django.core.cache import cache; cache.delete('login_fail:<client-ip>')"` (the IP is in the audit log's failed-login entries) |
| Manage → Nameservers shows an agent as *Stale* | That nameserver's agent stopped checking in: `systemctl status bindmanager-agent.timer` and `journalctl -u bindmanager-agent -n 50` on it |
| A script gets `401` with `Authorization: Token bmt_…` | The token was revoked, has expired, or its user was deactivated — the response's `detail` says which. Create a new one under user menu → **API tokens** |
| Nameserver agent logs `not reloaded, will retry next run` | `rndc reload` failed for that zone; the message ends with rndc's reason. The new file is in place and every run tries again (agent 0.2.19+). If it keeps failing, check `rndc status` on that server |
| The audit log shows *Agent on … has stopped checking in* | As for *Stale* above. A second entry follows when it is back |
| Nameserver agent logs `401` after an update | The app didn't change keys on update — check `api_key` in `config.ini` still matches the nameserver's key in **Manage > Nameservers** |

---

## Releasing a new version (maintainers)

The version shown in the page footer comes from the `VERSION` file at the
top of the repo. When pushing changes that users should pick up:

1. Bump `VERSION` — `MAJOR.MINOR.PATCH`: patch for fixes, minor for new
   features, major for changes that need manual steps (new required `.env`
   settings, agent changes that must be rolled out together with the app).
2. **If `agents/bindmanager_agent.py` changed** in this release, set its
   `AGENT_VERSION` to the same number and copy the file to
   `docker/bind9-agent/` and `docker/bind9-node/` (the three must stay
   identical). That's what marks older agents as *Outdated* in Manage →
   Nameservers. Leave it alone if the agent didn't change.
3. Commit it with the changes, then tag and push the tag:

   ```bash
   git tag -a v0.2.0 -m "v0.2.0"
   git push && git push --tags
   ```

Users can then see what they run in the footer and compare with
`git show origin/main:VERSION`. Nothing breaks if you forget to bump it — the
footer just shows the old number.

---

## Quick reference

```bash
# App host
cd /opt/bindmanager
mkdir -p /root/backups
git fetch && git diff --stat HEAD origin/main -- '*/migrations/*' .env.example agents/
mysqldump -u root --single-transaction --routines bindmanager | gzip > /root/backups/bindmanager-$(date +%Y%m%d-%H%M%S).sql.gz
git pull
docker compose up -d --build && docker compose restart nginx

# Each nameserver — only if Manage → Nameservers shows its agent as Outdated/Unknown
cd /root/bindmanager && git pull && ./agents/update-agent.sh
```
