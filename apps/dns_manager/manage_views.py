import functools
from django.conf import settings
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.views import redirect_to_login
from django.contrib.auth.models import User
from django.contrib import messages
from django.db import transaction
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.urls import reverse
from django.views.decorators.http import require_POST

from .models import Zone, Record, NameServer, AuditLog
from .forms import ZoneForm, RecordForm, NameServerForm, UserCreateForm, UserEditForm
from .ptr import (
    remove_ptr, remove_zone_ptrs, rename_ptrs, snapshot, sync_ptr, zone_ptr_targets,
)
from . import audit


def staff_required(view_func):
    @functools.wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not request.user.is_staff:
            messages.error(request, 'Staff access is required to use the management panel.')
            return redirect('dns_manager:zone_list')
        return view_func(request, *args, **kwargs)
    return wrapped


def superuser_required(view_func):
    @functools.wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not request.user.is_superuser:
            messages.error(request, 'Superuser access is required.')
            return redirect('dns_manager:manage_dashboard')
        return view_func(request, *args, **kwargs)
    return wrapped


def _audit(request, action, entity_type, entity_id, detail):
    audit.write(action, entity_type, entity_id, detail, request=request)


# ── Dashboard ────────────────────────────────────────────────────

def _agents_needing_attention(nameservers) -> int:
    return sum(1 for ns in nameservers
               if ns.is_active and (ns.agent_status != 'current' or ns.agent_is_stale))


def _zones_behind() -> list[tuple[Zone, list[str]]]:
    """(zone, names of the nameservers behind) for every zone a nameserver
    isn't serving at the published serial when it should be."""
    result = []
    for zone in Zone.objects.filter(published_serial__isnull=False) \
            .prefetch_related('nameservers').order_by('name'):
        behind = [ns.name for ns, state, _ in zone.serving_status() if state == 'behind']
        if behind:
            result.append((zone, behind))
    return result


def dashboard(request):
    # Every sign-in (password or SSO) lands here by default, so send people
    # without staff access on to the zone list instead of showing an error.
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not request.user.is_staff:
        return redirect('dns_manager:zone_list')
    zone_stats = Zone.objects.aggregate(
        zone_count=Count('id'),
        dirty_count=Count('id', filter=Q(is_dirty=True)),
    )
    return render(request, 'dashboard.html', {
        'zone_count':   zone_stats['zone_count'],
        'record_count': Record.objects.count(),
        'ns_count':     NameServer.objects.count(),
        'dirty_count':  zone_stats['dirty_count'],
        'recent_logs':  AuditLog.objects.order_by('-created_at')[:8],
        'dirty_zones':  Zone.objects.filter(is_dirty=True).order_by('name')[:5],
        'agents_need_attention': _agents_needing_attention(NameServer.objects.all()),
        'behind_zones': _zones_behind(),
    })


# ── Zones ────────────────────────────────────────────────────────

@staff_required
def zone_list(request):
    qs = Zone.objects.annotate(
        record_count=Count('records', distinct=True),
        ns_count=Count('nameservers', distinct=True),
    ).order_by('zone_type', 'name')   # forward < reverse alphabetically
    q  = request.GET.get('q', '').strip()
    zt = request.GET.get('zt', '').strip()
    if q:
        qs = qs.filter(name__icontains=q)
    if zt in ('forward', 'reverse'):
        qs = qs.filter(zone_type=zt)
    paginator = Paginator(qs, 50)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'manage/zone_list.html', {'page_obj': page_obj, 'q': q, 'zt': zt})


@staff_required
def zone_add(request):
    form = ZoneForm(request.POST or None)
    if form.is_valid():
        zone = form.save(commit=False)
        zone.created_by = request.user
        zone.save()
        form.save_m2m()
        _audit(request, AuditLog.Action.CREATE, 'zone', zone.pk, audit.created(zone))
        messages.success(request, f'Zone "{zone.name}" created.')
        return redirect('dns_manager:manage_zone_detail', pk=zone.pk)
    return render(request, 'manage/zone_form.html', {'form': form, 'title': 'Add Zone'})


@staff_required
def zone_detail(request, pk):
    zone = get_object_or_404(Zone.objects.prefetch_related('nameservers'), pk=pk)
    rs = request.GET.get('rs', '').strip()   # record search
    rt = request.GET.get('rt', '').strip()   # record type filter
    records_qs = zone.records.order_by('record_type', 'name')
    if rs:
        records_qs = records_qs.filter(Q(name__icontains=rs) | Q(value__icontains=rs))
    if rt:
        records_qs = records_qs.filter(record_type=rt)
    record_types = zone.records.values_list('record_type', flat=True).distinct().order_by('record_type')
    paginator = Paginator(records_qs, 50)
    records_page = paginator.get_page(request.GET.get('rpage'))
    return render(request, 'manage/zone_detail.html', {
        'zone': zone,
        'serving_status': zone.serving_status(),
        'records_page': records_page,
        'record_count': paginator.count,
        'rs': rs,
        'rt': rt,
        'record_types': record_types,
    })


@staff_required
def zone_edit(request, pk):
    zone = get_object_or_404(Zone, pk=pk)
    old_name = zone.name   # read now: validating the form renames the instance
    before = audit.snapshot(zone)
    form = ZoneForm(request.POST or None, instance=zone)
    if form.is_valid():
        with transaction.atomic():
            form.save()
            _audit(request, AuditLog.Action.UPDATE, 'zone', zone.pk,
                   audit.updated(zone, audit.diff(zone, before)))
            messages.success(request, f'Zone "{zone.name}" updated.')
            _report_ptr(request, rename_ptrs(old_name, zone.name),
                        f'zone {old_name} renamed to {zone.name}')
        return redirect('dns_manager:manage_zone_detail', pk=zone.pk)
    return render(request, 'manage/zone_form.html', {
        'form': form, 'zone': zone, 'title': f'Edit — {zone.name}',
    })


@staff_required
def zone_delete(request, pk):
    zone = get_object_or_404(Zone, pk=pk)
    if request.method == 'POST':
        name = zone.name
        detail = audit.deleted(zone)
        with transaction.atomic():
            targets = zone_ptr_targets(zone)
            zone.delete()
            _audit(request, AuditLog.Action.DELETE, 'zone', pk, detail)
            removed = remove_zone_ptrs(name, targets)
            for change in removed:
                _audit(request, AuditLog.Action.DELETE, 'record', change.entity_id, change.message)
        # One message: a zone can have hundreds of hosts
        ptrs = f' {len(removed)} PTR record{"" if len(removed) == 1 else "s"} removed.' if removed else ''
        messages.success(request, f'Zone "{name}" deleted.{ptrs}')
        return redirect('dns_manager:manage_zone_list')
    return render(request, 'manage/confirm_delete.html', {
        'object_type': 'Zone',
        'object_name': zone.name,
        'back_url':    reverse('dns_manager:manage_zone_detail', args=[zone.pk]),
    })


# ── Records ──────────────────────────────────────────────────────

_PTR_AUDIT = {
    'create': AuditLog.Action.CREATE,
    'update': AuditLog.Action.UPDATE,
    'delete': AuditLog.Action.DELETE,
}


def _sync_ptr(request, record, old=None):
    """Run sync_ptr() for a saved A/AAAA record; audit and report each change."""
    _report_ptr(request, sync_ptr(record, user=request.user, old=old),
                f'{record.record_type} "{record.name}" in {record.zone.name}')


def _report_ptr(request, changes, source):
    """Audit and show PTR changes made on behalf of `source`."""
    for change in changes:
        if change.action in _PTR_AUDIT:
            _audit(request, _PTR_AUDIT[change.action], change.entity_type, change.entity_id,
                   f'{change.message} (from {source})')
            messages.success(request, change.message)
        elif change.action == 'warning':
            messages.warning(request, change.message)
        else:
            messages.info(request, change.message)


@staff_required
def record_add(request, zone_pk):
    zone = get_object_or_404(Zone, pk=zone_pk)
    # Zone set up front so Record.clean() can check for conflicting records.
    # Default to A, the usual case, so its PTR option shows straight away.
    form = RecordForm(request.POST or None, instance=Record(zone=zone),
                      initial={'record_type': Record.RecordType.A})
    if form.is_valid():
        with transaction.atomic():   # the record and its PTR/reverse zone together
            record = form.save(commit=False)
            record.zone = zone
            record.created_by = request.user
            record.save()
            _audit(request, AuditLog.Action.CREATE, 'record', record.pk, audit.created(record))
            messages.success(request, f'{record.record_type} record added.')
            if form.cleaned_data.get('sync_ptr'):
                _sync_ptr(request, record)
        return redirect('dns_manager:manage_zone_detail', pk=zone.pk)
    return render(request, 'manage/record_form.html', {
        'form': form, 'zone': zone, 'title': 'Add Record',
    })


@staff_required
def record_edit(request, zone_pk, pk):
    zone = get_object_or_404(Zone, pk=zone_pk)
    record = get_object_or_404(Record, pk=pk, zone=zone)
    before = snapshot(record)   # the form rewrites the instance while validating
    audit_before = audit.snapshot(record)
    form = RecordForm(request.POST or None, instance=record)
    if form.is_valid():
        with transaction.atomic():
            form.save()
            _audit(request, AuditLog.Action.UPDATE, 'record', record.pk,
                   audit.updated(record, audit.diff(record, audit_before)))
            messages.success(request, 'Record updated.')
            if form.cleaned_data.get('sync_ptr'):
                _sync_ptr(request, record, old=before)
        return redirect('dns_manager:manage_zone_detail', pk=zone.pk)
    return render(request, 'manage/record_form.html', {
        'form': form, 'zone': zone, 'record': record, 'title': 'Edit Record',
    })


@staff_required
def record_delete(request, zone_pk, pk):
    zone = get_object_or_404(Zone, pk=zone_pk)
    record = get_object_or_404(Record, pk=pk, zone=zone)
    if request.method == 'POST':
        label = f'{record.record_type} "{record.name}"'
        before = snapshot(record)
        detail = audit.deleted(record)
        with transaction.atomic():
            record.delete()
            _audit(request, AuditLog.Action.DELETE, 'record', pk, detail)
            messages.success(request, 'Record deleted.')
            _report_ptr(request, remove_ptr(before, pk), f'{label} deleted from {zone.name}')
        return redirect('dns_manager:manage_zone_detail', pk=zone.pk)
    return render(request, 'manage/confirm_delete.html', {
        'object_type': 'Record',
        'object_name': f'{record.record_type} — {record.name} — {record.value[:60]}',
        'back_url':    reverse('dns_manager:manage_zone_detail', args=[zone.pk]),
    })


# ── NameServers ──────────────────────────────────────────────────

@staff_required
def nameserver_list(request):
    nameservers = list(NameServer.objects.prefetch_related('zones').order_by('name'))
    needs_attention = _agents_needing_attention(nameservers)
    # A new or regenerated key is shown in full once, on the next page view;
    # otherwise only its last characters are in the page.
    new_key = request.session.pop(_NEW_KEY_SESSION, None)
    return render(request, 'manage/nameserver_list.html', {
        'nameservers': nameservers,
        'new_key': new_key,
        'latest_agent_version': settings.LATEST_AGENT_VERSION,
        'stale_minutes': settings.AGENT_STALE_AFTER_MINUTES,
        'agents_need_attention': needs_attention,
    })


_NEW_KEY_SESSION = 'nameserver_new_api_key'


def _show_key_once(request, ns):
    request.session[_NEW_KEY_SESSION] = {'pk': ns.pk, 'key': ns.api_key}


@staff_required
def nameserver_add(request):
    form = NameServerForm(request.POST or None)
    if form.is_valid():
        ns = form.save()
        _audit(request, AuditLog.Action.CREATE, 'nameserver', ns.pk, audit.created(ns))
        messages.success(request, f'Nameserver "{ns.name}" added. Copy its API key now: '
                                  f'it is only shown once.')
        _show_key_once(request, ns)
        return redirect('dns_manager:manage_nameserver_list')
    return render(request, 'manage/nameserver_form.html', {
        'form': form, 'title': 'Add Nameserver',
    })


@staff_required
def nameserver_edit(request, pk):
    ns = get_object_or_404(NameServer, pk=pk)
    before = audit.snapshot(ns)
    form = NameServerForm(request.POST or None, instance=ns)
    if form.is_valid():
        form.save()   # a rename re-syncs its zones (NameServer.save)
        _audit(request, AuditLog.Action.UPDATE, 'nameserver', ns.pk,
               audit.updated(ns, audit.diff(ns, before)))
        messages.success(request, f'Nameserver "{ns.name}" updated.')
        return redirect('dns_manager:manage_nameserver_list')
    return render(request, 'manage/nameserver_form.html', {
        'form': form, 'ns': ns, 'title': f'Edit — {ns.name}',
    })


@staff_required
@require_POST
def nameserver_regenerate_key(request, pk):
    ns = get_object_or_404(NameServer, pk=pk)
    ns.regenerate_api_key()
    _audit(request, AuditLog.Action.UPDATE, 'nameserver', ns.pk,
           f'Regenerated the API key for nameserver {ns.name}')
    messages.success(request, f'New API key for "{ns.name}". The old key no longer works: '
                              f'put this one in the agent\'s config.ini now (it is only shown once).')
    _show_key_once(request, ns)
    return redirect('dns_manager:manage_nameserver_list')


@staff_required
def nameserver_delete(request, pk):
    ns = get_object_or_404(NameServer, pk=pk)
    if request.method == 'POST':
        name = ns.name
        detail = audit.deleted(ns)
        ns.delete()   # re-syncs its zones (NameServer.delete)
        _audit(request, AuditLog.Action.DELETE, 'nameserver', pk, detail)
        messages.success(request, f'Nameserver "{name}" deleted.')
        return redirect('dns_manager:manage_nameserver_list')
    return render(request, 'manage/confirm_delete.html', {
        'object_type': 'Nameserver',
        'object_name': ns.name,
        'back_url':    reverse('dns_manager:manage_nameserver_list'),
    })


# ── Audit Log ────────────────────────────────────────────────────

@staff_required
def audit_log(request):
    qs = AuditLog.objects.order_by('-created_at')
    paginator = Paginator(qs, 50)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'manage/audit_log.html', {'page_obj': page_obj})


# ── Users ────────────────────────────────────────────────────────

@superuser_required
def user_list(request):
    qs = User.objects.prefetch_related('social_auth').order_by('username')
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(
            Q(username__icontains=q) | Q(email__icontains=q) |
            Q(first_name__icontains=q) | Q(last_name__icontains=q)
        )
    paginator = Paginator(qs, 50)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'manage/user_list.html', {'page_obj': page_obj, 'q': q})


@superuser_required
def user_add(request):
    form = UserCreateForm(request.POST or None)
    if form.is_valid():
        user = form.save()
        _audit(request, AuditLog.Action.CREATE, 'user', user.pk, audit.created(user))
        messages.success(request, f'User "{user.username}" created.')
        return redirect('dns_manager:manage_user_list')
    return render(request, 'manage/user_form.html', {'form': form, 'title': 'Add User', 'is_create': True})


@superuser_required
def user_edit(request, pk):
    user = get_object_or_404(User, pk=pk)
    social_auths = list(user.social_auth.all())
    is_sso = bool(social_auths)
    before = audit.snapshot(user)
    form = UserEditForm(request.POST or None, instance=user, sso=is_sso)
    if form.is_valid():
        form.save()
        _audit(request, AuditLog.Action.UPDATE, 'user', user.pk,
               audit.updated(user, audit.diff(user, before)))
        messages.success(request, f'User "{user.username}" updated.')
        return redirect('dns_manager:manage_user_list')
    return render(request, 'manage/user_form.html', {
        'form': form,
        'user_obj': user,
        'social_auths': social_auths,
        'title': f'Edit — {user.username}',
    })


@superuser_required
def user_delete(request, pk):
    user = get_object_or_404(User, pk=pk)
    if user == request.user:
        messages.error(request, 'You cannot delete your own account.')
        return redirect('dns_manager:manage_user_list')
    if user.is_superuser:
        messages.error(request, 'Superuser accounts cannot be deleted here.')
        return redirect('dns_manager:manage_user_list')
    if request.method == 'POST':
        username = user.username
        user.delete()
        _audit(request, AuditLog.Action.DELETE, 'user', pk, f'Deleted user {username}')
        messages.success(request, f'User "{username}" deleted.')
        return redirect('dns_manager:manage_user_list')
    return render(request, 'manage/confirm_delete.html', {
        'object_type': 'User',
        'object_name': user.username,
        'back_url':    reverse('dns_manager:manage_user_list'),
    })
