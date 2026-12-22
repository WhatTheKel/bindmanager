from django.contrib import admin
from django.db import transaction
from .models import NameServer, Zone, Record, AuditLog
from . import audit


class DeleteEachMixin:
    """Bulk "Delete selected" calls each object's own delete(), which queues
    the affected zones for sync; the default queryset.delete() skips it."""
    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            for obj in queryset:
                obj.delete()


@admin.register(NameServer)
class NameServerAdmin(DeleteEachMixin, admin.ModelAdmin):
    list_display = ('name', 'address', 'is_active', 'updated_at')
    list_filter = ('is_active',)
    readonly_fields = ('api_key',)
    actions = ['regenerate_api_key']

    @admin.action(description='Regenerate API key (invalidates the old one)')
    def regenerate_api_key(self, request, queryset):
        for ns in queryset:
            ns.regenerate_api_key()
            audit.write(AuditLog.Action.UPDATE, 'nameserver', ns.pk,
                        f'[admin] Regenerated the API key for nameserver {ns.name}',
                        request=request)


class RecordInline(admin.TabularInline):
    model = Record
    extra = 0
    fields = ('name', 'record_type', 'ttl', 'priority', 'value', 'is_active')


@admin.register(Zone)
class ZoneAdmin(admin.ModelAdmin):
    list_display = ('name', 'zone_type', 'ip_version', 'is_dirty', 'serial', 'updated_at')
    list_filter = ('zone_type', 'ip_version', 'is_dirty', 'ns_from_records')
    search_fields = ('name',)
    # Owned by the sync; "Mark selected zones as dirty" queues a re-sync.
    readonly_fields = Zone.SYNC_FIELDS
    inlines = [RecordInline]
    actions = ['mark_dirty']

    @admin.action(description='Mark selected zones as dirty (queue for sync)')
    def mark_dirty(self, request, queryset):
        queryset.update(is_dirty=True)
        for pk, name in queryset.values_list('pk', 'name'):
            audit.write(AuditLog.Action.UPDATE, 'zone', pk,
                        f'[admin] Marked zone {name} for re-sync', request=request)


@admin.register(Record)
class RecordAdmin(DeleteEachMixin, admin.ModelAdmin):
    list_display = ('zone', 'name', 'record_type', 'ttl', 'value', 'is_active')
    list_filter = ('record_type', 'is_active')
    search_fields = ('name', 'value', 'zone__name')


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'username', 'ip_address', 'action', 'entity_type', 'entity_id')
    list_filter = ('action', 'entity_type')
    readonly_fields = ('created_at', 'user', 'username', 'ip_address', 'action', 'entity_type',
                       'entity_id', 'detail')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
