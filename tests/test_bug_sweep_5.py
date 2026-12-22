"""Zone rename and delete, Docker nameservers, health checks and agent alerts,
the certbot hook, and settings that must not leave DEBUG on."""
import importlib.util
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from apps.dns_manager import audit
from apps.dns_manager.health import agents_had_time, alert_silent_agents, sync_ran
from apps.dns_manager.models import AuditLog, NameServer, Record, Zone
from apps.dns_manager.tasks import sync_dirty_zones, sync_zone

from .test_bug_sweep_3 import FakeNamed

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def staff(client, staff_user):
    client.force_login(staff_user)
    return client


@pytest.fixture
def api(staff_user):
    c = APIClient()
    c.force_authenticate(staff_user)
    return c


@pytest.fixture
def no_bind():
    with patch('apps.dns_manager.tasks.atomic_write'), \
         patch('apps.dns_manager.tasks.reload_zone'), \
         patch('apps.dns_manager.tasks.cleanup_removed_zones'):
        yield


# ── Agent: an include that lost its zones is loaded again ────────

class TestAgentReloadsChangedInclude:
    @pytest.fixture
    def named(self, tmp_path):
        fake = FakeNamed(tmp_path)
        fake.cfg.named_conf_include = tmp_path / 'zones.conf'
        fake.api = {'a.example': 1}
        assert fake.run() == 0
        return fake

    def test_unchanged_include_is_not_reloaded(self, named):
        assert named.run() == 0
        assert named.reloads == []

    @pytest.mark.parametrize('lost', ['emptied', 'deleted'])
    def test_recreated_container(self, named, lost):
        include = named.cfg.named_conf_include
        include.write_text('') if lost == 'emptied' else include.unlink()
        named.serving = {}
        assert named.run() == 0
        assert named.serving == {'a.example': 1}
        assert 'zone "a.example"' in include.read_text()

    def test_failed_full_reload_is_retried(self, named):
        named.cfg.named_conf_include.write_text('')
        named.serving, named.rndc_fails = {}, {'a.example'}
        with pytest.raises(RuntimeError):
            named.run()
        named.rndc_fails = set()
        assert named.run() == 0
        assert named.serving == {'a.example': 1}
        assert named.run() == 0
        assert named.reloads == []


class TestDockerNameservers:
    def test_agent_include_is_in_a_mounted_directory(self):
        compose = (ROOT / 'docker-compose.agent.yml').read_text()
        mounts = re.findall(r'^\s+- (\$\{.+)$', compose, re.M)
        include = '${BIND_INCLUDE_DIR:-/etc/bind/bindmanager}'
        zones = '${BIND_ZONES_DIR:-/etc/bind/zones}'
        assert f'{include}:{include}' in mounts and f'{zones}:{zones}' in mounts
        entrypoint = (ROOT / 'docker/bind9-agent/entrypoint.sh').read_text()
        assert 'INCLUDE_FILE="${BIND_INCLUDE_DIR:-/etc/bind/bindmanager}/zones.conf"' in entrypoint

    def test_node_include_is_on_a_volume(self):
        path = re.search(r'^named_conf_include = (.+)$',
                         (ROOT / 'docker/bind9-node/entrypoint.sh').read_text(), re.M).group(1)
        assert f'include "{path}";' in (ROOT / 'docker/bind9-node/named.conf.local').read_text()
        assert f':{os.path.dirname(path)} ' in (ROOT / 'docker-compose.node.yml').read_text()


# ── Renaming a zone ──────────────────────────────────────────────

class TestZoneRename:
    @pytest.fixture
    def agent(self, zone, nameserver, no_bind):
        sync_zone(zone.pk)

        class Agent:
            headers = {'HTTP_AUTHORIZATION': f'ApiKey {nameserver.api_key}'}

            def zones(self):
                return [z['name'] for z in APIClient().get('/api/v1/agent/zones/', **self.headers).json()]

            def content(self, name):
                r = APIClient().get(f'/api/v1/agent/zones/{name}/', **self.headers)
                return r.json()['content'] if r.status_code == 200 else r.status_code
        return Agent()

    def rename(self, zone, name):
        zone = Zone.objects.get(pk=zone.pk)
        zone.name = name
        zone.save()

    def test_old_name_is_served_until_the_new_one_is_published(self, agent, zone):
        self.rename(zone, 'example.net')
        assert agent.zones() == ['example.com']
        assert '$ORIGIN example.com.' in agent.content('example.com')
        assert agent.content('example.net') == 404

        sync_zone(zone.pk)
        assert agent.zones() == ['example.net']
        assert '$ORIGIN example.net.' in agent.content('example.net')
        assert agent.content('example.com') == 404

    def test_renamed_twice_and_back(self, agent, zone):
        self.rename(zone, 'example.net')
        self.rename(zone, 'example.org')
        assert agent.zones() == ['example.com']
        self.rename(zone, 'example.com')
        assert agent.zones() == ['example.com']
        assert Zone.objects.get().published_name == ''

    def test_never_published_zone(self, agent, zone, nameserver):
        new = Zone.objects.create(name='new.example')
        new.nameservers.add(nameserver)
        self.rename(new, 'newer.example')
        assert agent.zones() == ['example.com']

    def test_new_zone_takes_over_the_old_name(self, agent, zone, nameserver):
        self.rename(zone, 'example.net')
        new = Zone.objects.create(name='example.com')
        new.nameservers.add(nameserver)
        assert agent.zones() == ['example.com']          # the renamed zone's file, still
        sync_zone(new.pk)
        assert agent.zones() == ['example.com']          # now the new zone's
        assert agent.content('example.com') == Zone.objects.get(pk=new.pk).published_content
        sync_zone(zone.pk)
        assert sorted(agent.zones()) == ['example.com', 'example.net']

    def test_renamed_while_a_sync_runs(self, zone, nameserver, agent):
        zone.mark_dirty()
        with patch('apps.dns_manager.tasks.reload_zone',
                   side_effect=lambda *a: self.rename(zone, 'example.net')):
            sync_zone(zone.pk)
        assert agent.zones() == ['example.com']
        assert Zone.objects.get().is_dirty
        sync_zone(zone.pk)
        assert agent.zones() == ['example.net']

    def test_status_follows_the_published_name(self, agent, zone, nameserver):
        self.rename(zone, 'example.net')
        serial = Zone.objects.get().published_serial
        r = APIClient().post('/api/v1/agent/status/', {'serving': {'example.com': serial}},
                             format='json', **agent.headers)
        assert r.status_code == 204
        assert [s for _, s, _ in Zone.objects.get().serving_status()] == ['live']


# ── Deleting a zone removes its hosts' PTR records ───────────────

class TestZoneDeletePtrs:
    @pytest.fixture
    def rev(self, zone):
        rev = Zone.objects.create(name='2.0.192.in-addr.arpa', zone_type='reverse')
        for name, ip in (('www', '192.0.2.1'), ('@', '192.0.2.2'), ('old', '192.0.2.3')):
            Record.objects.create(zone=zone, name=name, record_type='A', value=ip)
        for name, target in (('1', 'www.example.com.'), ('2', 'example.com.'),
                             ('3', 'other.example.com.'),    # another name than the A record's
                             ('4', 'www.example.com.'),      # another address
                             ('5', 'www.myexample.com.')):   # another zone
            Record.objects.create(zone=rev, name=name, record_type='PTR', value=target)
        Zone.objects.update(is_dirty=False)
        return rev

    def left(self, rev):
        return sorted(rev.records.values_list('name', flat=True))

    def test_manage(self, staff, zone, rev):
        r = staff.post(f'/manage/zones/{zone.pk}/delete/', follow=True)
        assert self.left(rev) == ['3', '4', '5']
        assert '2 PTR records removed.' in r.content.decode()
        rev.refresh_from_db()
        assert rev.is_dirty
        assert AuditLog.objects.filter(detail__startswith='Removed PTR').count() == 2

    def test_api(self, api, zone, rev):
        assert api.delete(f'/api/v1/zones/{zone.pk}/').status_code == 204
        assert self.left(rev) == ['3', '4', '5']
        assert AuditLog.objects.filter(detail__startswith='[API] Removed PTR').count() == 2

    def test_kept_if_another_zone_still_has_the_host(self, api, rev):
        sub = Zone.objects.create(name='sub.example.com')
        parent = Zone.objects.get(name='example.com')
        Record.objects.create(zone=sub, name='app', record_type='A', value='192.0.2.9')
        Record.objects.create(zone=parent, name='app.sub', record_type='A', value='192.0.2.9')
        Record.objects.create(zone=rev, name='9', record_type='PTR', value='app.sub.example.com.')
        api.delete(f'/api/v1/zones/{sub.pk}/')
        assert '9' in self.left(rev)

    def test_kept_if_a_child_zone_has_the_host(self, api, zone, rev):
        child = Zone.objects.create(name='www.example.com')
        Record.objects.create(zone=child, name='@', record_type='A', value='192.0.2.1')
        api.delete(f'/api/v1/zones/{zone.pk}/')
        assert self.left(rev) == ['1', '3', '4', '5']

    def test_many_hosts_take_few_queries(self, api, zone, rev, django_assert_max_num_queries):
        hosts = range(10, 210)
        Record.objects.bulk_create([Record(zone=zone, name=f'h{i}', record_type='A',
                                           value=f'192.0.2.{i}') for i in hosts])
        Record.objects.bulk_create([Record(zone=rev, name=str(i), record_type='PTR',
                                           value=f'h{i}.example.com.') for i in hosts])
        with django_assert_max_num_queries(250):         # one per audit entry, and some
            api.delete(f'/api/v1/zones/{zone.pk}/')
        assert self.left(rev) == ['3', '4', '5']

    def test_deleting_the_reverse_zone_itself(self, api, zone, rev):
        assert api.delete(f'/api/v1/zones/{rev.pk}/').status_code == 204
        assert zone.records.count() == 3


# ── Health check and alerts ──────────────────────────────────────

@pytest.fixture
def clean_cache():
    cache.clear()
    yield
    cache.clear()


def _seen(ns, minutes):
    NameServer.objects.filter(pk=ns.pk).update(
        agent_last_seen=timezone.now() - timedelta(minutes=minutes))


class TestHealthz:
    def test_ok_without_sign_in(self, client, db, clean_cache):
        sync_ran()
        r = client.get('/healthz/')
        assert r.status_code == 200
        assert r.json() == {'status': 'ok', 'checks': {
            'database': 'ok', 'cache': 'ok', 'sync': 'ok', 'agents': 'ok'}}

    def test_sync_not_running(self, client, db, clean_cache):
        assert client.get('/healthz/').status_code == 503
        cache.set('sync-last-run', timezone.now().timestamp() - 301, None)
        r = client.get('/healthz/')
        assert r.status_code == 503 and r.json()['checks']['sync'] == 'error'

    def test_scheduled_sync_reports_in(self, client, db, clean_cache, no_bind):
        sync_dirty_zones()
        assert client.get('/healthz/').status_code == 200

    def test_long_queue_of_zones_is_not_a_fault(self, client, zone, clean_cache, no_bind):
        sync_zone(zone.pk)
        assert client.get('/healthz/').status_code == 200

    def test_sync_goes_on_without_redis(self, zone, no_bind):
        with patch('apps.dns_manager.health.cache.set', side_effect=OSError):
            assert sync_zone(zone.pk).startswith('Synced')

    @pytest.mark.parametrize('broken', ['_database', '_cache'])
    def test_broken_dependency(self, client, db, clean_cache, broken):
        sync_ran()
        with patch(f'apps.dns_manager.health.{broken}', side_effect=OSError('secret host')):
            r = client.get('/healthz/')
        assert r.status_code == 503 and 'secret' not in r.content.decode()

    def test_silent_agent_only_fails_its_own_check(self, client, nameserver, clean_cache):
        sync_ran()
        _seen(nameserver, 30)
        r = client.get('/healthz/')
        assert r.status_code == 200 and r.json()['checks']['agents'] == 'error'
        r = client.get('/healthz/agents/')
        assert r.status_code == 503 and nameserver.name not in r.content.decode()
        _seen(nameserver, 1)
        assert client.get('/healthz/agents/').status_code == 200


class TestSilentAgentAlert:
    def alerts(self):
        return list(AuditLog.objects.filter(action='alert').order_by('pk')
                    .values_list('detail', flat=True))

    def test_once_when_silent_and_once_when_back(self, nameserver):
        _seen(nameserver, 1)
        alert_silent_agents()
        assert self.alerts() == []
        _seen(nameserver, 30)
        alert_silent_agents(), alert_silent_agents()
        assert len(self.alerts()) == 1
        assert 'ns1.example.com has stopped checking in' in self.alerts()[0]
        _seen(nameserver, 0)
        alert_silent_agents(), alert_silent_agents()
        assert self.alerts()[1:] == ['Agent on ns1.example.com is checking in again.']

    def test_not_for_inactive_or_never_seen(self, nameserver):
        alert_silent_agents()                                    # never checked in
        _seen(nameserver, 30)
        NameServer.objects.update(is_active=False)
        alert_silent_agents()
        assert self.alerts() == []

    def test_runs_with_the_sync_and_never_blocks_it(self, nameserver, no_bind, clean_cache, client):
        _seen(nameserver, 30)
        with patch('apps.dns_manager.tasks.agents_had_time', return_value=True):
            sync_dirty_zones()
        assert len(self.alerts()) == 1
        with patch('apps.dns_manager.tasks.alert_silent_agents', side_effect=OSError):
            sync_dirty_zones()

    def test_not_right_after_the_app_was_down(self, nameserver, no_bind, clean_cache):
        _seen(nameserver, 30)                # nobody could check in meanwhile
        start = timezone.now()

        def run(minute):
            with patch('django.utils.timezone.now', return_value=start + timedelta(minutes=minute)):
                sync_dirty_zones()
        for minute in range(10):
            run(minute)
        assert self.alerts() == []
        run(10)
        assert len(self.alerts()) == 1

    def test_outage_restarts_the_wait(self, clean_cache):
        start = timezone.now()

        def check(minute):
            with patch('django.utils.timezone.now', return_value=start + timedelta(minutes=minute)):
                return agents_had_time()
        assert [check(m) for m in (0, 4, 8, 12)] == [False, False, False, True]
        assert [check(m) for m in (60, 64, 68, 71)] == [False, False, False, True]

    def test_shown_and_logged_as_system(self, staff, nameserver):
        _seen(nameserver, 30)
        alert_silent_agents()
        assert 'user=system ' in audit.format_line(AuditLog.objects.get(action='alert'))
        for page in ('/manage/audit/', '/dashboard/'):
            assert '<span class="badge badge-red">Alert</span>' in staff.get(page).content.decode()


# ── certbot hook ─────────────────────────────────────────────────

class TestCertbotHook:
    @pytest.fixture
    def hook(self, monkeypatch):
        spec = importlib.util.spec_from_file_location(
            'acme_dns_hook', ROOT / 'docker/certbot/acme_dns_hook.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for k, v in {'CERTBOT_DOMAIN': '*.example.com', 'CERTBOT_VALIDATION': 'tok',
                     'ACME_DNS_PROPAGATION_TIMEOUT': '20'}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv('ACME_DNS_NAMESERVER', raising=False)
        now = [0]
        monkeypatch.setattr(mod.time, 'time', lambda: now[0])
        monkeypatch.setattr(mod.time, 'sleep', lambda s: now.__setitem__(0, now[0] + s))
        monkeypatch.setattr(mod, 'get_token', lambda: 't')
        monkeypatch.setattr(mod, 'find_zone', lambda d, t: {'id': 1, 'name': 'example.com'})
        monkeypatch.setattr(mod, 'create_txt_record', lambda *a: {'id': 42})
        mod.deleted, mod.digs, mod.now = [], [], now
        monkeypatch.setattr(mod, 'delete_record', lambda i, t: mod.deleted.append(i))
        return mod

    def dig(self, hook, answers, ns='ns1.example.com.\nns2.example.com.\n'):
        """answers: {server: (returncode, seconds until it has the record)}"""
        def run(cmd, **kw):
            hook.digs.append(cmd)
            if 'NS' in cmd:
                return subprocess.CompletedProcess(cmd, 0, ns, '')
            server = next((c[1:] for c in cmd if c.startswith('@')), 'resolver')
            code, ready = answers[server]
            return subprocess.CompletedProcess(cmd, code, '"tok"\n' if hook.now[0] >= ready else '', '')
        return patch.object(hook.subprocess, 'run', side_effect=run)

    def test_waits_for_every_nameserver(self, hook, capsys):
        with self.dig(hook, {'ns1.example.com.': (0, 0), 'ns2.example.com.': (0, 10)}):
            hook.do_auth()
        assert hook.now[0] == 10 and hook.deleted == []
        assert capsys.readouterr().out == '42\n'

    def test_nameserver_that_does_not_reply_is_skipped(self, hook):
        with self.dig(hook, {'ns1.example.com.': (0, 0), 'ns2.example.com.': (9, 0)}):
            hook.do_auth()
        assert hook.now[0] == 0

    def test_timeout_removes_the_record_but_certbot_knows_its_id(self, hook, capsys):
        with self.dig(hook, {'ns1.example.com.': (0, 99), 'ns2.example.com.': (0, 0)}), \
             pytest.raises(SystemExit):
            hook.do_auth()
        assert hook.deleted == [42]
        assert capsys.readouterr().out == '42\n'

    def test_without_ns_records_asks_the_resolver(self, hook):
        with self.dig(hook, {'resolver': (0, 0)}, ns=''):
            hook.do_auth()
        assert not any(c.startswith('@') for c in hook.digs[-1])

    def test_cleanup_accepts_a_record_that_is_gone(self, hook, monkeypatch):
        spec = importlib.util.spec_from_file_location('h2', ROOT / 'docker/certbot/acme_dns_hook.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setenv('ACME_API_BASE', 'http://x/api')
        import io
        for code in (404, 500):
            error = mod.urllib.error.HTTPError('u', code, 'x', {}, io.BytesIO(b''))
            with patch.object(mod.urllib.request, 'urlopen', side_effect=error):
                if code == 404:
                    mod.delete_record(1, 't')
                else:
                    with pytest.raises(SystemExit):
                        mod.delete_record(1, 't')


# ── The rest ─────────────────────────────────────────────────────

def test_production_settings_ignore_debug():
    out = subprocess.run(
        [sys.executable, '-c', 'from config.settings import production as p; print(p.DEBUG)'],
        cwd=ROOT, capture_output=True, text=True, check=True,
        env={**os.environ, 'DJANGO_SECRET_KEY': 'x', 'DJANGO_DEBUG': 'True'}).stdout
    assert out.strip() == 'False'


def test_revoke_all_tokens_is_audited_on_the_user(client, regular_user):
    client.force_login(User.objects.create_superuser('boss', password='x'))
    client.post(f'/account/users/{regular_user.pk}/revoke-tokens/')
    entry = AuditLog.objects.get(detail__startswith='Revoked all')
    assert (entry.entity_type, entry.entity_id, entry.action, entry.username) == \
        ('user', regular_user.pk, 'update', 'boss')
