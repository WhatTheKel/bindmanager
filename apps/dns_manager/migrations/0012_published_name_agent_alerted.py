from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('dns_manager', '0011_auditlog_username'),
    ]

    operations = [
        migrations.AddField(
            model_name='zone',
            name='published_name',
            field=models.CharField(blank=True, db_index=True, default='', editable=False, max_length=255),
        ),
        migrations.AddField(
            model_name='nameserver',
            name='agent_alerted',
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AlterField(
            model_name='auditlog',
            name='action',
            field=models.CharField(choices=[
                ('create', 'Create'), ('update', 'Update'), ('delete', 'Delete'), ('sync', 'Sync'),
                ('login', 'Login'), ('logout', 'Logout'), ('login_fail', 'Login Failed'),
                ('alert', 'Alert')], max_length=20),
        ),
    ]
