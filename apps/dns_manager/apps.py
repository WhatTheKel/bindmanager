from django.apps import AppConfig


class DnsManagerConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.dns_manager'
    verbose_name = 'DNS Manager'

    def ready(self):
        from . import audit
        audit.connect()   # audit lines to the log / syslog; audit /admin/ changes
