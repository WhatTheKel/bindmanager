import logging
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .health import agents_had_time, alert_silent_agents, sync_ran
from .models import Zone, AuditLog
from .zone_engine.generator import build_zone
from .zone_engine.writer import atomic_write, central_zone_names, reload_zone, remove_zone

log = logging.getLogger(__name__)

# How long a sync may hold a zone before another may take over (a worker
# that died mid-sync must not block the zone forever). Syncs take seconds.
SYNC_LOCK_TTL = timedelta(minutes=5)


@shared_task
def sync_dirty_zones():
    """Dispatch one sync_zone task per dirty zone (runs every minute via beat).

    A failed sync is simply retried by the next run while the zone stays
    dirty; zones already being synced are skipped. Also removes central zone
    files left behind by deleted or renamed zones, and reports agents that
    stopped checking in.
    """
    now = timezone.now()
    pks = list(
        Zone.objects.filter(is_dirty=True)
        .filter(Q(sync_lock_until__isnull=True) | Q(sync_lock_until__lt=now))
        .values_list('pk', flat=True)
    )
    for pk in pks:
        sync_zone.delay(pk)
    cleanup_removed_zones()
    try:
        alert_silent_agents(new=agents_had_time())
    except Exception:
        log.exception('could not check for silent agents')
    sync_ran()


def cleanup_removed_zones():
    known = set(Zone.objects.values_list('name', flat=True))
    for name in sorted(central_zone_names() - known):
        try:
            remove_zone(name)
            log.info('removed central zone %s (no longer in the database)', name)
        except Exception:
            log.exception('could not remove central zone %s', name)


def _log_sync(zone_pk: int, detail: str) -> None:
    """Audit a sync result, but record a repeated identical failure only once.

    A zone that keeps failing is retried every minute; without this each
    attempt would add an entry and bury real activity in the audit log.
    """
    last = (AuditLog.objects.filter(action=AuditLog.Action.SYNC, entity_type='zone',
                                    entity_id=zone_pk)
            .order_by('-created_at', '-id').values_list('detail', flat=True).first())
    if detail.startswith('Sync failed') and detail == last:
        return
    AuditLog.objects.create(action=AuditLog.Action.SYNC, entity_type='zone',
                            entity_id=zone_pk, detail=detail)


@shared_task
def sync_zone(zone_pk: int):
    """Validate, write and load one zone, then publish it for the agents.

    Returns the audit message ("Synced zone …" / "Sync failed for …"), or
    None if the zone is gone or another sync holds it.
    """
    now = timezone.now()
    # Take the zone's sync lock atomically; if another sync holds it, leave
    # the zone to that one (it stays dirty if it changed meanwhile).
    got_lock = Zone.objects.filter(pk=zone_pk).filter(
        Q(sync_lock_until__isnull=True) | Q(sync_lock_until__lt=now)
    ).update(sync_lock_until=now + SYNC_LOCK_TTL)
    if not got_lock:
        return None

    try:
        zone = Zone.objects.prefetch_related('records', 'nameservers').get(pk=zone_pk)
        try:
            content, new_serial = build_zone(zone)
            atomic_write(zone.name, content)
            reload_zone(zone.name, new_serial)
        except Exception as exc:
            log.warning('sync of %s failed: %s', zone.name, exc)
            detail = f'Sync failed for {zone.name}: {exc}'
            _log_sync(zone_pk, detail)
            return detail

        published = dict(serial=new_serial, published_content=content,
                         published_serial=new_serial, published_at=timezone.now())
        # Only clear is_dirty if nothing changed since we read the zone:
        # every change bumps updated_at, so an edit made mid-sync (not in
        # `content`) leaves the zone dirty and it syncs again next round.
        with transaction.atomic():
            # A renamed zone may still be published under this name
            Zone.objects.filter(published_name=zone.name).exclude(pk=zone_pk).update(
                published_name='', published_content='', published_serial=None)
            unchanged = Zone.objects.filter(pk=zone_pk, updated_at=zone.updated_at)
            if not unchanged.update(is_dirty=False, published_name='', **published):
                current = Zone.objects.select_for_update().filter(pk=zone_pk)
                renamed = current.values_list('name', flat=True).first() != zone.name
                current.update(published_name=zone.name if renamed else '', **published)
        detail = f'Synced zone {zone.name} serial={new_serial}'
        _log_sync(zone_pk, detail)
        return detail
    except Zone.DoesNotExist:
        return None
    finally:
        Zone.objects.filter(pk=zone_pk).update(sync_lock_until=None)
        sync_ran()
