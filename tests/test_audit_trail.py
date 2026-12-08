"""
The audit trail: old -> new values in every audit entry, the client IP,
/admin/ changes audited, and each committed entry sent as one log line
(to the container log, and to syslog when AUDIT_SYSLOG_ADDRESS is set).
"""
import json
import logging
from html.parser import HTMLParser
import socket
import threading

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.urls import reverse
from rest_framework.test import APIClient

from apps.dns_manager import audit
from apps.dns_manager.models import AuditLog, NameServer, Record, Zone
from apps.dns_manager.syslog import AuditSyslogHandler, parse_address

pytestmark = pytest.mark.django_db

CLIENT = '198.51.100.7'


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def audit_lines():
    handler = _Lines()
    logger = logging.getLogger('bindmanager.audit')
    logger.addHandler(handler)
    yield handler.lines
    logger.removeHandler(handler)


@pytest.fixture
def staff_client(staff_user, client):
    client.force_login(staff_user)
    return client


@pytest.fixture
def superuser(db):
    return User.objects.create_superuser('root', 'root@example.com', 'x')


@pytest.fixture
def admin_client(superuser, client):
    client.force_login(superuser)
    return client


@pytest.fixture
def record(zone, staff_user):
    return Record.objects.create(zone=zone, name='www', record_type='A',
                                 value='192.0.2.10', created_by=staff_user)


def _last(**filters):
    return AuditLog.objects.filter(**filters).order_by('-id').first()


# ── Old -> new values in the management UI ───────────────────────

class TestManageUi:
    def test_record_add_includes_the_value(self, staff_client, zone):
        staff_client.post(reverse('dns_manager:manage_record_add', args=[zone.pk]), {
            'name': 'api', 'record_type': 'A', 'value': '192.0.2.20', 'ttl': '300',
            'is_active': 'on'}, REMOTE_ADDR='172.18.0.5', HTTP_X_FORWARDED_FOR=CLIENT)
        entry = _last(action='create', entity_type='record')
        assert entry.detail == 'Added A "api" to example.com: 192.0.2.20 (TTL 300)'
        assert entry.ip_address == CLIENT

    def test_record_edit_shows_old_and_new_value(self, staff_client, zone, record):
        staff_client.post(reverse('dns_manager:manage_record_edit', args=[zone.pk, record.pk]), {
            'name': 'www', 'record_type': 'A', 'value': '192.0.2.20', 'ttl': '300',
            'is_active': 'on'})
        detail = _last(action='update', entity_type='record').detail
        assert detail.startswith('Updated A "www" in example.com: ')
        assert 'value: 192.0.2.10 → 192.0.2.20' in detail
        assert 'TTL: zone default → 300' in detail

    def test_record_edit_without_changes_says_so(self, staff_client, zone, record):
        staff_client.post(reverse('dns_manager:manage_record_edit', args=[zone.pk, record.pk]), {
            'name': 'www', 'record_type': 'A', 'value': '192.0.2.10', 'is_active': 'on'})
        assert _last(action='update').detail == 'Updated A "www" in example.com (no changes)'

    def test_record_delete_keeps_what_it_was(self, staff_client, zone, record):
        staff_client.post(reverse('dns_manager:manage_record_delete', args=[zone.pk, record.pk]))
        assert _last(action='delete').detail == \
            'Deleted A "www" from example.com (was 192.0.2.10)'

    def test_zone_edit_lists_changed_settings(self, staff_client, zone, nameserver):
        ns2 = NameServer.objects.create(name='ns2.example.com', address='192.0.2.2')
        staff_client.post(reverse('dns_manager:manage_zone_edit', args=[zone.pk]), {
            'name': 'example.com', 'zone_type': 'forward', 'ip_version': 4,
            'nameservers': [nameserver.pk, ns2.pk], 'refresh': 3600, 'retry': 900,
            'expire': 604800, 'minimum_ttl': 86400, 'default_ttl': 300})
        detail = _last(action='update', entity_type='zone').detail
        assert 'default ttl: 3600 → 300' in detail
        assert 'nameservers: ns1.example.com → ns1.example.com, ns2.example.com' in detail

    def test_user_privilege_change_is_explicit(self, admin_client, regular_user):
        admin_client.post(reverse('dns_manager:manage_user_edit', args=[regular_user.pk]), {
            'username': 'regular', 'email': '', 'first_name': '', 'last_name': '',
            'is_staff': 'on', 'is_active': 'on'})
        detail = _last(action='update', entity_type='user').detail
        assert 'staff status: no → yes' in detail


# ── The API ──────────────────────────────────────────────────────

class TestApi:
    def test_record_update_shows_old_and_new_value(self, staff_user, zone, record):
        api = APIClient()
        api.force_authenticate(staff_user)
        resp = api.patch(f'/api/v1/records/{record.pk}/', {'value': '192.0.2.30'},
                         format='json', REMOTE_ADDR='172.18.0.5', HTTP_X_FORWARDED_FOR=CLIENT)
        assert resp.status_code == 200
        entry = _last(action='update', entity_type='record')
        assert entry.detail == '[API] Updated A "www" in example.com: value: 192.0.2.10 → 192.0.2.30'
        assert entry.ip_address == CLIENT

    def test_audit_api_returns_the_ip(self, staff_user, zone):
        audit.write('create', 'zone', zone.pk, 'x', user=staff_user, ip=CLIENT)
        api = APIClient()
        api.force_authenticate(staff_user)
        assert api.get('/api/v1/audit/').json()['results'][0]['ip_address'] == CLIENT


# ── Sign-in ──────────────────────────────────────────────────────

def test_login_and_failed_login_record_the_ip(client, staff_user):
    client.post(reverse('login'), {'username': 'staff', 'password': 'wrong'},
                REMOTE_ADDR='172.18.0.5', HTTP_X_FORWARDED_FOR=CLIENT)
    client.post(reverse('login'), {'username': 'staff', 'password': 'x'},
                REMOTE_ADDR='172.18.0.5', HTTP_X_FORWARDED_FOR=CLIENT)
    assert _last(action='login_fail').ip_address == CLIENT
    assert _last(action='login').ip_address == CLIENT


def test_an_invalid_ip_is_not_stored(zone):
    assert audit.write('sync', 'zone', zone.pk, 'x', ip='unknown').ip_address is None


# ── /admin/ ──────────────────────────────────────────────────────

class TestAdmin:
    def _record_form(self, record, **changes):
        data = {'zone': record.zone_id, 'name': record.name, 'record_type': record.record_type,
                'value': record.value, 'ttl': '', 'priority': '', 'is_active': 'on',
                'created_by': record.created_by_id or ''}
        data.update(changes)
        return data

    def test_change_is_audited_with_old_and_new(self, admin_client, record):
        resp = admin_client.post(reverse('admin:dns_manager_record_change', args=[record.pk]),
                                 self._record_form(record, value='192.0.2.99'))
        assert resp.status_code == 302
        entry = _last(action='update', entity_type='record')
        assert entry.detail == \
            '[admin] Updated A "www" in example.com: value: 192.0.2.10 → 192.0.2.99'
        assert entry.user.username == 'root'

    def test_a_changed_link_shows_names_not_ids(self, admin_client, record, superuser):
        admin_client.post(reverse('admin:dns_manager_record_change', args=[record.pk]),
                          self._record_form(record, created_by=superuser.pk))
        assert _last(action='update', entity_type='record').detail.endswith(
            'created by: staff → root')

    def test_add_is_audited(self, admin_client, zone):
        resp = admin_client.post(reverse('admin:dns_manager_record_add'), {
            'zone': zone.pk, 'name': 'mail', 'record_type': 'A', 'value': '192.0.2.25',
            'ttl': '', 'priority': '', 'is_active': 'on', 'created_by': ''})
        assert resp.status_code == 302
        assert _last(action='create').detail == \
            '[admin] Added A "mail" to example.com: 192.0.2.25'

    def test_delete_is_audited(self, admin_client, record):
        pk = record.pk
        admin_client.post(reverse('admin:dns_manager_record_delete', args=[pk]), {'post': 'yes'})
        entry = _last(action='delete')
        assert entry.entity_id == pk
        assert entry.detail == '[admin] Deleted A "www" from example.com (was 192.0.2.10)'

    def test_bulk_delete_audits_each_object(self, admin_client, zone, record):
        other = Record.objects.create(zone=zone, name='ftp', record_type='A', value='192.0.2.21')
        admin_client.post(reverse('admin:dns_manager_record_changelist'), {
            'action': 'delete_selected', '_selected_action': [record.pk, other.pk],
            'post': 'yes'})
        assert not Record.objects.filter(pk__in=[record.pk, other.pk]).exists()
        details = set(AuditLog.objects.filter(action='delete').values_list('detail', flat=True))
        assert '[admin] Deleted A "www" from example.com (was 192.0.2.10)' in details
        assert '[admin] Deleted A "ftp" from example.com (was 192.0.2.21)' in details

    def test_password_change_never_logs_the_password(self, admin_client, regular_user):
        resp = admin_client.post(
            reverse('admin:auth_user_password_change', args=[regular_user.pk]),
            {'password1': 'N3w-Secret-Pass!', 'password2': 'N3w-Secret-Pass!',
             'usable_password': 'true'})
        assert resp.status_code == 302
        entry = _last(action='update', entity_type='user')
        assert entry.detail == '[admin] Updated user regular: password changed'
        assert 'N3w-Secret' not in entry.detail and 'pbkdf2' not in entry.detail

    def test_regenerate_key_action_is_audited(self, admin_client, nameserver):
        admin_client.post(reverse('admin:dns_manager_nameserver_changelist'), {
            'action': 'regenerate_api_key', '_selected_action': [nameserver.pk]})
        entry = _last(action='update', entity_type='nameserver')
        assert entry.detail == '[admin] Regenerated the API key for nameserver ns1.example.com'
        nameserver.refresh_from_db()
        assert nameserver.api_key not in entry.detail


class _FormDefaults(HTMLParser):
    """The values a browser would submit for the admin change form."""
    def __init__(self):
        super().__init__()
        self.data, self._select, self._textarea = {}, None, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = a.get('name')
        if tag == 'input' and name and a.get('type') not in ('submit', 'button', 'file'):
            if a.get('type') in ('checkbox', 'radio'):
                if 'checked' in a:
                    self.data.setdefault(name, []).append(a.get('value', 'on'))
            else:
                self.data[name] = a.get('value', '')
        elif tag == 'select' and name:
            self._select = name
            self.data.setdefault(name, [])
        elif tag == 'option' and self._select and 'selected' in a:
            self.data[self._select].append(a.get('value', ''))
        elif tag == 'textarea' and name:
            self._textarea = name
            self.data[name] = ''

    def handle_endtag(self, tag):
        if tag == 'select':
            self._select = None
        elif tag == 'textarea':
            self._textarea = None

    def handle_data(self, data):
        if self._textarea:
            self.data[self._textarea] += data.lstrip('\n') if not self.data[self._textarea] else data


def _form_defaults(client, url):
    parser = _FormDefaults()
    parser.feed(client.get(url).content.decode())
    return {k: v for k, v in parser.data.items() if k != 'csrfmiddlewaretoken'}


class TestAdminInlines:
    def test_zone_page_inline_record_change_and_delete(self, admin_client, zone, record):
        other = Record.objects.create(zone=zone, name='ftp', record_type='A', value='192.0.2.21')
        url = reverse('admin:dns_manager_zone_change', args=[zone.pk])
        data = _form_defaults(admin_client, url)
        rows = {data[f'records-{i}-id']: i for i in range(int(data['records-TOTAL_FORMS']))
                if data.get(f'records-{i}-id')}
        data[f'records-{rows[str(record.pk)]}-value'] = '192.0.2.50'
        data[f'records-{rows[str(other.pk)]}-DELETE'] = 'on'
        resp = admin_client.post(url, data)
        assert resp.status_code == 302, resp.content[:500]
        update = _last(action='update', entity_type='record')
        assert update.detail == \
            '[admin] Updated A "www" in example.com: value: 192.0.2.10 → 192.0.2.50'
        delete = _last(action='delete', entity_type='record')
        assert delete.entity_id == other.pk
        assert delete.detail == '[admin] Deleted A "ftp" from example.com (was 192.0.2.21)'
        # Only the inline records changed: no empty "zone (no changes)" entry.
        assert not AuditLog.objects.filter(entity_type='zone').exists()


def test_oauth_extra_data_is_never_logged(regular_user):
    from django import forms
    from social_django.models import UserSocialAuth

    class Form(forms.ModelForm):
        class Meta:
            model = UserSocialAuth
            fields = ['extra_data']

    social = UserSocialAuth.objects.create(user=regular_user, provider='authentik', uid='u1',
                                           extra_data={'access_token': 'old-secret'})
    form = Form({'extra_data': '{"access_token": "new-secret"}'}, instance=social)
    assert form.is_valid()
    text = audit.form_changes(form)
    assert text == 'extra data changed' and 'secret' not in text


# ── Log lines ────────────────────────────────────────────────────

class TestLogLines:
    def test_sent_after_commit(self, audit_lines, zone, staff_user,
                               django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            audit.write('update', 'record', 5, 'Updated A "www" in example.com: value: a → b',
                        user=staff_user, ip=CLIENT)
            assert audit_lines == []          # not before the commit
        assert len(audit_lines) == 1
        line = audit_lines[0]
        assert 'action=update user=staff ip=198.51.100.7 entity=record id=5 ' in line
        assert 'detail="Updated A \\"www\\" in example.com: value: a → b"' in line

    def test_not_sent_when_rolled_back(self, audit_lines, zone,
                                       django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            try:
                with transaction.atomic():
                    audit.write('delete', 'zone', zone.pk, 'Deleted zone example.com')
                    raise RuntimeError
            except RuntimeError:
                pass
        assert audit_lines == []

    def test_sync_entries_from_the_worker_are_sent(self, audit_lines, zone,
                                                   django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            AuditLog.objects.create(action='sync', entity_type='zone', entity_id=zone.pk,
                                    detail='Sync failed: example.com\nline 2')
        assert 'user=system ip=- entity=zone' in audit_lines[0]
        assert 'detail="Sync failed: example.com | line 2"' in audit_lines[0]

    def test_control_characters_are_escaped(self, zone):
        entry = audit.write('login_fail', 'user', None,
                            'Failed login for "\x1b[31madmin\x07" from 192.0.2.1')
        for fmt in ('kv', 'json'):
            line = audit.format_line(entry, fmt)
            assert '\x1b' not in line and '\x07' not in line
        assert '\\\\x1b[31madmin\\\\x07' in audit.format_line(entry, 'kv')

    def test_json_format(self, zone, staff_user):
        entry = audit.write('login', 'user', staff_user.pk, 'Login: staff', user=staff_user,
                            ip=CLIENT)
        data = json.loads(audit.format_line(entry, 'json'))
        assert data['action'] == 'login' and data['user'] == 'staff'
        assert data['ip'] == CLIENT and data['id'] == staff_user.pk
        assert data['audit_id'] == entry.pk and data['app'] == 'bindmanager'

    def test_very_long_detail_is_cut_in_the_line_only(self, zone):
        entry = audit.write('update', 'record', 1, 'x' * 10000)
        line = audit.format_line(entry, 'kv')
        assert len(line) < 4300 and 'truncated' in line
        assert len(AuditLog.objects.get(pk=entry.pk).detail) == 10000


# ── The syslog handler ───────────────────────────────────────────

def _record(msg='action=login user=staff'):
    return logging.LogRecord('bindmanager.audit', logging.INFO, __file__, 1, msg, None, None)


class TestSyslogHandler:
    def test_parse_address(self):
        assert parse_address('logs.example.com') == ('logs.example.com', 514)
        assert parse_address('192.0.2.5:1514') == ('192.0.2.5', 1514)
        assert parse_address('[2001:db8::5]:6514') == ('2001:db8::5', 6514)
        assert parse_address('2001:db8::5') == ('2001:db8::5', 514)
        for bad in ('', ':514', 'host:abc', 'host:70000'):
            with pytest.raises(ValueError):
                parse_address(bad)

    def test_bad_settings_are_refused(self):
        with pytest.raises(ValueError):
            AuditSyslogHandler('127.0.0.1', protocol='tls')
        with pytest.raises(ValueError):
            AuditSyslogHandler('127.0.0.1', facility='nope')

    def test_udp_sends_one_rfc5424_message(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(('127.0.0.1', 0))
        server.settimeout(2)
        handler = AuditSyslogHandler(f'127.0.0.1:{server.getsockname()[1]}',
                                     facility='local0', hostname='bm-app')
        try:
            handler.emit(_record())
            data = server.recv(4096).decode()
        finally:
            handler.close()
            server.close()
        # local0 (16) * 8 + info (6) = 134
        assert data.startswith('<134>1 ')
        assert ' bm-app bindmanager - audit - action=login user=staff' in data

    def test_tcp_frames_each_message_with_a_newline(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        server.settimeout(2)
        received = []

        def accept():
            conn, _ = server.accept()
            conn.settimeout(2)
            buf = b''
            while buf.count(b'\n') < 2:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            received.append(buf)
            conn.close()

        thread = threading.Thread(target=accept)
        thread.start()
        handler = AuditSyslogHandler(f'127.0.0.1:{server.getsockname()[1]}', protocol='tcp')
        try:
            handler.emit(_record('one'))
            handler.emit(_record('two'))
            thread.join(3)
        finally:
            handler.close()
            server.close()
        lines = received[0].decode().splitlines()
        assert len(lines) == 2
        assert lines[0].endswith(' - audit - one') and lines[1].endswith(' - audit - two')

    def test_unreachable_server_never_raises_and_backs_off(self, capsys):
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()                      # nothing listens there now
        handler = AuditSyslogHandler(f'127.0.0.1:{port}', protocol='tcp')
        attempts = []
        real_connect = handler._connect
        handler._connect = lambda: (attempts.append(1), real_connect())[1]
        handler.emit(_record())            # fails: refused
        handler.emit(_record())            # within the back-off: not even tried
        handler.close()
        assert len(attempts) == 2          # first send + its one reconnect, then nothing
        err = capsys.readouterr().err
        assert err.count('cannot send to 127.0.0.1') == 1
