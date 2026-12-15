from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0005_subscription'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='basis',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AlterField(
            model_name='order',
            name='kind',
            field=models.CharField(
                choices=[('signup', 'Sign-up'), ('renewal', 'Renewal'), ('upgrade', 'Upgrade')],
                db_index=True,
                default='signup',
                max_length=16,
            ),
        ),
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
                    ('applied', 'Applied'),
                    ('held', 'Held for an operator'),
                ],
                db_index=True,
                default='awaiting_payment',
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name='subscription',
            name='pending_limits',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='subscription',
            name='pending_from',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
