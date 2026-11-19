"""
Per-zone SOA primary server, SOA contact and "use the zone's own NS records":
- blank settings render exactly as before
- the contact is written as a DNS name (mailbox dots escaped)
- with ns_from_records, the apex NS set is the zone's own NS records and the
  assigned nameservers are left out of it (they still receive the zone)
- with ns_from_records and no SOA primary set, the SOA names the zone's
  first own NS record (not an assigned server left out of the NS set)
- the option can't be turned on without NS records at @ (the zone would
  have no NS set and fail its check)
- a reverse zone created for an A record inherits the forward zone's SOA
  primary, contact and own NS records
- invalid values are rejected by the form and the API; changing a setting
  queues the zone for a re-sync
"""
import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from apps.dns_manager.forms import ZoneForm
from apps.dns_manager.ptr import sync_ptr
from apps.dns_manager.models import Record, Zone
from apps.dns_manager.validators import (
    absolute_name, soa_contact_rname, validate_soa_contact, validate_soa_primary,
)
from apps.dns_manager.zone_engine.generator import build_zone, render_zone


def _soa_line(content):
    return next(l for l in content.splitlines() if l.startswith('@') and ' SOA ' in l)




def _apex_ns(content):
    """NS targets at the apex, in file order."""
    out = []
    for line in content.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == '@' and 'NS' in parts and 'SOA' not in parts:
            out.append(parts[-1])
    return out


# ── validators ───────────────────────────────────────────────────────────────

class TestSoaContact:
    @pytest.mark.parametrize('value, rname', [
        ('hostmaster@example.com', 'hostmaster.example.com.'),
        ('hostmaster@example.com.', 'hostmaster.example.com.'),
        ('first.last@example.net', 'first\\.last.example.net.'),
        ('hostmaster.example.com', 'hostmaster.example.com.'),
        ('hostmaster.example.com.', 'hostmaster.example.com.'),
        ('  soa@example.org ', 'soa.example.org.'),
    ])
    def test_rname(self, value, rname):
        validate_soa_contact(value)
        assert soa_contact_rname(value) == rname

    @pytest.mark.parametrize('value', [
        'host master@example.com', 'a@b@', '@example.com', 'x@', 'x@exa mple.com',
        'hostmaster@example..com', '.x@example.com', 'x;y@example.com', 'bad name',
    ])
    def test_invalid(self, value):
        with pytest.raises(ValidationError):
            validate_soa_contact(value)

    def test_blank_allowed(self):
        validate_soa_contact('')


class TestSoaPrimary:
    @pytest.mark.parametrize('value', ['ns1.example.com', 'ns1.example.com.', ''])
    def test_valid(self, value):
        validate_soa_primary(value)

    @pytest.mark.parametrize('value', ['ns_1.example.com', 'ns1..example.com', '192.0.2.1 x', 'a b'])
    def test_invalid(self, value):
        with pytest.raises(ValidationError):
            validate_soa_primary(value)


# ── rendering ────────────────────────────────────────────────────────────────

@pytest.fixture
def ns2(db):
    from apps.dns_manager.models import NameServer
    return NameServer.objects.create(name='ns2.example.com', address='192.0.2.2')


@pytest.mark.django_db
class TestRendering:
    def test_defaults_unchanged(self, zone):
        content = render_zone(zone)
        assert _soa_line(content).split()[3:5] == ['ns1.example.com.', 'hostmaster.example.com.']
        assert _apex_ns(content) == ['ns1.example.com.']

    def test_soa_primary_and_contact(self, zone):
        zone.soa_primary = 'primary.example.net'
        zone.soa_contact = 'first.last@example.net'
        content = render_zone(zone)
        assert _soa_line(content).split()[3:5] == ['primary.example.net.', 'first\\.last.example.net.']

    def test_ns_from_records_uses_own_ns_records(self, zone, ns2):
        zone.nameservers.add(ns2)
        Record.objects.create(zone=zone, name='@', record_type='NS', value='ns1.example.com.')
        Record.objects.create(zone=zone, name='@', record_type='NS', value='alias.example.org.', ttl=120)
        zone.ns_from_records = True
        content = render_zone(zone)
        # ns2 serves the zone but isn't in the NS set; the alias is
        assert sorted(_apex_ns(content)) == ['alias.example.org.', 'ns1.example.com.']
        assert set(zone.nameservers.values_list('name', flat=True)) == {'ns1.example.com', 'ns2.example.com'}

    def test_ns_from_records_off_keeps_assigned_ns(self, zone, ns2):
        zone.nameservers.add(ns2)
        content = render_zone(zone)
        assert sorted(_apex_ns(content)) == ['ns1.example.com.', 'ns2.example.com.']

    def test_delegations_still_rendered(self, zone):
        Record.objects.create(zone=zone, name='sub', record_type='NS', value='ns.example.org.')
        zone.ns_from_records = True
        Record.objects.create(zone=zone, name='@', record_type='NS', value='ns1.example.com.')
        content = render_zone(zone)
        assert any(l.split()[:1] == ['sub'] and 'ns.example.org.' in l for l in content.splitlines())

    def test_soa_primary_defaults_to_first_own_ns(self, zone, ns2):
        # ns1 is assigned but deliberately not in the NS set
        Record.objects.create(zone=zone, name='@', record_type='NS', value='ns2.example.com.')
        Record.objects.create(zone=zone, name='@', record_type='NS', value='alias')   # relative
        zone.ns_from_records = True
        content = render_zone(zone)
        assert _soa_line(content).split()[3] == 'ns2.example.com.'
        assert 'ns1.example.com.' not in _soa_line(content)

    def test_absolute_name(self):
        assert absolute_name('alias', 'example.com') == 'alias.example.com.'
        assert absolute_name('ns.example.org.', 'example.com') == 'ns.example.org.'
        assert absolute_name('@', 'example.com') == 'example.com.'

    def test_build_zone_uses_overrides(self, zone):
        zone.soa_contact = 'hostmaster@example.net'
        content, serial = build_zone(zone)
        assert serial > zone.serial
        assert 'hostmaster.example.net.' in _soa_line(content)


# ── form, API, dirty tracking ────────────────────────────────────────────────

@pytest.mark.django_db
class TestEditing:
    def _form_data(self, zone, **extra):
        data = {
            'name': zone.name, 'zone_type': zone.zone_type, 'ip_version': zone.ip_version,
            'nameservers': list(zone.nameservers.values_list('pk', flat=True)),
            'refresh': zone.refresh, 'retry': zone.retry, 'expire': zone.expire,
            'minimum_ttl': zone.minimum_ttl, 'default_ttl': zone.default_ttl,
        }
        data.update(extra)
        return data

    def test_form_saves_overrides_and_marks_dirty(self, zone):
        Record.objects.create(zone=zone, name='@', record_type='NS', value='ns1.example.com.')
        form = ZoneForm(self._form_data(zone, soa_contact='hostmaster@example.net',
                                        soa_primary='ns1.example.com', ns_from_records='on'),
                        instance=zone)
        assert form.is_valid(), form.errors
        form.save()
        zone.refresh_from_db()
        assert (zone.soa_contact, zone.soa_primary, zone.ns_from_records) == \
            ('hostmaster@example.net', 'ns1.example.com', True)
        assert zone.is_dirty is True

    def test_form_rejects_own_ns_without_ns_records(self, zone):
        Record.objects.create(zone=zone, name='sub', record_type='NS', value='ns.example.org.')  # not @
        form = ZoneForm(self._form_data(zone, ns_from_records='on'), instance=zone)
        assert not form.is_valid()
        assert 'ns_from_records' in form.errors

    def test_form_rejects_own_ns_on_new_zone(self, db):
        form = ZoneForm({'name': 'new.example', 'zone_type': 'forward', 'ip_version': 4,
                         'refresh': 3600, 'retry': 900, 'expire': 604800, 'minimum_ttl': 86400,
                         'default_ttl': 3600, 'ns_from_records': 'on'})
        assert not form.is_valid()
        assert 'ns_from_records' in form.errors

    def test_form_rejects_bad_contact(self, zone):
        form = ZoneForm(self._form_data(zone, soa_contact='not an address'), instance=zone)
        assert not form.is_valid()
        assert 'soa_contact' in form.errors

    @pytest.mark.parametrize('field, value', [
        ('soa_contact', 'hostmaster@example.net'),
        ('soa_primary', 'ns9.example.com'),
        ('ns_from_records', True),
    ])
    def test_model_save_marks_dirty(self, zone, field, value):
        Record.objects.create(zone=zone, name='@', record_type='NS', value='ns1.example.com.')
        Zone.objects.filter(pk=zone.pk).update(is_dirty=False)
        zone.refresh_from_db()
        setattr(zone, field, value)
        zone.save()
        zone.refresh_from_db()
        assert zone.is_dirty is True

    def test_api_round_trip_and_validation(self, zone, staff_user):
        client = APIClient()
        client.force_authenticate(staff_user)
        url = f'/api/v1/zones/{zone.pk}/'
        resp = client.patch(url, {'ns_from_records': True}, format='json')
        assert resp.status_code == 400 and 'ns_from_records' in resp.json()
        Record.objects.create(zone=zone, name='@', record_type='NS', value='ns1.example.com.')
        resp = client.patch(url, {'soa_contact': 'soa@example.net', 'ns_from_records': True}, format='json')
        assert resp.status_code == 200, resp.content
        assert resp.json()['soa_contact'] == 'soa@example.net'
        assert resp.json()['ns_from_records'] is True
        resp = client.patch(url, {'soa_primary': 'bad_host.example.com'}, format='json')
        assert resp.status_code == 400
        assert 'soa_primary' in resp.json()
        # unrelated edits keep working while the option stays on
        resp = client.patch(url, {'refresh': 7200}, format='json')
        assert resp.status_code == 200, resp.content

    def test_api_create_rejects_own_ns(self, db, staff_user):
        client = APIClient()
        client.force_authenticate(staff_user)
        resp = client.post('/api/v1/zones/', {'name': 'new.example', 'ns_from_records': True}, format='json')
        assert resp.status_code == 400 and 'ns_from_records' in resp.json()


@pytest.mark.django_db
class TestReverseZoneInherits:
    def test_reverse_zone_copies_soa_and_own_ns(self, zone, ns2):
        zone.nameservers.add(ns2)
        Record.objects.create(zone=zone, name='@', record_type='NS', value='ns1.example.com.', ttl=86400)
        Record.objects.create(zone=zone, name='@', record_type='NS', value='alias')   # relative to example.com
        Zone.objects.filter(pk=zone.pk).update(ns_from_records=True, soa_contact='soa@example.net',
                                               soa_primary='ns1.example.com')
        zone.refresh_from_db()
        a = Record.objects.create(zone=zone, name='www', record_type='A', value='192.0.2.25')
        sync_ptr(a)
        rev = Zone.objects.get(name='2.0.192.in-addr.arpa')
        assert (rev.soa_primary, rev.soa_contact, rev.ns_from_records) == \
            ('ns1.example.com', 'soa@example.net', True)
        assert set(rev.nameservers.values_list('name', flat=True)) == {'ns1.example.com', 'ns2.example.com'}
        assert sorted(rev.own_ns_records().values_list('value', 'ttl')) == \
            [('alias.example.com.', None), ('ns1.example.com.', 86400)]
        assert sorted(_apex_ns(render_zone(rev))) == ['alias.example.com.', 'ns1.example.com.']

    def test_reverse_zone_default_when_forward_uses_assigned_ns(self, zone):
        a = Record.objects.create(zone=zone, name='www', record_type='A', value='192.0.2.25')
        sync_ptr(a)
        rev = Zone.objects.get(name='2.0.192.in-addr.arpa')
        assert (rev.soa_primary, rev.soa_contact, rev.ns_from_records) == ('', '', False)
        assert not rev.own_ns_records().exists()


@pytest.mark.django_db
def test_zone_pages_show_settings(client, staff_user, zone):
    client.force_login(staff_user)
    Record.objects.create(zone=zone, name='@', record_type='NS', value='ns1.example.com.')
    zone.ns_from_records = True
    zone.soa_contact = 'soa@example.net'
    zone.save()
    for name in ('dns_manager:manage_zone_edit', 'dns_manager:manage_zone_detail', 'dns_manager:zone_detail'):
        resp = client.get(reverse(name, args=[zone.pk]))
        assert resp.status_code == 200, name
        assert 'soa@example.net' in resp.content.decode(), name
    # an invalid value opens the collapsed SOA section, so the error is visible
    data = {'name': zone.name, 'zone_type': 'forward', 'ip_version': 4,
            'nameservers': [zone.nameservers.first().pk], 'refresh': 3600, 'retry': 900,
            'expire': 604800, 'minimum_ttl': 86400, 'default_ttl': 3600,
            'soa_contact': 'not valid', 'ns_from_records': 'on'}
    body = client.post(reverse('dns_manager:manage_zone_edit', args=[zone.pk]), data).content.decode()
    assert 'form-errors' in body
    assert '<details class="card" style="margin-bottom:1rem" open>' in body
