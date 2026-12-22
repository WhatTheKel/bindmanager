"""
Bugs found in the 2026-12-23 review: the agent never retried a failed reload,
saving a zone undid a sync, bulk deletes in /admin/ didn't queue a sync, a
recreated zone reused its serial, input that blocks a zone from publishing,
/admin/login/ skipping the lockout, and broken record paging links.
"""
import importlib.util
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from apps.dns_manager.forms import NameServerForm
from apps.dns_manager.models import NameServer, Record, Zone
from apps.dns_manager.tasks import sync_zone
from apps.dns_manager.validators import normalize_owner, validate_record_value

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def admin_client(db, client):
    client.force_login(User.objects.create_superuser('boss', password='x'))
    return client


@pytest.fixture
def no_bind():
    with patch('apps.dns_manager.tasks.atomic_write'), \
         patch('apps.dns_manager.tasks.reload_zone'):
        yield


# ── 1. Agent: a failed reload is retried ─────────────────────────

class FakeNamed:
    """An API with zones and a named that serves what it last (re)loaded."""

    def __init__(self, tmp_path):
        spec = importlib.util.spec_from_file_location(
            'bindmanager_agent_sweep3', ROOT / 'agents' / 'bindmanager_agent.py')
        self.mod = mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        self.cfg = mod.Config(
            api_url='http://x', api_key='k', zones_dir=tmp_path / 'zones',
            named_conf_include=None, rndc_bin='rndc', checkzone_bin='true',
            checkconf_bin='true', lock_file=tmp_path / 'lock',
            manifest_file=tmp_path / 'manifest.json', timeout=5)
        self.api, self.serving = {}, {}
        self.fetched = {}            # serial the content has, if not the list's
        self.rndc_fails, self.rejects, self.reloads = set(), set(), []

    def _reload(self, cfg, name):
        self.reloads.append(name)
        if name in self.rndc_fails:
            raise RuntimeError('rndc: connection refused')
        if name not in self.rejects:
            self.serving[name] = self.mod.local_serial(cfg, name)

    def _reload_all(self, cfg):
        for name in self.api:
            self._reload(cfg, name)

    def run(self):
        self.reloads.clear()
        with patch.object(self.mod, 'fetch_assigned_zones', side_effect=lambda c: [
                 {'name': n, 'serial': s} for n, s in self.api.items()]), \
             patch.object(self.mod, 'fetch_zone_content', side_effect=lambda c, n: {
                 'serial': self.fetched.get(n, self.api[n]),
                 'content': f'( {self.fetched.get(n, self.api[n])} ; Serial\n'}), \
             patch.object(self.mod, 'loaded_serial', side_effect=lambda c, n: self.serving.get(n)), \
             patch.object(self.mod, 'reload_zone', side_effect=self._reload), \
             patch.object(self.mod, 'reload_all', side_effect=self._reload_all), \
             patch.object(self.mod, 'report_serving'), \
             patch.object(self.mod, 'LOAD_WAIT_SECONDS', 0):
            return self.mod.sync(self.cfg)


@pytest.fixture
def named(tmp_path):
    fake = FakeNamed(tmp_path)
    fake.api = {'a.example': 1, 'b.example': 1}
    assert fake.run() == 0
    return fake


class TestAgentRetriesReload:
    def test_failed_reload_is_retried_and_does_not_block_other_zones(self, named):
        named.api = {'a.example': 2, 'b.example': 2}
        named.rndc_fails = {'a.example'}
        assert named.run() == 1
        assert named.serving == {'a.example': 1, 'b.example': 2}

        named.rndc_fails = set()
        assert named.run() == 0
        assert named.serving == {'a.example': 2, 'b.example': 2}
        assert named.reloads == ['a.example']

        assert named.run() == 0          # settled: nothing left to reload
        assert named.reloads == []

    def test_retry_that_named_rejects_keeps_the_file(self, named):
        """There's no older file to go back to by then, so it must not be deleted."""
        named.api['a.example'] = 2
        named.rndc_fails = {'a.example'}
        named.run()
        named.rndc_fails, named.rejects = set(), {'a.example'}
        assert named.run() == 1
        assert (named.cfg.zones_dir / 'a.example.zone').exists()
        named.rejects = set()
        assert named.run() == 0
        assert named.serving['a.example'] == 2

    def test_zone_published_mid_run_is_not_reloaded_twice(self, named):
        named.api['a.example'] = 2
        named.fetched = {'a.example': 3}     # published after the list was fetched
        assert named.run() == 0
        named.api['a.example'] = 3
        assert named.run() == 0
        assert named.reloads == []


def test_docker_agent_copies_are_identical():
    agent = (ROOT / 'agents' / 'bindmanager_agent.py').read_bytes()
    for image in ('bind9-agent', 'bind9-node'):
        assert (ROOT / 'docker' / image / 'bindmanager_agent.py').read_bytes() == agent


# ── 2. Saving a zone doesn't undo a sync ─────────────────────────

class TestSaveKeepsSyncState:
    def test_stale_instance_keeps_serial_published_version_and_dirty_flag(self, zone):
        stale = Zone.objects.get(pk=zone.pk)            # read before the sync
        Zone.objects.filter(pk=zone.pk).update(
            serial=9, published_serial=9, published_content='nine', is_dirty=True)
        stale.zone_type = 'reverse'
        stale.save()
        zone.refresh_from_db()
        assert zone.zone_type == 'reverse'
        assert (zone.serial, zone.published_serial, zone.published_content) == (9, 9, 'nine')
        assert zone.is_dirty is True

    def test_content_change_still_queues_a_sync(self, zone):
        zone.refresh = 7200
        zone.save()
        zone.refresh_from_db()
        assert (zone.refresh, zone.is_dirty) == (7200, True)

    def test_admin_form_does_not_offer_sync_fields(self, admin_client, zone):
        resp = admin_client.get(reverse('admin:dns_manager_zone_change', args=[zone.pk]))
        assert not set(resp.context['adminform'].form.fields) & set(Zone.SYNC_FIELDS)


# ── 3. Bulk delete in /admin/ queues a sync ──────────────────────

class TestAdminBulkDelete:
    @pytest.mark.parametrize('model', ['record', 'nameserver'])
    def test_zone_is_queued(self, admin_client, zone, nameserver, model):
        record = Record.objects.create(zone=zone, name='www', record_type='A', value='192.0.2.10')
        Zone.objects.update(is_dirty=False)
        obj = record if model == 'record' else nameserver
        admin_client.post(reverse(f'admin:dns_manager_{model}_changelist'), {
            'action': 'delete_selected', '_selected_action': [obj.pk], 'post': 'yes'})
        assert not type(obj).objects.filter(pk=obj.pk).exists()
        zone.refresh_from_db()
        assert zone.is_dirty is True


# ── 4. A recreated zone gets a new serial ────────────────────────

@pytest.mark.django_db
class TestRecreatedZoneSerial:
    def _published(self, zone):
        sync_zone(zone.pk)
        zone.refresh_from_db()
        return zone.published_serial

    @pytest.mark.parametrize('bulk', [False, True])
    def test_deleted_and_created_again(self, no_bind, bulk):
        zone = Zone.objects.create(name='again.example')
        first = self._published(zone)
        Zone.objects.filter(pk=zone.pk).delete() if bulk else zone.delete()
        assert self._published(Zone.objects.create(name='again.example')) > first

    def test_name_reused_after_a_rename(self, no_bind):
        zone = Zone.objects.create(name='old.example')
        first = self._published(zone)
        zone.name = 'new.example'
        zone.save()
        assert self._published(Zone.objects.create(name='old.example')) > first

    def test_renamed_onto_a_deleted_name(self, no_bind):
        gone = Zone.objects.create(name='gone.example', serial=2099010100)
        first = self._published(gone)
        gone.delete()
        zone = Zone.objects.create(name='other.example')
        zone.name = 'gone.example'
        zone.save()
        assert self._published(zone) > first


# ── 5. Input that would block a zone from publishing ─────────────

class TestInputThatBlocksPublishing:
    @pytest.mark.parametrize('record_type,value', [
        ('TXT', '"'),
        ('TXT', '"abc" def"'),
        ('TXT', '"C:\\path\\"'),
        ('TXT', '"a" ; "b"'),
        ('TXT', r'"bad \999 escape"'),
        ('CAA', '0 issue ;'),
        ('CAA', '0 issue "letsencrypt.org'),
        ('CAA', '0 issue letsencrypt.org; validationmethods=dns-01'),
    ])
    def test_bad_quoting_rejected(self, record_type, value):
        with pytest.raises(ValidationError):
            validate_record_value(record_type, value)

    @pytest.mark.parametrize('record_type,value', [
        ('TXT', 'v=spf1 include:example.net -all'),
        ('TXT', 'say "hi"; (ok) \\ done'),
        ('TXT', '"v=DKIM1; k=rsa; p=abc" "def"'),
        ('TXT', '"a""b"'),
        ('TXT', r'"a \"quoted\" \\ word \200"'),
        ('TXT', '"a" b "c"'),
        ('CAA', '0 issue "letsencrypt.org"'),
        ('CAA', '0 issue letsencrypt.org'),
        ('CAA', '0 issue ";"'),
        ('CAA', '0 issue "letsencrypt.org; validationmethods=dns-01"'),
        ('CAA', '128 iodef "mailto:security@example.com"'),
    ])
    def test_good_values_still_accepted(self, record_type, value):
        validate_record_value(record_type, value)

    def test_name_too_long_with_the_zone(self):
        name = '.'.join(['a' * 60] * 4)                  # 243 characters
        assert normalize_owner(name, 'short.org') == name     # 253 in all
        with pytest.raises(ValidationError):
            normalize_owner(name, 'example.com')

    @pytest.mark.django_db
    @pytest.mark.parametrize('name,saved', [
        ('ns1.example.net.', 'ns1.example.net'),
        ('ns 1', None), ('ns_1.example.net', None), ('ns1..example.net', None), ('.', None),
    ])
    def test_nameserver_name(self, staff_user, name, saved):
        form = NameServerForm({'name': name, 'address': '192.0.2.5', 'config_dir': '/etc/bind',
                               'is_active': 'on'})
        assert form.is_valid() is bool(saved)
        if saved:
            assert form.save().name == saved
            NameServer.objects.all().delete()
        else:
            assert 'name' in form.errors

        api = APIClient()
        api.force_authenticate(staff_user)
        resp = api.post('/api/v1/nameservers/', {'name': name, 'address': '192.0.2.5'},
                        format='json')
        assert resp.status_code == (201 if saved else 400)
        if saved:
            assert resp.json()['name'] == saved
            again = api.post('/api/v1/nameservers/', {'name': name, 'address': '192.0.2.6'},
                             format='json')
            assert again.status_code == 400              # duplicate, not a 500


# ── 7. /admin/login/ honours the login lockout ───────────────────

@pytest.mark.django_db
def test_admin_login_is_locked_out(client):
    cache.clear()
    try:
        User.objects.create_superuser('boss', password='right')
        url = reverse('admin:login')
        assert client.get(url).status_code == 200
        for _ in range(10):
            client.post(url, {'username': 'boss', 'password': 'wrong'})
        resp = client.post(url, {'username': 'boss', 'password': 'right'})
        assert resp.status_code == 429
        assert '_auth_user_id' not in client.session
        cache.clear()                                    # lockout over
        client.post(url, {'username': 'boss', 'password': 'right'})
        assert '_auth_user_id' in client.session
    finally:
        cache.clear()


# ── 10. Record paging links in Manage ────────────────────────────

class _Links(HTMLParser):
    """{link text: href}"""
    def __init__(self, html):
        super().__init__()
        self.links, self._href = {}, None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self._href = dict(attrs).get('href')

    def handle_endtag(self, tag):
        if tag == 'a':
            self._href = None

    def handle_data(self, data):
        if self._href and data.strip():
            self.links[re.sub(r'\s+', ' ', data.strip())] = self._href


def test_manage_record_paging_links(client, staff_user, zone):
    Record.objects.bulk_create(
        Record(zone=zone, name=f'h{i}', record_type='A', value='192.0.2.1') for i in range(60))
    client.force_login(staff_user)
    url = reverse('dns_manager:manage_zone_detail', args=[zone.pk])
    assert _Links(client.get(url).content.decode()).links['Next →'] == '?rpage=2'
    page2 = client.get(url + '?rpage=2')
    assert len(page2.context['records_page']) == 10
    assert _Links(page2.content.decode()).links['← Prev'] == '?rpage=1'
