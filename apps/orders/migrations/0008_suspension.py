from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0007_balance')]

    operations = [
        migrations.AddField('subscription', 'suspended_at', models.DateTimeField(blank=True, null=True)),
        migrations.AddField(
            'subscription', 'suspended_by', models.CharField(blank=True, default='', max_length=255)
        ),
        migrations.AddField(
            'subscription', 'suspend_reason', models.CharField(blank=True, default='', max_length=500)
        ),
        migrations.AddField('subscription', 'cloud_blocked', models.BooleanField(default=False)),
        migrations.AddField('subscription', 'stopped_vms', models.JSONField(blank=True, default=list)),
        migrations.AddField('subscription', 'cloud_error', models.CharField(blank=True, default='', max_length=500)),
        migrations.AddField('subscription', 'retention_notified', models.BooleanField(default=False)),
    ]
