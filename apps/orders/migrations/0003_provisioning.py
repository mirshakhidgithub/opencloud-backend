# Stage 4: creating the approved client's account in the cloud.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0002_review'),
    ]

    operations = [
        migrations.AlterField(
            model_name='order',
            name='status',
            field=models.CharField(
                choices=[
                    ('awaiting_payment', 'Awaiting payment'),
                    ('paid', 'Paid'),
                    ('expired', 'Expired'),
                    ('payment_cancelled', 'Payment cancelled'),
                    ('approved', 'Approved'),
                    ('rejected', 'Rejected'),
                    ('provisioning', 'Provisioning'),
                    ('active', 'Active'),
                    ('provision_failed', 'Provisioning failed'),
                ],
                db_index=True,
                default='awaiting_payment',
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name='order',
            name='zadara_domain_id',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='order',
            name='zadara_project_id',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='order',
            name='zadara_user_id',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='order',
            name='zadara_username',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='order',
            name='quota_limits',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='order',
            name='provision_step',
            field=models.CharField(blank=True, default='', max_length=32),
        ),
        migrations.AddField(
            model_name='order',
            name='provision_error',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='order',
            name='provisioned_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
