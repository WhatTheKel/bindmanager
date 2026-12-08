"""The audit trail.

Every audit entry is written with write(), from the management UI, the API,
the Django admin, sign-in and token events, and zone syncs. The helpers here
describe what was created, changed (old -> new) or deleted, so each entry
says exactly what happened.

Each committed entry is also sent to the 'bindmanager.audit' logger as one
line: to the container log always, and to a syslog server when
AUDIT_SYSLOG_ADDRESS is set (see syslog.py). Entries are sent only once the
database transaction commits, so a change that was rolled back is never
reported.
"""
import ipaddress
import json
import logging

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_save

from .models import AuditLog, NameServer, Record, Zone

log = logging.getLogger('bindmanager.audit')

# Longest detail sent in one log line (the database keeps it all).
MAX_LINE_DETAIL = 4000

# Fields whose values are never written to the audit trail, only that they
# changed. extra_data: social_django's UserSocialAuth keeps OAuth tokens there.
_SENSITIVE = ('password', 'secret', 'token', 'api_key', 'key_hash', 'extra_data')


# ── Writing entries ──────────────────────────────────────────────

def _valid_ip(value) -> str | None:
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        return None


def write(action, entity_type, entity_id, detail, *, request=None, user=None, ip=None):
    """Create one AuditLog entry. With a request, the user and the client
    IP (as seen by our own proxy) come from it."""
    if request is not None:
        from apps.accounts.client_ip import client_ip
        if user is None and getattr(request, 'user', None) is not None \
                and request.user.is_authenticated:
            user = request.user
        if ip is None:
            ip = client_ip(request)
    if not isinstance(entity_id, int):
        try:
            entity_id = int(entity_id) if entity_id is not None else None
        except (TypeError, ValueError):
            entity_id = None
    return AuditLog.objects.create(
        user=user, action=action, entity_type=entity_type, entity_id=entity_id,
        detail=detail, ip_address=_valid_ip(ip) if ip else None,
    )


# ── Describing objects and changes ───────────────────────────────

# The fields compared for "old -> new", per model.
_FIELDS = {
    Record:     ('zone', 'record_type', 'name', 'value', 'ttl', 'priority', 'is_active'),
    Zone:       ('name', 'zone_type', 'ip_version', 'nameservers', 'refresh', 'retry',
                 'expire', 'minimum_ttl', 'default_ttl', 'soa_primary', 'soa_contact',
                 'ns_from_records'),
    NameServer: ('name', 'address', 'config_dir', 'is_active'),
}
_USER_FIELDS = ('username', 'email', 'first_name', 'last_name',
                'is_active', 'is_staff', 'is_superuser')


def _fields_for(obj):
    from django.contrib.auth import get_user_model
    if isinstance(obj, get_user_model()):
        return _USER_FIELDS
    return _FIELDS.get(type(obj), ())


def _is_sensitive(name: str) -> bool:
    name = name.lower()
    return any(s in name for s in _SENSITIVE)


def show(value, field: str = '') -> str:
    """A value as the audit trail writes it."""
    if field == 'ttl' and value in (None, ''):
        return 'zone default'
    if value is None or value == '':
        return '(blank)'
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if hasattr(value, 'all') and callable(value.all):        # manager / queryset
        value = list(value.all())
    if isinstance(value, (list, tuple, set)):
        return ', '.join(sorted(str(v) for v in value)) or '(none)'
    return str(value)


def _label(model, field: str) -> str:
    if field == 'ttl':
        return 'TTL'
    try:
        return str(model._meta.get_field(field).verbose_name)
    except Exception:
        return field.replace('_', ' ')


def snapshot(obj) -> dict:
    """{field: value as shown} for the audited fields of obj, read now."""
    state = {}
    for field in _fields_for(obj):
        value = getattr(obj, field, None)
        if field == 'nameservers' and obj.pk is not None:
            value = [ns.name for ns in obj.nameservers.all()]
        elif field == 'zone':
            value = getattr(value, 'name', value)
        state[field] = show(value, field)
    return state


def describe_changes(model, pairs) -> str:
    """'label: old → new; …' for (field, old, new) triples that differ.
    Sensitive fields only say that they changed."""
    parts = []
    for field, old, new in pairs:
        if _is_sensitive(field):
            part = 'password changed' if 'password' in field.lower() \
                else f'{_label(model, field)} changed'
        elif old != new:
            part = f'{_label(model, field)}: {old} → {new}'
        else:
            continue
        if part not in parts:
            parts.append(part)
    return '; '.join(parts)


def diff(obj, before: dict) -> str:
    after = snapshot(obj)
    return describe_changes(type(obj), [(f, before.get(f), after[f]) for f in after])


def form_changes(form) -> str:
    """Old → new for the model fields a bound, valid ModelForm changed."""
    model = getattr(getattr(form, '_meta', None), 'model', None)
    model_fields = set(getattr(form._meta, 'fields', None) or ()) if model else set()
    pairs = []
    for field in form.changed_data:
        if model is not None and model_fields and field not in model_fields \
                and not _is_sensitive(field):
            continue    # a form-only option (e.g. "create PTR"), not a value
        old = form.initial.get(field)
        new = form.cleaned_data.get(field)
        queryset = getattr(form.fields.get(field), 'queryset', None)
        if hasattr(new, 'all') and callable(new.all):            # many-to-many
            old = [o if hasattr(o, '_meta') else queryset.filter(pk=o).first() or o
                   for o in (old or [])] if queryset is not None else (old or [])
            old, new = [str(v) for v in old], [str(v) for v in new.all()]
        elif queryset is not None and old is not None and not hasattr(old, '_meta'):
            old = queryset.filter(pk=old).first() or old          # a foreign key's pk
        pairs.append((field, show(old, field), show(new, field)))
    return describe_changes(model, pairs)


def record_label(record) -> str:
    return f'{record.record_type} "{record.name}"'


def _record_value(record) -> str:
    extra = []
    if record.priority is not None:
        extra.append(f'priority {record.priority}')
    if record.ttl is not None:
        extra.append(f'TTL {record.ttl}')
    if not record.is_active:
        extra.append('inactive')
    return record.value + (f' ({", ".join(extra)})' if extra else '')


def _role(user) -> str:
    return 'superuser' if user.is_superuser else 'staff' if user.is_staff else 'user'


def created(obj) -> str:
    if isinstance(obj, Record):
        return f'Added {record_label(obj)} to {obj.zone.name}: {_record_value(obj)}'
    if isinstance(obj, Zone):
        ns = show([n.name for n in obj.nameservers.all()]) if obj.pk else '(none)'
        return f'Created zone {obj.name} (nameservers: {ns})'
    if isinstance(obj, NameServer):
        return f'Created nameserver {obj.name} ({obj.address})'
    if _fields_for(obj) is _USER_FIELDS:
        return f'Created user {obj.username} (role: {_role(obj)})'
    return f'Created {obj._meta.verbose_name} "{obj}"'


def updated(obj, changes: str) -> str:
    """changes: from diff() or form_changes()."""
    if isinstance(obj, Record):
        head = f'Updated {record_label(obj)} in {obj.zone.name}'
    elif isinstance(obj, Zone):
        head = f'Updated zone {obj.name}'
    elif isinstance(obj, NameServer):
        head = f'Updated nameserver {obj.name}'
    elif _fields_for(obj) is _USER_FIELDS:
        head = f'Updated user {obj.username}'
    else:
        head = f'Updated {obj._meta.verbose_name} "{obj}"'
    return f'{head}: {changes}' if changes else f'{head} (no changes)'


def deleted(obj) -> str:
    """Call before the object is deleted."""
    if isinstance(obj, Record):
        return f'Deleted {record_label(obj)} from {obj.zone.name} (was {_record_value(obj)})'
    if isinstance(obj, Zone):
        count = obj.records.count()
        return f'Deleted zone {obj.name} with {count} record{"" if count == 1 else "s"}'
    if isinstance(obj, NameServer):
        return f'Deleted nameserver {obj.name} ({obj.address})'
    if _fields_for(obj) is _USER_FIELDS:
        return f'Deleted user {obj.username}'
    return f'Deleted {obj._meta.verbose_name} "{obj}"'


# ── Sending committed entries to the log / syslog ────────────────

def _printable(text: str) -> str:
    """Escape control and other non-printing characters (e.g. a typed
    username with terminal escapes), so a log line can't be faked or garble
    a log viewer. Line breaks were already turned into ' | '."""
    if text.isprintable():
        return text
    return ''.join(c if c.isprintable() else f'\\x{ord(c):02x}' if ord(c) < 0x100
                   else f'\\u{ord(c):04x}' for c in text)


def _kv(value: str) -> str:
    if value and not any(c in value for c in ' "=\\'):
        return value
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def format_line(entry: AuditLog, fmt: str | None = None) -> str:
    """One line for an audit entry: key=value (default) or JSON."""
    fmt = (fmt or getattr(settings, 'AUDIT_LOG_FORMAT', 'kv')).lower()
    if entry.user_id is not None:
        user = entry.user.username
    else:
        user = 'system' if entry.action == AuditLog.Action.SYNC else '-'
    detail = _printable(' | '.join(line.strip() for line in entry.detail.splitlines()
                                   if line.strip()))
    if len(detail) > MAX_LINE_DETAIL:
        detail = detail[:MAX_LINE_DETAIL] + '… (truncated; full text in the audit log)'
    fields = {
        'time':   entry.created_at.isoformat(timespec='seconds') if entry.created_at else '',
        'action': entry.action,
        'user':   _printable(user),
        'ip':     entry.ip_address or '-',
        'entity': entry.entity_type,
        'id':     '-' if entry.entity_id is None else str(entry.entity_id),
        'detail': detail,
    }
    if fmt == 'json':
        data = dict(fields, ip=entry.ip_address, id=entry.entity_id,
                    audit_id=entry.pk, app='bindmanager')
        return json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    return f'audit_id={entry.pk} ' + ' '.join(f'{k}={_kv(v)}' for k, v in fields.items())


def _send(entry):
    try:
        log.info('%s', format_line(entry))
    except Exception:   # the entry is saved; never fail the request over its log line
        logging.getLogger(__name__).exception('could not log audit entry %s', entry.pk)


def _on_audit_saved(sender, instance, created, **kwargs):
    if created and log.isEnabledFor(logging.INFO):
        transaction.on_commit(lambda: _send(instance))


# ── Django admin: audit its adds, changes and deletes ────────────

def _patch_admin():
    """Audit every add, change and delete made in /admin/, for every model.

    The admin records these in its own LogEntry table (deletions with a bulk
    insert, which sends no signals), so hook the ModelAdmin methods that do
    the recording instead. construct_change_message() runs after the object
    and its inlines are saved and gets the forms, which hold the old values.
    """
    from django.contrib.admin import ModelAdmin

    if getattr(ModelAdmin, '_bindmanager_audit', False):
        return
    ModelAdmin._bindmanager_audit = True

    original_message = ModelAdmin.construct_change_message
    original_add = ModelAdmin.log_addition
    original_change = ModelAdmin.log_change
    original_deletions = ModelAdmin.log_deletions

    def construct_change_message(self, request, form, formsets, add=False):
        request._audit_admin_forms = (form, formsets or [])
        return original_message(self, request, form, formsets, add)

    def _inline_changes(request):
        """Audit lines for objects added, changed or deleted in inlines."""
        lines = []
        _, formsets = getattr(request, '_audit_admin_forms', (None, []))
        for formset in formsets:
            new = getattr(formset, 'new_objects', [])
            gone = getattr(formset, 'deleted_objects', [])
            for obj in new:
                lines.append((AuditLog.Action.CREATE, obj, obj.pk, created(obj)))
            for inline_form in formset.forms:
                obj = inline_form.instance
                if any(obj is o for o in gone):
                    # Deleting cleared obj.pk; the submitted form still has it.
                    try:
                        pk = inline_form[obj._meta.pk.name].value()
                        pk = getattr(pk, 'pk', pk)
                    except KeyError:
                        pk = None
                    desc = (f'Deleted {record_label(obj)} from {obj.zone.name} '
                            f'(was {_record_value(obj)})' if isinstance(obj, Record)
                            else f'Deleted {obj._meta.verbose_name} "{obj}"')
                    lines.append((AuditLog.Action.DELETE, obj, pk, desc))
                elif obj.pk is not None and not any(obj is o for o in new) \
                        and inline_form.has_changed() and hasattr(inline_form, 'cleaned_data'):
                    lines.append((AuditLog.Action.UPDATE, obj, obj.pk,
                                  updated(obj, form_changes(inline_form))))
        return lines

    def _write_admin(request, action, obj, detail, pk=None):
        write(action, obj._meta.model_name, obj.pk if pk is None else pk,
              f'[admin] {detail}', request=request)

    def log_addition(self, request, obj, message):
        entry = original_add(self, request, obj, message)
        _write_admin(request, AuditLog.Action.CREATE, obj, created(obj))
        for action, inline_obj, pk, detail in _inline_changes(request):
            _write_admin(request, action, inline_obj, detail, pk)
        return entry

    def log_change(self, request, obj, message):
        entry = original_change(self, request, obj, message)
        form, _ = getattr(request, '_audit_admin_forms', (None, []))
        changes = form_changes(form) if form is not None and hasattr(form, 'cleaned_data') else ''
        inline = _inline_changes(request)
        if changes or not inline:
            _write_admin(request, AuditLog.Action.UPDATE, obj, updated(obj, changes))
        for action, inline_obj, pk, detail in inline:
            _write_admin(request, action, inline_obj, detail, pk)
        return entry

    def log_deletions(self, request, queryset):
        # Called before the objects are deleted; the delete runs in the same
        # transaction, so these are only sent if it commits.
        for obj in queryset:
            _write_admin(request, AuditLog.Action.DELETE, obj, deleted(obj))
        return original_deletions(self, request, queryset)

    ModelAdmin.construct_change_message = construct_change_message
    ModelAdmin.log_addition = log_addition
    ModelAdmin.log_change = log_change
    ModelAdmin.log_deletions = log_deletions


def connect():
    """Called once from DnsManagerConfig.ready()."""
    post_save.connect(_on_audit_saved, sender=AuditLog,
                      dispatch_uid='bindmanager_audit_to_log')
    _patch_admin()
