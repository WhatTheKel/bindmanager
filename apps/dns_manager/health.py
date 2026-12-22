"""/healthz/ for monitoring systems, and alerts for silent agents."""
import logging

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.utils import timezone

from . import audit
from .models import AuditLog, NameServer

log = logging.getLogger(__name__)

_SYNC_KEY = 'sync-last-run'
_CHECK_KEY = 'agents-last-check'
_SINCE_KEY = 'agents-checked-since'


def sync_ran() -> None:
    """Called after every scheduled run and every synced zone (a long queue of
    zones holds up the scheduled runs, but is no fault). Never raises."""
    try:
        cache.set(_SYNC_KEY, timezone.now().timestamp(), None)
    except Exception as exc:
        log.warning('could not note the sync run: %s', exc)


def agents_had_time() -> bool:
    """Whether the app has been up long enough to call an agent silent. While
    it is down no agent can check in, so right after a longer outage they would
    all look silent. Call once per scheduled run."""
    now = timezone.now().timestamp()
    limit = settings.AGENT_STALE_AFTER_MINUTES * 60
    last, since = cache.get(_CHECK_KEY), cache.get(_SINCE_KEY)
    if last is None or since is None or now - last > limit / 2:
        since = now
        cache.set(_SINCE_KEY, since, None)
    cache.set(_CHECK_KEY, now, None)
    return now - since >= limit


def _database() -> bool:
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
    return True


def _cache() -> bool:
    cache.set('healthz', 1, 10)
    return cache.get('healthz') == 1


def _sync() -> bool:
    last = cache.get(_SYNC_KEY)
    limit = settings.SYNC_STALE_AFTER_MINUTES * 60
    return last is not None and timezone.now().timestamp() - last < limit


def _agents() -> bool:
    return not any(ns.agent_is_stale for ns in NameServer.objects.filter(is_active=True))


def healthz(request, agents=False):
    """200 when every check passes, else 503. Silent agents only count at
    /healthz/agents/, since the app itself is fine. Needs no sign-in, so it
    names no nameservers and gives no reasons (those go to the log)."""
    checks = {}
    for name, check in (('database', _database), ('cache', _cache), ('sync', _sync),
                        ('agents', _agents)):
        try:
            checks[name] = check()
        except Exception as exc:
            log.warning('health check %s failed: %s', name, exc)
            checks[name] = False
    healthy = all(ok for name, ok in checks.items() if agents or name != 'agents')
    response = JsonResponse({
        'status': 'ok' if healthy else 'error',
        'checks': {name: 'ok' if ok else 'error' for name, ok in checks.items()},
    }, status=200 if healthy else 503)
    response['Cache-Control'] = 'no-store'
    return response


def alert_silent_agents(new=True) -> None:
    """Write one audit entry (so also a log / syslog line) when a nameserver's
    agent stops checking in, and one when it's back. With new=False only the
    latter."""
    for ns in NameServer.objects.filter(is_active=True, agent_last_seen__isnull=False):
        silent = ns.agent_is_stale
        if silent == ns.agent_alerted or (silent and not new):
            continue
        # Conditional, so two overlapping runs can't both report it
        if not NameServer.objects.filter(pk=ns.pk, agent_alerted=not silent) \
                .update(agent_alerted=silent):
            continue
        last_seen = f'{ns.agent_last_seen:%Y-%m-%d %H:%M} UTC'
        audit.write(AuditLog.Action.ALERT, 'nameserver', ns.pk,
                    f'Agent on {ns.name} has stopped checking in (last seen {last_seen}). '
                    f'Changes no longer reach this nameserver.' if silent else
                    f'Agent on {ns.name} is checking in again.')
