from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('dns_manager', '0008_zone_soa_overrides_ns_from_records'),
    ]

    operations = [
        migrations.AddField(
            model_name='auditlog',
            name='ip_address',
            field=models.GenericIPAddressField(blank=True, null=True, verbose_name='IP address'),
        ),
    ]
