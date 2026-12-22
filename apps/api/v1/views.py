from django.contrib.auth.decorators import login_required
from django.contrib.auth.decorators import user_passes_test
from django.shortcuts import render
from rest_framework import viewsets, permissions, filters, mixins
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from django.db import transaction
from django.db.models import Count, Q

from apps.dns_manager.models import Zone, Record, NameServer, AuditLog
from apps.dns_manager.ptr import (
    remove_ptr, remove_zone_ptrs, rename_ptrs, snapshot, zone_ptr_targets,
)
from apps.dns_manager import audit
from .serializers import (
    ZoneListSerializer, ZoneDetailSerializer,
    RecordSerializer, NameServerSerializer, AuditLogSerializer,
)


@user_passes_test(lambda u: u.is_superuser)
def api_docs(request):
    return render(request, 'api/docs.html', {
        'base_url': request.build_absolute_uri('/api/'),
    })


class IsStaffOrReadOnly(permissions.BasePermission):
    """Authenticated users can read; only staff can write."""
    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return request.user.is_staff


class AuditMixin:
    """
    Mixin that writes an AuditLog entry for every create / update / destroy
    performed through the API, with old -> new values for updates. Set
    audit_entity_type on the viewset.
    """
    audit_entity_type = ''

    def _write_log(self, action, entity_id, detail):
        audit.write(action, self.audit_entity_type, entity_id, f'[API] {detail}',
                    request=self.request)

    def perform_create(self, serializer):
        model = serializer.Meta.model
        field_names = {f.name for f in model._meta.get_fields()}
        kwargs = {'created_by': self.request.user} if 'created_by' in field_names else {}
        instance = serializer.save(**kwargs)
        self._write_log(AuditLog.Action.CREATE, instance.pk, audit.created(instance))

    def perform_update(self, serializer):
        # Read the old values from the database: validation may already have
        # changed the instance.
        model = type(serializer.instance)
        before = audit.snapshot(model.objects.get(pk=serializer.instance.pk))
        instance = serializer.save()
        self._write_log(AuditLog.Action.UPDATE, instance.pk,
                        audit.updated(instance, audit.diff(instance, before)))

    def perform_destroy(self, instance):
        detail = audit.deleted(instance)
        pk     = instance.pk
        instance.delete()
        self._write_log(AuditLog.Action.DELETE, pk, detail)


class ZoneViewSet(AuditMixin, viewsets.ModelViewSet):
    audit_entity_type  = 'zone'
    permission_classes = [IsStaffOrReadOnly]
    filter_backends    = [filters.SearchFilter, filters.OrderingFilter]
    search_fields      = ['name']
    ordering_fields    = ['name', 'zone_type', 'updated_at', 'serial']

    def get_queryset(self):
        qs = Zone.objects.order_by('zone_type', 'name')

        zone_type = self.request.query_params.get('zone_type')
        if zone_type in ('forward', 'reverse'):
            qs = qs.filter(zone_type=zone_type)

        is_dirty = self.request.query_params.get('is_dirty')
        if is_dirty in ('true', '1'):
            qs = qs.filter(is_dirty=True)
        elif is_dirty in ('false', '0'):
            qs = qs.filter(is_dirty=False)

        if self.action == 'list':
            return qs.annotate(
                record_count=Count('records', distinct=True),
                ns_count=Count('nameservers', distinct=True),
            )
        return qs.prefetch_related('records', 'nameservers')

    def get_serializer_class(self):
        if self.action == 'list':
            return ZoneListSerializer
        return ZoneDetailSerializer

    @transaction.atomic
    def perform_update(self, serializer):
        old_name = serializer.instance.name
        super().perform_update(serializer)
        for change in rename_ptrs(old_name, serializer.instance.name):
            audit.write(AuditLog.Action.UPDATE, change.entity_type, change.entity_id,
                        f'[API] {change.message}', request=self.request)

    @transaction.atomic
    def perform_destroy(self, instance):
        name, targets = instance.name, zone_ptr_targets(instance)
        super().perform_destroy(instance)
        for change in remove_zone_ptrs(name, targets):
            audit.write(AuditLog.Action.DELETE, change.entity_type, change.entity_id,
                        f'[API] {change.message}', request=self.request)

    @action(detail=True, methods=['get'], url_path='records')
    def zone_records(self, request, pk=None):
        """GET /api/v1/zones/<id>/records/ — records scoped to a single zone."""
        zone = self.get_object()
        qs   = zone.records.order_by('record_type', 'name')

        rt = request.query_params.get('record_type')
        if rt:
            qs = qs.filter(record_type=rt)

        search = request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(value__icontains=search))

        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(RecordSerializer(page, many=True).data)
        return Response(RecordSerializer(qs, many=True).data)


class RecordViewSet(AuditMixin, viewsets.ModelViewSet):
    audit_entity_type  = 'record'
    serializer_class   = RecordSerializer
    permission_classes = [IsStaffOrReadOnly]
    filter_backends    = [filters.SearchFilter, filters.OrderingFilter]
    search_fields      = ['name', 'value']
    ordering_fields    = ['name', 'record_type', 'zone__name', 'ttl']

    def get_queryset(self):
        qs = Record.objects.select_related('zone').order_by('zone__name', 'record_type', 'name')

        zone_id = self.request.query_params.get('zone')
        if zone_id:
            try:
                qs = qs.filter(zone_id=int(zone_id))
            except ValueError:
                raise ValidationError({'zone': ['Send the zone\'s numeric ID.']})

        rt = self.request.query_params.get('record_type')
        if rt:
            qs = qs.filter(record_type=rt)

        is_active = self.request.query_params.get('is_active')
        if is_active in ('true', '1'):
            qs = qs.filter(is_active=True)
        elif is_active in ('false', '0'):
            qs = qs.filter(is_active=False)

        return qs

    _PTR_AUDIT = {
        'create': AuditLog.Action.CREATE,
        'update': AuditLog.Action.UPDATE,
        'delete': AuditLog.Action.DELETE,
    }

    def _audit_ptr(self, serializer):
        self._audit_ptr_changes(serializer.ptr_changes)

    def _audit_ptr_changes(self, changes):
        for change in changes:
            if change.action in self._PTR_AUDIT:
                audit.write(self._PTR_AUDIT[change.action], change.entity_type,
                            change.entity_id, f'[API] {change.message}', request=self.request)

    # The record and its PTR record / reverse zone are saved together.
    @transaction.atomic
    def perform_create(self, serializer):
        super().perform_create(serializer)
        self._audit_ptr(serializer)

    @transaction.atomic
    def perform_update(self, serializer):
        super().perform_update(serializer)
        self._audit_ptr(serializer)

    @transaction.atomic
    def perform_destroy(self, instance):
        before, pk = snapshot(instance), instance.pk
        super().perform_destroy(instance)
        self._audit_ptr_changes(remove_ptr(before, pk))


class NameServerViewSet(AuditMixin, viewsets.ModelViewSet):
    audit_entity_type  = 'nameserver'
    queryset           = NameServer.objects.order_by('name')
    serializer_class   = NameServerSerializer
    permission_classes = [IsStaffOrReadOnly]
    filter_backends    = [filters.SearchFilter, filters.OrderingFilter]
    search_fields      = ['name', 'address']
    ordering_fields    = ['name', 'address', 'is_active']



class AuditLogViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Read-only audit log, for staff like the Manage page."""
    queryset           = AuditLog.objects.order_by('-created_at')
    serializer_class   = AuditLogSerializer
    permission_classes = [permissions.IsAdminUser]     # is_staff
    filter_backends    = [filters.SearchFilter, filters.OrderingFilter]
    search_fields      = ['entity_type', 'detail']
    ordering_fields    = ['created_at']

    def get_queryset(self):
        qs = super().get_queryset()

        entity_type = self.request.query_params.get('entity_type')
        if entity_type:
            qs = qs.filter(entity_type=entity_type)

        action = self.request.query_params.get('action')
        if action:
            qs = qs.filter(action=action)

        return qs
