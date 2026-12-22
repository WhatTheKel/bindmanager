#!/usr/bin/env python3
"""
BindManager pull agent.

Runs on each physical BIND nameserver (not on the BindManager app server).
On every invocation it:

  1. Authenticates to BindManager's REST API with this server's NameServer
     API key (Manage > Nameservers in the web UI, or Django admin).
  2. Fetches the list of zones assigned to this server + their current serial.
  3. For any zone whose serial differs from what's on disk, fetches the
     rendered zone content, validates it with named-checkzone, and writes it
     atomically (temp file + os.replace, same pattern BindManager's own
     writer.py uses server-side).
  4. Regenerates a BIND config include listing every assigned zone, so zones
     added/removed centrally show up here without hand-editing named.conf.
  5. Runs `rndc reload` — a single full reload if the zone topology changed
     (add/remove), otherwise a per-zone `rndc reload <zone>` for each zone
     whose content changed.
  6. Reports the serial named is serving for each assigned zone, so the app
     can show which nameservers have the latest version.

With --stage it does steps 1-4 only (files and include, each checked with
named-checkzone / named-checkconf) and never reloads named: for preparing a
server whose named.conf doesn't include this agent's file yet. Once the
include is switched over and named reloaded, normal runs find every file
already current and change nothing. --stage refuses to run once named
serves the files it wrote (the server has been switched over).

Only stdlib is used so this can run on a bare nameserver with no pip installs.

Deploy: cron or a systemd timer calling `bindmanager_agent.py --once` every
few minutes. See agents/systemd/ and agents/config.example.ini.
"""
from __future__ import annotations

import argparse
import configparser
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

# Bump to the app release number whenever this file changes (UPDATING.md,
# "Releasing"). Sent as the User-Agent on every request; the app shows it
# per nameserver in Manage > Nameservers and flags agents older than its own
# copy of this file.
AGENT_VERSION = '0.2.21'

log = logging.getLogger('bindmanager_agent')

# Matches the "; Serial" comment zone.j2 renders next to the SOA serial
# (apps/dns_manager/zone_engine/templates/zone.j2). If that template's
# comment format ever changes, local_serial() below returns None forever —
# harmless (every zone just looks "changed" every poll, gets rewritten and
# reloaded needlessly) but worth knowing if reload activity looks wrong.
_SERIAL_RE = re.compile(r'(\d+)\s*;\s*[Ss]erial')


@dataclass
class Config:
    api_url: str          # e.g. https://bindmanager.example.com/api/v1
    api_key: str
    zones_dir: Path
    named_conf_include: Path | None
    rndc_bin: str
    checkzone_bin: str
    checkconf_bin: str
    lock_file: Path
    manifest_file: Path
    timeout: int

    @classmethod
    def from_file(cls, path: Path) -> 'Config':
        cp = configparser.ConfigParser()
        if not cp.read(path):
            raise SystemExit(f'Could not read config file: {path}')
        s = cp['agent']
        include = s.get('named_conf_include', fallback='')
        return cls(
            api_url=s['api_url'].rstrip('/'),
            api_key=s['api_key'],
            zones_dir=Path(s.get('zones_dir', '/etc/bind/zones')),
            named_conf_include=Path(include) if include else None,
            # Bare command names, PATH-resolved — matches writer.py's own
            # named-checkzone call server-side. Absolute paths vary by distro
            # (e.g. Debian bookworm ships named-checkzone/-checkconf under
            # /usr/bin, not /usr/sbin); override in config.ini if $PATH
            # doesn't cover it for your init system.
            rndc_bin=s.get('rndc_bin', 'rndc'),
            checkzone_bin=s.get('checkzone_bin', 'named-checkzone'),
            checkconf_bin=s.get('checkconf_bin', 'named-checkconf'),
            lock_file=Path(s.get('lock_file', '/var/lock/bindmanager_agent.lock')),
            manifest_file=Path(s.get('manifest_file', '/var/lib/bindmanager-agent/managed_zones.json')),
            timeout=s.getint('timeout', fallback=15),
        )


class ApiError(Exception):
    pass


def _api_request(cfg: Config, path: str, body: dict | None = None) -> dict | list | None:
    headers = {
        'Authorization': f'ApiKey {cfg.api_key}',
        'Accept': 'application/json',
        'User-Agent': f'bindmanager-agent/{AGENT_VERSION} '
                      f'(python {sys.version_info.major}.{sys.version_info.minor})',
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(f'{cfg.api_url}{path}', data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode('utf-8')) if raw else None
    except urllib.error.HTTPError as exc:
        raise ApiError(f'{path} -> HTTP {exc.code}: {exc.read().decode("utf-8", "replace")}') from exc
    except urllib.error.URLError as exc:
        raise ApiError(f'{path} -> {exc.reason}') from exc


def fetch_assigned_zones(cfg: Config) -> list[dict]:
    return _api_request(cfg, '/agent/zones/')


def fetch_zone_content(cfg: Config, name: str) -> dict:
    return _api_request(cfg, f'/agent/zones/{name}/')


def load_manifest(cfg: Config) -> dict[str, int]:
    if not cfg.manifest_file.exists():
        return {}
    return json.loads(cfg.manifest_file.read_text(encoding='utf-8'))


def save_manifest(cfg: Config, manifest: dict[str, int]) -> None:
    cfg.manifest_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.manifest_file.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding='utf-8')


def local_serial(cfg: Config, name: str) -> int | None:
    zone_file = cfg.zones_dir / f'{name}.zone'
    if not zone_file.exists():
        return None
    match = _SERIAL_RE.search(zone_file.read_text(encoding='utf-8', errors='replace'))
    return int(match.group(1)) if match else None


# Zone files and the include are read by named, often as another user (or in
# a container): readable by all, whatever umask the agent was started with.
FILE_MODE = 0o644


def write_zone_file(cfg: Config, name: str, content: str) -> None:
    cfg.zones_dir.mkdir(parents=True, exist_ok=True)
    dest = cfg.zones_dir / f'{name}.zone'
    tmp = cfg.zones_dir / f'{name}.zone.tmp'
    tmp.write_text(content, encoding='utf-8')
    os.chmod(tmp, FILE_MODE)
    try:
        # -k fail: named refuses a primary zone with a bad host name, but
        # named-checkzone on its own only warns, so a zone could pass here
        # and then not load.
        result = subprocess.run(
            [cfg.checkzone_bin, '-k', 'fail', name, str(tmp)], capture_output=True, text=True,
        )
        if result.returncode != 0:
            # named-checkzone/-checkconf report errors on stdout, not stderr
            raise RuntimeError(f'named-checkzone rejected {name}:\n{result.stdout}{result.stderr}')
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def restore_zone_file(cfg: Config, name: str, content: str | None) -> None:
    """Put back the zone file from before this run (or remove a new one) and
    reload it, after named refused the new file."""
    dest = cfg.zones_dir / f'{name}.zone'
    if content is None:
        dest.unlink(missing_ok=True)
        return
    tmp = cfg.zones_dir / f'{name}.zone.tmp'
    tmp.write_text(content, encoding='utf-8')
    os.chmod(tmp, FILE_MODE)
    tmp.replace(dest)
    try:
        reload_zone(cfg, name)
    except RuntimeError as exc:
        log.error('reloading the restored %s failed: %s', name, exc)


def remove_zone_file(cfg: Config, name: str) -> None:
    (cfg.zones_dir / f'{name}.zone').unlink(missing_ok=True)


def write_named_conf_include(cfg: Config, zones: list[dict]) -> bool:
    """Write the include; True if that changed it (named must then reload it)."""
    if cfg.named_conf_include is None:
        return False
    lines = [
        '// Managed by bindmanager_agent.py — do not edit by hand.',
        '// Add `include "%s";` to named.conf once.' % cfg.named_conf_include,
        '',
    ]
    for z in sorted(zones, key=lambda z: z['name']):
        zone_file = cfg.zones_dir / f"{z['name']}.zone"
        lines.append(
            f'zone "{z["name"]}" {{ type master; file "{zone_file}"; }};'
        )
    content = '\n'.join(lines) + '\n'
    changed = (not cfg.named_conf_include.exists()
               or cfg.named_conf_include.read_text(encoding='utf-8', errors='replace') != content)

    tmp = cfg.named_conf_include.with_suffix('.tmp')
    tmp.write_text(content, encoding='utf-8')
    os.chmod(tmp, FILE_MODE)
    try:
        result = subprocess.run(
            [cfg.checkconf_bin, str(tmp)], capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f'named-checkconf rejected generated include:\n{result.stdout}{result.stderr}')
        tmp.replace(cfg.named_conf_include)
    finally:
        tmp.unlink(missing_ok=True)
    return changed


def reload_zone(cfg: Config, name: str) -> None:
    result = subprocess.run([cfg.rndc_bin, 'reload', name], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f'rndc reload failed for {name}:\n{result.stderr}')


_LOADED_SERIAL_RE = re.compile(r'^serial:\s*(\d+)', re.MULTILINE)
LOAD_WAIT_SECONDS = 10


class StatusUnavailable(Exception):
    """rndc couldn't say what named is serving (not a "zone not loaded")."""


def loaded_serial(cfg: Config, name: str) -> int | None:
    """The serial named is serving for `name`, or None if it isn't loaded."""
    result = subprocess.run([cfg.rndc_bin, 'zonestatus', name], capture_output=True, text=True)
    output = (result.stdout or '') + (result.stderr or '')
    match = _LOADED_SERIAL_RE.search(result.stdout or '')
    if result.returncode == 0 and match:
        return int(match.group(1))
    if 'not found' in output or 'no matching zone' in output or 'not loaded' in output:
        return None
    raise StatusUnavailable(output.strip() or f'rndc exited {result.returncode}')


def wait_for_serials(cfg: Config, expected: dict[str, int]) -> dict[str, int | None]:
    """Wait for named to serve each zone at its expected serial; return the
    zones it didn't load, with the serial it is serving instead.

    `rndc reload` only queues a load and succeeds even when named then
    rejects the file and keeps the old version, so it proves nothing alone.
    """
    pending = dict(expected)
    deadline = time.monotonic() + LOAD_WAIT_SECONDS
    while True:
        serving = {}
        for name in list(pending):
            try:
                serving[name] = loaded_serial(cfg, name)
            except StatusUnavailable as exc:
                # Can't check (old BIND, rndc access): trust the reload, as
                # agents before 0.2.10 did, rather than roll back good zones.
                log.warning('cannot check that %s loaded (rndc zonestatus: %s)', name, exc)
                del pending[name]
        pending = {n: s for n, s in pending.items() if serving[n] != s}
        if not pending or time.monotonic() >= deadline:
            return {n: serving[n] for n in pending}
        time.sleep(0.5)


def report_serving(cfg: Config, names) -> None:
    """Tell the app which serial named serves for each zone. Best effort: a
    failure is logged and doesn't fail the run (an app before 0.2.13 has no
    such endpoint)."""
    try:
        serving = {}
        for name in names:
            try:
                serving[name] = loaded_serial(cfg, name)
            except StatusUnavailable as exc:
                log.debug('cannot report %s (rndc zonestatus: %s)', name, exc)
        _api_request(cfg, '/agent/status/', {'serving': serving})
    except Exception as exc:
        log.warning('could not report serving serials: %s', exc)


def reload_all(cfg: Config) -> None:
    result = subprocess.run([cfg.rndc_bin, 'reload'], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f'rndc reload failed:\n{result.stderr}')


class AlreadySwitched(Exception):
    """--stage on a server whose named already serves this agent's files."""


def check_not_switched(cfg: Config) -> None:
    """Refuse to stage once named serves the files a previous run wrote.

    Staging writes files without reloading named. On a server that has been
    switched over, that leaves named on the old version while every file
    looks current, so later normal runs would never reload it.
    """
    for name in load_manifest(cfg):
        on_disk = local_serial(cfg, name)
        if on_disk is None:
            continue
        try:
            serving = loaded_serial(cfg, name)
        except StatusUnavailable as exc:
            log.warning('cannot ask named what it serves (%s); staging anyway', exc)
            return
        if serving == on_disk:
            raise AlreadySwitched(
                f'named already serves {name} at serial {serving} from this agent\'s file: '
                f'this server has been switched over. Run without --stage.')


def sync(cfg: Config, dry_run: bool = False, stage: bool = False) -> int:
    if stage and not dry_run:
        check_not_switched(cfg)
    assigned = fetch_assigned_zones(cfg)
    assigned_by_name = {z['name']: z for z in assigned}
    if dry_run or stage:
        # Staging: named doesn't serve these files yet, so there's nothing
        # true to report (it would show every zone as behind).
        return _sync(cfg, assigned_by_name, dry_run=dry_run, stage=stage)
    # Report even when the run fails part-way: that's when it matters most.
    try:
        return _sync(cfg, assigned_by_name)
    finally:
        report_serving(cfg, assigned_by_name)


def _sync(cfg: Config, assigned_by_name: dict[str, dict], dry_run: bool = False,
          stage: bool = False) -> int:
    manifest = load_manifest(cfg)

    changed: list[str] = []
    failed: list[str] = []
    previous: dict[str, str | None] = {}   # file content before this run's write
    expected: dict[str, int] = {}          # serial each written file should load
    written: dict[str, int] = {}           # the same, kept if the reload fails; may be
                                           # newer than the list if published mid-run
    to_reload: list[str] = []              # written now, or by a run whose reload failed
    for name, zone in assigned_by_name.items():
        on_disk = local_serial(cfg, name)
        if on_disk == zone['serial']:
            # The manifest holds the serial named last took. If it differs,
            # an earlier run wrote this file but couldn't reload it.
            if name in manifest and manifest[name] != on_disk:
                log.info('zone %s: retrying the reload to serial %s', name, on_disk)
                to_reload.append(name)
                expected[name] = on_disk
            continue
        log.info('zone %s changed (disk=%s api=%s)', name, on_disk, zone['serial'])
        if dry_run:
            changed.append(name)
            continue
        # One bad zone must not hold back every other zone's update: log it,
        # keep serving whatever file this server already has, and move on.
        zone_file = cfg.zones_dir / f'{name}.zone'
        try:
            detail = fetch_zone_content(cfg, name)
            previous[name] = zone_file.read_text(encoding='utf-8') if zone_file.exists() else None
            write_zone_file(cfg, name, detail['content'])
            expected[name] = written[name] = detail['serial']
        except Exception as exc:
            log.error('zone %s not updated: %s', name, exc)
            failed.append(name)
            continue
        changed.append(name)
        to_reload.append(name)

    removed = [name for name in manifest if name not in assigned_by_name]
    for name in removed:
        log.info('zone %s no longer assigned — removing', name)
        if not dry_run:
            remove_zone_file(cfg, name)

    if dry_run:
        log.info('dry-run: %d changed, %d removed', len(changed), len(removed))
        return 0

    # Only zones with a file on disk can be loaded; a new zone whose first
    # write failed is left out until a later run succeeds.
    present = {name: z for name, z in assigned_by_name.items()
               if (cfg.zones_dir / f'{name}.zone').exists()}
    topology_changed = bool(removed) or any(name not in manifest for name in present)

    # An include that lost its zones (a recreated container, a file emptied by
    # hand) counts too: the manifest alone would say nothing changed, and named
    # would go on serving no zones.
    if write_named_conf_include(cfg, list(present.values())):
        topology_changed = True

    if stage:
        # named isn't reading these files yet: no reload, nothing to wait for.
        save_manifest(cfg, {name: written.get(name, z['serial']) for name, z in present.items()})
        log.info('staged (named not reloaded): %d written, %d removed, %d failed, '
                 '%d total assigned', len(changed), len(removed), len(failed), len(assigned_by_name))
        return 1 if failed else 0

    if topology_changed:
        try:
            reload_all(cfg)
        except RuntimeError:
            # The files and include are already in place, so the next run would
            # find nothing to do. Forgetting the zones makes it reload again.
            if present:
                save_manifest(cfg, {})
            raise
    else:
        for name in to_reload:
            # One failed reload must not hold back the other zones. The file
            # stays; the manifest (below) makes the next run try again.
            try:
                reload_zone(cfg, name)
            except RuntimeError as exc:
                log.error('zone %s not reloaded, will retry next run: %s', name, exc)
                failed.append(name)
                del expected[name]

    # A file named won't load (it keeps serving the old version) goes back to
    # the previous one, so the file on disk always matches what is served, a
    # restart of named can't take the zone down, and the next run retries.
    for name, serving in wait_for_serials(cfg, expected).items():
        if name not in previous:
            # Written by an earlier run, so there is no older file to restore
            log.error('zone %s: named did not load serial %s (serving %s); its log says why. '
                      'Will retry next run.', name, expected[name], serving)
            failed.append(name)
            continue
        log.error('zone %s not updated: named did not load serial %s (serving %s); '
                  'its log says why. Restoring the previous file.',
                  name, expected[name], serving)
        restore_zone_file(cfg, name, previous.get(name))
        changed.remove(name)
        failed.append(name)
        if name in present and previous.get(name) is None:
            del present[name]

    # 0 = named hasn't taken this zone's current version: retry next run
    new_manifest = {name: 0 if name in failed else written.get(name, z['serial'])
                    for name, z in present.items()}
    save_manifest(cfg, new_manifest)

    log.info('sync complete: %d changed, %d removed, %d failed, %d total assigned',
              len(changed), len(removed), len(failed), len(assigned_by_name))
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('/etc/bindmanager-agent/config.ini'))
    parser.add_argument('--dry-run', action='store_true', help="Report what would change, touch nothing")
    parser.add_argument('--stage', action='store_true',
                        help="Write and check zone files and the include, but don't reload named "
                             "(before named.conf includes this agent's file)")
    parser.add_argument('-v', '--verbose', action='store_true')
    parser.add_argument('--version', action='version', version=f'bindmanager-agent {AGENT_VERSION}')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
    )

    cfg = Config.from_file(args.config)
    cfg.lock_file.parent.mkdir(parents=True, exist_ok=True)

    with open(cfg.lock_file, 'w') as lock_fp:
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.warning('another run is already in progress — exiting')
            return 1

        try:
            return sync(cfg, dry_run=args.dry_run, stage=args.stage)
        except ApiError as exc:
            log.error('API request failed: %s', exc)
            return 1
        except AlreadySwitched as exc:
            log.error('%s', exc)
            return 1
        except Exception:
            log.exception('sync failed')
            return 1
        finally:
            fcntl.flock(lock_fp, fcntl.LOCK_UN)


if __name__ == '__main__':
    sys.exit(main())
