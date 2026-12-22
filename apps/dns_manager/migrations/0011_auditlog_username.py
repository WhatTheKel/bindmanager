from django.conf import settings
from django.db import migrations, models


def fill_usernames(apps, schema_editor):
    """Name the user on existing entries. Entries of users who are already
    deleted can't be recovered and stay blank ("system")."""
    AuditLog = apps.get_model('dns_manager', 'AuditLog')
    User = apps.get_model(*settings.AUTH_USER_MODEL.split('.'))
    for pk, username in User.objects.values_list('pk', 'username').iterator():
        AuditLog.objects.filter(user_id=pk).update(username=username)


class Migration(migrations.Migration):

    dependencies = [
        ('dns_manager', '0010_retiredserial'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='auditlog',
            name='username',
            field=models.CharField(blank=True, default='', max_length=150),
        ),
        migrations.RunPython(fill_usernames, migrations.RunPython.noop),
    ]
