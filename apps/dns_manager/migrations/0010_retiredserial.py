from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('dns_manager', '0009_auditlog_ip_address'),
    ]

    operations = [
        migrations.CreateModel(
            name='RetiredSerial',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=255, unique=True)),
                ('serial', models.PositiveBigIntegerField()),
            ],
            options={
                'db_table': 'retired_serials',
            },
        ),
    ]
