import secrets

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.contrib.auth.models import User
from django.db.models.signals import m2m_changed, pre_delete
from django.dispatch import receiver
from django.utils import timezone

from .validators import (
    normalize_nameserver_name, normalize_owner, normalize_target, validate_priority,
    validate_record_conflicts, validate_record_value,
    validate_soa_contact, validate_soa_primary,
)


def _version_tuple(version: str) -> tuple:
    parts = []
    for p in version.split('.'):
        digits = ''.join(c for c in p if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _mark_zones_dirty(zone_qs):
    """Queue zones for re-sync. Bumps updated_at too, so a sync already in
    progress sees the change and leaves the zone dirty (see tasks.sync_zone)."""
    zone_qs.update(is_dirty=True, updated_at=timezone.now())


class NameServer(models.Model):
    name = models.CharField(max_length=255, unique=True)
    address = models.GenericIPAddressField()
    config_dir = models.CharField(max_length=512, default='/etc/bind')
    # Bearer credential used by the pull agent (see apps/api/v1/agent_views.py)
    # running on this physical nameserver to authenticate itself and scope
    # which zones it's allowed to fetch. Generated once on first save.
    api_key = models.CharField(max_length=64, unique=True, blank=True, editable=False)
    is_active = models.BooleanField(default=True)
    # Reported by the pull agent on each run (see AgentZoneListView)
    agent_version = models.CharField(max_length=32, blank=True, default='')
    agent_last_seen = models.DateTimeField(null=True, blank=True)
    # {zone name: serial named is serving, or None if not loaded}, as the
    # agent last reported it (AgentStatusView), and the time of the zone-list
    # fetch that report answers. Empty for agents before 0.2.13.
    serving = models.JSONField(default=dict, blank=True)
    serving_as_of = models.DateTimeField(null=True, blank=True)
    # An alert was written that this agent went silent (health.alert_silent_agents)
    agent_alerted = models.BooleanField(default=False, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'nameservers'

    def __str__(self):
        return self.name

    def clean(self):
        # Runs for ModelForms (manage UI, Django admin); the API serializer
        # calls the same function itself.
        try:
            self.name = normalize_nameserver_name(self.name)
        except ValidationError as e:
            raise ValidationError({'name': e.messages})

    def save(self, *args, **kwargs):
        if not self.api_key:
            self.api_key = secrets.token_hex(32)
        renamed = (self.pk is not None and
                   NameServer.objects.filter(pk=self.pk).exclude(name=self.name).exists())
        super().save(*args, **kwargs)
        if renamed:
            _mark_zones_dirty(self.zones.all())

    def delete(self, *args, **kwargs):
        # Its NS records disappear from every zone it served. In one
        # transaction, so a sync can't run between the two and miss it.
        with transaction.atomic():
            _mark_zones_dirty(self.zones.all())
            return super().delete(*args, **kwargs)

    @property
    def agent_status(self) -> str:
        """'never' (no check-in yet), 'unknown' (agent too old to report a
        version), 'outdated' (older than the agent this app ships) or 'current'."""
        from django.conf import settings
        if not self.agent_last_seen:
            return 'never'
        if not self.agent_version:
            return 'unknown'
        latest = getattr(settings, 'LATEST_AGENT_VERSION', '')
        if latest and _version_tuple(self.agent_version) < _version_tuple(latest):
            return 'outdated'
        return 'current'

    @property
    def agent_last_seen_ago(self) -> str:
        """'just now' / '3 minutes ago' — timesince alone says '0 minutes'."""
        from django.utils.timesince import timesince
        if not self.agent_last_seen:
            return ''
        if (timezone.now() - self.agent_last_seen).total_seconds() < 60:
            return 'just now'
        return f'{timesince(self.agent_last_seen)} ago'

    @property
    def agent_is_stale(self) -> bool:
        """True if an active nameserver's agent hasn't checked in recently."""
        from django.conf import settings
        if not self.is_active or not self.agent_last_seen:
            return False
        limit = timezone.timedelta(minutes=getattr(settings, 'AGENT_STALE_AFTER_MINUTES', 10))
        return timezone.now() - self.agent_last_seen > limit

    @property
    def api_key_hint(self) -> str:
        """The key's last 4 characters, to tell keys apart without showing them."""
        return f'…{self.api_key[-4:]}' if self.api_key else ''

    def regenerate_api_key(self):
        self.api_key = secrets.token_hex(32)
        self.save(update_fields=['api_key', 'updated_at'])


class Zone(models.Model):
    class ZoneType(models.TextChoices):
        FORWARD = 'forward', 'Forward'
        REVERSE = 'reverse', 'Reverse'

    class IPVersion(models.IntegerChoices):
        IPV4 = 4, 'IPv4'
        IPV6 = 6, 'IPv6'

    name = models.CharField(max_length=255, unique=True, db_index=True)
    zone_type = models.CharField(max_length=10, choices=ZoneType.choices, default=ZoneType.FORWARD)
    ip_version = models.IntegerField(choices=IPVersion.choices, default=IPVersion.IPV4)
    nameservers = models.ManyToManyField(NameServer, related_name='zones', blank=True)
    serial = models.PositiveBigIntegerField(default=1)
    refresh = models.PositiveIntegerField(default=3600)
    retry = models.PositiveIntegerField(default=900)
    expire = models.PositiveIntegerField(default=604800)
    minimum_ttl = models.PositiveIntegerField(default=86400)
    default_ttl = models.PositiveIntegerField(default=3600)
    # SOA overrides; blank keeps the defaults (the first assigned nameserver,
    # and hostmaster.<zone>.).
    soa_primary = models.CharField(
        'SOA primary server', max_length=255, blank=True, default='',
        validators=[validate_soa_primary],
        help_text='Host name written as the primary server in the SOA. '
                  'Blank: the first assigned nameserver (with the zone\'s own '
                  'NS records: the first of those).')
    soa_contact = models.CharField(
        'SOA contact', max_length=255, blank=True, default='',
        validators=[validate_soa_contact],
        help_text='E-mail address written in the SOA, e.g. hostmaster@example.com. '
                  'Blank: hostmaster.<zone>.')
    # Off: one NS record per assigned nameserver. On: the zone's own apex NS
    # records are its NS set, e.g. to keep a zone's published NS records as
    # they were in another system, or to leave a server that serves the zone
    # out of them. The assigned nameservers still receive the zone either way.
    ns_from_records = models.BooleanField(
        'Use the zone\'s own NS records', default=False,
        help_text='Write only the NS records added to this zone at @, instead '
                  'of one per assigned nameserver. The assigned nameservers '
                  'still serve the zone. Add the NS records first.')
    is_dirty = models.BooleanField(default=True, db_index=True)
    # The last zone file that passed central validation, and its serial.
    # Pull agents are only ever served this, so a pending (dirty) or failing
    # edit never reaches — or removes the zone from — the nameservers.
    published_content = models.TextField(blank=True, default='')
    published_serial = models.PositiveBigIntegerField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    # Set between a rename and the next sync: the old name, which the published
    # file is for. Nameservers go on serving it under that name until then.
    published_name = models.CharField(max_length=255, blank=True, default='', db_index=True,
                                      editable=False)
    # Set while a sync_zone task works on the zone, so overlapping dispatches
    # (beat runs every minute) skip it instead of writing concurrently.
    sync_lock_until = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='zones_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'zones'
        indexes = [models.Index(fields=['is_dirty'])]

    def __str__(self):
        return self.name

    # Fields written into the zone file; changing any of them needs a re-sync.
    CONTENT_FIELDS = ('name', 'refresh', 'retry', 'expire', 'minimum_ttl', 'default_ttl',
                      'soa_primary', 'soa_contact', 'ns_from_records')

    # Written by the sync (tasks.sync_zone) while people edit. A plain save()
    # leaves them alone: this instance may have been read before a sync
    # finished, and writing its old serial or published version back would
    # undo that sync and reuse a serial the nameservers already have.
    SYNC_FIELDS = ('serial', 'is_dirty', 'published_content', 'published_serial',
                   'published_at', 'published_name', 'sync_lock_until')

    def save(self, *args, **kwargs):
        if self._state.adding:
            # Continue after the serial of a deleted zone with this name
            self.serial = max(self.serial, RetiredSerial.last(self.name))
            return super().save(*args, **kwargs)
        with transaction.atomic():
            self._save_existing(*args, **kwargs)

    def _save_existing(self, *args, **kwargs):
        if kwargs.get('update_fields') is None and not kwargs.get('force_insert'):
            skip = set(self.SYNC_FIELDS) | self.get_deferred_fields()
            kwargs['update_fields'] = {f.name for f in self._meta.concrete_fields
                                       if not f.primary_key and f.attname not in skip}
        update_fields = kwargs.get('update_fields')
        renamed_from = None
        if self.pk is not None and not self._state.adding and (
                update_fields is None or set(update_fields) & set(self.CONTENT_FIELDS)):
            old = Zone.objects.filter(pk=self.pk).values(*self.CONTENT_FIELDS).first()
            if old and any(old[f] != getattr(self, f) for f in self.CONTENT_FIELDS):
                self.is_dirty = True
                if update_fields is not None:
                    kwargs['update_fields'] = set(update_fields) | {'is_dirty', 'updated_at'}
                if old['name'] != self.name:
                    renamed_from = old['name']
        super().save(*args, **kwargs)
        if renamed_from:
            current = Zone.objects.filter(pk=self.pk)
            RetiredSerial.retire(renamed_from, current)
            last = RetiredSerial.last(self.name)
            current.filter(serial__lt=last).update(serial=last)
            # What's published stays under the name it was published for
            current.filter(published_serial__isnull=False, published_name='').update(
                published_name=renamed_from)
            current.filter(published_name=self.name).update(published_name='')   # renamed back

    @property
    def published_as(self) -> str:
        """The name nameservers know the published version by."""
        return self.published_name or self.name

    def own_ns_records(self):
        """The zone's active NS records at the apex (its NS set when
        ns_from_records is on), oldest first."""
        return (self.records.filter(is_active=True, record_type='NS')
                .filter(models.Q(name__in=('@', '')) | models.Q(name__iexact=f'{self.name}.'))
                .order_by('pk'))

    def own_ns_error(self, ns_from_records: bool) -> str:
        """Why ns_from_records can't be on for this zone, or ''. Without NS
        records at @ the zone would have no NS set and fail its check."""
        if ns_from_records and (self.pk is None or not self.own_ns_records().exists()):
            return ('Add the zone\'s NS records at @ first (as records), then turn this on. '
                    'Without them the zone has no NS records and can\'t be published.')
        return ''

    def serving_status(self) -> list[tuple['NameServer', str, int | None]]:
        """(nameserver, state, serial it serves) for each active nameserver
        of this zone.

        'live': serving the published serial. 'updating': its agent hasn't
        run since the zone was published. 'behind': its agent ran since and
        still isn't serving it, or hasn't run for AGENT_STALE_AFTER_MINUTES
        after the publish. 'unknown': the agent doesn't report (before 0.2.13).
        """
        from django.conf import settings
        grace = timezone.timedelta(minutes=getattr(settings, 'AGENT_STALE_AFTER_MINUTES', 10))
        result = []
        for ns in self.nameservers.all():
            if not ns.is_active:
                continue
            served = ns.serving.get(self.published_as)
            if self.published_serial is None or ns.serving_as_of is None:
                state = 'unknown'
            elif served == self.published_serial:
                state = 'live'
            elif (self.published_at and ns.serving_as_of < self.published_at
                    and timezone.now() - self.published_at < grace):
                state = 'updating'
            else:
                state = 'behind'
            result.append((ns, state, served))
        return result

    def mark_dirty(self):
        self.is_dirty = True
        self.save(update_fields=['is_dirty', 'updated_at'])


class RetiredSerial(models.Model):
    """The last serial of a zone name that was deleted or renamed away.

    Agents fetch a zone only when its serial changes. A zone created again
    under the same name on the same day would restart at the same serial, and
    an agent that hadn't run in between would keep serving the old zone. New
    zones therefore continue from here.
    """
    name = models.CharField(max_length=255, unique=True)
    serial = models.PositiveBigIntegerField()

    class Meta:
        db_table = 'retired_serials'

    def __str__(self):
        return f'{self.name} {self.serial}'

    @classmethod
    def last(cls, name: str) -> int:
        return cls.objects.filter(name=name).values_list('serial', flat=True).first() or 0

    @classmethod
    def retire(cls, name: str, zone_qs) -> None:
        # Read from the database: the instance at hand may predate a sync
        serial = zone_qs.values_list('serial', flat=True).first()
        if serial is not None:
            cls.objects.update_or_create(
                name=name, defaults={'serial': max(serial, cls.last(name))})


@receiver(pre_delete, sender=Zone)
def _retire_serial(sender, instance, **kwargs):
    """A signal, so bulk deletes (Django admin) are covered too."""
    RetiredSerial.retire(instance.name, Zone.objects.filter(pk=instance.pk))


@receiver(m2m_changed, sender=Zone.nameservers.through)
def _nameservers_changed(sender, instance, action, reverse, pk_set, **kwargs):
    """Assigning or removing nameservers changes the zone's NS records."""
    if action not in ('post_add', 'post_remove', 'post_clear'):
        return
    if not reverse:                       # zone.nameservers.add/remove/set/clear
        _mark_zones_dirty(Zone.objects.filter(pk=instance.pk))
    elif pk_set:                          # nameserver.zones.add/remove
        _mark_zones_dirty(Zone.objects.filter(pk__in=pk_set))
    elif action == 'post_clear':          # nameserver.zones.clear(): pk_set unknown
        _mark_zones_dirty(Zone.objects.all())


class Record(models.Model):
    class RecordType(models.TextChoices):
        A     = 'A',     'A'
        AAAA  = 'AAAA',  'AAAA'
        CNAME = 'CNAME', 'CNAME'
        MX    = 'MX',    'MX'
        NS    = 'NS',    'NS'
        PTR   = 'PTR',   'PTR'
        SOA   = 'SOA',   'SOA'
        SRV   = 'SRV',   'SRV'
        TXT   = 'TXT',   'TXT'
        CAA   = 'CAA',   'CAA'

    zone = models.ForeignKey(Zone, on_delete=models.CASCADE, related_name='records')
    name = models.CharField(max_length=255)
    record_type = models.CharField(max_length=10, choices=RecordType.choices, db_index=True)
    ttl = models.PositiveIntegerField(null=True, blank=True)
    value = models.TextField()
    priority = models.PositiveSmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='records_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'records'
        indexes = [
            models.Index(fields=['zone', 'record_type']),
            models.Index(fields=['name']),
        ]

    def __str__(self):
        return f'{self.name} {self.record_type} {self.value}'

    def clean(self):
        # Runs for ModelForms (manage UI, Django admin); the API serializer
        # calls the same validators itself.
        errors = {}
        try:
            validate_record_value(self.record_type, self.value)
            if self.zone_id:
                self.value = normalize_target(self.record_type, self.value, self.zone.name)
        except ValidationError as e:
            errors['value'] = e.messages
        try:
            validate_priority(self.record_type, self.priority)
        except ValidationError as e:
            errors['priority'] = e.messages
        if self.zone_id:
            try:
                self.name = normalize_owner(self.name, self.zone.name, self.record_type)
            except ValidationError as e:
                errors['name'] = e.messages
        if errors:
            raise ValidationError(errors)
        if self.zone_id and self.is_active:
            validate_record_conflicts(self.zone, self.record_type, self.name,
                                      self.value, self.priority, exclude_pk=self.pk)

    def _lock_zone(self):
        # Take the zone row's write lock before touching the record. Inserting
        # a record share-locks the zone row (foreign key) and mark_dirty() then
        # needs it exclusively, so two concurrent writes to one zone used to
        # deadlock (MariaDB 1213, a 500 from the API); now they queue.
        Zone.objects.select_for_update().filter(pk=self.zone_id).values_list('pk').first()

    def save(self, *args, **kwargs):
        with transaction.atomic():
            self._lock_zone()
            old_zone_id = (Record.objects.filter(pk=self.pk).values_list('zone_id', flat=True).first()
                           if self.pk else None)
            super().save(*args, **kwargs)
            self.zone.mark_dirty()
            if old_zone_id and old_zone_id != self.zone_id:
                # Moved to another zone: the old one no longer has it
                _mark_zones_dirty(Zone.objects.filter(pk=old_zone_id))

    def delete(self, *args, **kwargs):
        zone = self.zone
        with transaction.atomic():
            self._lock_zone()
            result = super().delete(*args, **kwargs)
            zone.mark_dirty()
        return result


class AuditLog(models.Model):
    class Action(models.TextChoices):
        CREATE     = 'create',     'Create'
        UPDATE     = 'update',     'Update'
        DELETE     = 'delete',     'Delete'
        SYNC       = 'sync',       'Sync'
        LOGIN      = 'login',      'Login'
        LOGOUT     = 'logout',     'Logout'
        LOGIN_FAIL = 'login_fail', 'Login Failed'
        ALERT      = 'alert',      'Alert'

    user = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    # The user's name at the time, kept when the user is renamed or deleted.
    username = models.CharField(max_length=150, blank=True, default='')
    action = models.CharField(max_length=20, choices=Action.choices)
    entity_type = models.CharField(max_length=50)
    entity_id = models.PositiveIntegerField(null=True)
    detail = models.TextField(blank=True)
    # The client the action came from (as seen by our own proxy); empty for
    # system actions such as zone syncs.
    ip_address = models.GenericIPAddressField('IP address', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'audit_log'

    def save(self, *args, **kwargs):
        if self._state.adding and self.user_id and not self.username:
            self.username = self.user.username
        super().save(*args, **kwargs)

    @property
    def actor(self) -> str:
        return self.username or 'system'

    def __str__(self):
        return f'{self.action} {self.entity_type}:{self.entity_id}'
