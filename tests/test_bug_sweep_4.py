"""Second batch from the 2026-12-23 review: each test covers one reported bug."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from apps.dns_manager import audit
from apps.dns_manager.models import AuditLog, Record, Zone
from apps.dns_manager.validators import normalize_target, validate_record_value
from apps.dns_manager.zone_engine.generator import build_zone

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


# ── Secure cookies ───────────────────────────────────────────────

class TestSecureCookies:
    def settings(self, module='base', **env):
        code = ('import importlib, json; '
                f's = importlib.import_module("config.settings.{module}"); '
                'print(json.dumps([s.SESSION_COOKIE_SECURE, s.CSRF_COOKIE_SECURE, '
                'getattr(s, "SECURE_HSTS_SECONDS", 0)]))')
        env = {**os.environ, 'DJANGO_SECRET_KEY': 'x', **env}
        out = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    @pytest.mark.parametrize('origins, secure', [
        ('https://dns.example.com', True),
        ('https://dns.example.com,https://dns2.example.com', True),
        ('http://192.0.2.10:81', False),
        ('https://dns.example.com,http://192.0.2.10:81', False),
        ('', False),
    ])
    def test_follow_the_trusted_origins(self, origins, secure):
        assert self.settings(CSRF_TRUSTED_ORIGINS=origins) == [secure, secure, 0]

    def test_can_be_overridden(self):
        assert self.settings(CSRF_TRUSTED_ORIGINS='https://dns.example.com',
                             SECURE_COOKIES='False') == [False, False, 0]
        assert self.settings(CSRF_TRUSTED_ORIGINS='http://192.0.2.10:81',
                             SECURE_COOKIES='True') == [True, True, 0]

    def test_production_settings_still_add_hsts(self):
        assert self.settings('production', CSRF_TRUSTED_ORIGINS='http://x') == [True, True, 31536000]


# ── Audit log ────────────────────────────────────────────────────

class TestAuditApiAccess:
    @pytest.fixture
    def entry(self, db):
        return audit.write('create', 'zone', 1, 'Created zone example.com')

    def test_refused_without_staff(self, entry, regular_user):
        c = APIClient()
        for path in ('/api/v1/audit/', f'/api/v1/audit/{entry.pk}/'):
            assert c.get(path).status_code == 401
        c.force_authenticate(regular_user)
        for path in ('/api/v1/audit/', f'/api/v1/audit/{entry.pk}/'):
            assert c.get(path).status_code == 403
        assert c.get('/api/v1/zones/').status_code == 200      # reading DNS data still works

    def test_allowed_for_staff(self, entry, api):
        assert api.get('/api/v1/audit/').json()['count'] == 1
        assert api.get(f'/api/v1/audit/{entry.pk}/').status_code == 200


class TestAuditKeepsUsername:
    def test_after_the_user_is_deleted(self, staff, api):
        gone = User.objects.create_user('alice', password='x')
        audit.write('update', 'zone', 1, 'Updated zone example.com', user=gone)
        gone.delete()
        entry = AuditLog.objects.get(entity_type='zone')
        assert entry.user is None and entry.actor == 'alice'
        assert api.get(f'/api/v1/audit/{entry.pk}/').json()['username'] == 'alice'
        assert 'user=alice ' in audit.format_line(entry)
        for page in ('manage_audit_log', 'manage_dashboard'):
            assert '<td>alice</td>' in staff.get(reverse(f'dns_manager:{page}')).content.decode()

    def test_entries_without_a_user_are_system(self, api):
        entry = audit.write('sync', 'zone', 1, 'Synced zone example.com')
        assert api.get(f'/api/v1/audit/{entry.pk}/').json()['username'] == 'system'

    def test_migration_fills_existing_entries(self, staff_user):
        from importlib import import_module
        from django.apps import apps
        mine = audit.write('create', 'zone', 1, 'x', user=staff_user)
        sync = audit.write('sync', 'zone', 1, 'y')
        AuditLog.objects.update(username='')
        import_module('apps.dns_manager.migrations.0011_auditlog_username').fill_usernames(apps, None)
        mine.refresh_from_db(), sync.refresh_from_db()
        assert (mine.username, sync.username) == ('staff', '')


# ── Forms ────────────────────────────────────────────────────────

ZONE = {'name': 'example.com', 'zone_type': 'forward', 'ip_version': 4, 'refresh': 3600,
        'retry': 900, 'expire': 604800, 'minimum_ttl': 86400, 'default_ttl': 3600}


class TestFormErrorsAreShown:
    @pytest.mark.parametrize('field', ['refresh', 'retry', 'expire', 'minimum_ttl', 'default_ttl'])
    def test_soa_numbers(self, staff, zone, field):
        r = staff.post(reverse('dns_manager:manage_zone_edit', args=[zone.pk]), {**ZONE, field: '-1'})
        html = r.content.decode()
        assert html.count('class="form-errors"') == 1
        assert 'greater than or equal to 0' in html
        assert '<details class="card" style="margin-bottom:1rem" open>' in html

    def test_ip_version(self, staff, zone):
        r = staff.post(reverse('dns_manager:manage_zone_edit', args=[zone.pk]), {**ZONE, 'ip_version': 5})
        assert 'class="form-errors"' in r.content.decode()

    def test_own_ns_records(self, staff, zone):
        r = staff.post(reverse('dns_manager:manage_zone_edit', args=[zone.pk]),
                       {**ZONE, 'ns_from_records': 'on'})
        html = r.content.decode()
        assert 'class="form-errors"' in html and ' open>' in html

    @pytest.mark.parametrize('field', ['ttl', 'priority'])
    def test_record_numbers(self, staff, zone, field):
        r = staff.post(reverse('dns_manager:manage_record_add', args=[zone.pk]),
                       {'name': 'www', 'record_type': 'A', 'value': '192.0.2.1', 'is_active': 'on',
                        field: '-1'})
        html = r.content.decode()
        assert 'greater than or equal to 0' in html
        if field == 'priority':     # hidden for an A record unless it has an error
            assert 'id="priority-group">' in html


# ── API ──────────────────────────────────────────────────────────

class TestApiBadInputIs400:
    def test_zone_filter(self, api, zone):
        Record.objects.create(zone=zone, name='www', record_type='A', value='192.0.2.1')
        r = api.get('/api/v1/records/?zone=abc')
        assert r.status_code == 400 and 'zone' in r.json()
        assert api.get(f'/api/v1/records/?zone={zone.pk}').json()['count'] == 1

    @pytest.mark.parametrize('name', ['example.com', 'example.com.', 'Example.COM'])
    def test_existing_zone_name(self, api, zone, name):
        r = api.post('/api/v1/zones/', {'name': name}, format='json')
        assert r.status_code == 400 and 'already exists' in str(r.json()['name'])
        assert Zone.objects.count() == 1

    def test_rename_onto_another_zone(self, api, zone):
        other = Zone.objects.create(name='example.org')
        url = f'/api/v1/zones/{other.pk}/'
        assert api.patch(url, {'name': 'Example.com.'}, format='json').status_code == 400
        assert api.patch(url, {'name': 'Example.org.'}, format='json').status_code == 200


# ── MX / SRV with target "." ─────────────────────────────────────

class TestNullTarget:
    @pytest.mark.parametrize('rtype, value', [('MX', '.'), ('SRV', '0 0 .')])
    def test_accepted_and_written(self, api, zone, rtype, value):
        r = api.post('/api/v1/records/', {'zone': zone.pk, 'name': '_sip._tcp' if rtype == 'SRV' else '@',
                                          'record_type': rtype, 'value': value, 'priority': 0},
                     format='json')
        assert r.status_code == 201, r.json()
        assert f'IN  {rtype}  0  {value}\n' in build_zone(zone)[0]

    @pytest.mark.parametrize('rtype', ['NS', 'CNAME', 'PTR'])
    def test_still_refused_elsewhere(self, rtype):
        with pytest.raises(ValidationError):
            validate_record_value(rtype, '.')
            normalize_target(rtype, '.', 'example.com')

    @pytest.mark.parametrize('first, second', [('.', 'mail'), ('mail', '.')])
    def test_null_mx_must_be_the_only_mx(self, api, zone, first, second):
        Record.objects.create(zone=zone, name='@', record_type='MX', value=first, priority=0)
        body = {'zone': zone.pk, 'record_type': 'MX', 'value': second, 'priority': 0}
        r = api.post('/api/v1/records/', {**body, 'name': '@'}, format='json')
        assert r.status_code == 400 and 'accepts no mail' in str(r.json())
        assert api.post('/api/v1/records/', {**body, 'name': 'sub'}, format='json').status_code == 201


# ── Found on the second look ─────────────────────────────────────

class TestIPv6WithInterface:
    @pytest.mark.parametrize('sync_ptr', [True, False])
    def test_refused(self, api, zone, sync_ptr):
        # named-checkzone rejects it, which stopped the whole zone
        r = api.post('/api/v1/records/', {'zone': zone.pk, 'name': 'f', 'record_type': 'AAAA',
                                          'value': 'fe80::1%eth0', 'sync_ptr': sync_ptr}, format='json')
        assert r.status_code == 400 and 'interface' in str(r.json()['value'])


class TestNullBytes:
    @pytest.mark.parametrize('path', [
        '/?q=%00', '/manage/zones/?q=a%00b', '/manage/users/?q=%00', '/api/v1/audit/?action=%00',
        '/api/v1/records/?record_type=%00', '/api/v1/agent/zones/%00/',
    ])
    def test_in_the_url_is_400(self, client, admin_user, path):
        client.force_login(admin_user)
        assert client.get(path).status_code == 400

    def test_escaped_percent_is_fine(self, staff):
        assert staff.get('/?q=%2500').status_code == 200

    def test_in_a_token_name(self, client, regular_user):
        client.force_login(regular_user)
        client.post('/account/api-tokens/', {'name': 'a\x00b', 'days': 7})
        assert regular_user.api_tokens.get().name == 'ab'


# ── Landing page and pop-ups ─────────────────────────────────────

class TestNonStaffLandingPage:
    def test_no_error_after_sign_in(self, client, regular_user):
        r = client.post('/accounts/login/', {'username': 'regular', 'password': 'x'}, follow=True)
        assert r.redirect_chain[-1][0] == '/' and r.status_code == 200
        assert not list(get_messages(r.wsgi_request)) and 'Staff access' not in r.content.decode()

    def test_staff_still_get_the_dashboard(self, client, staff_user):
        r = client.post('/accounts/login/', {'username': 'staff', 'password': 'x'}, follow=True)
        assert r.redirect_chain == [('/dashboard/', 302)] and r.status_code == 200

    def test_management_pages_still_refuse_with_a_message(self, client, regular_user):
        client.force_login(regular_user)
        r = client.get('/manage/zones/', follow=True)
        assert 'Staff access is required' in r.content.decode()

    def test_dashboard_still_needs_sign_in(self, client, db):
        assert client.get('/dashboard/').url.startswith('/accounts/login/')


def test_toast_close_button_removes_the_toast(client, regular_user):
    client.force_login(regular_user)
    html = client.get('/manage/zones/', follow=True).content.decode()
    button = html[html.index('class="toast-close"'):].split('>')[0]
    assert 'onclick="this.parentElement.remove()"' in button
