import django.db.models.deletion
from django.db import migrations, models


def _add_months(moment, months):
    month = moment.month - 1 + months
    year = moment.year + month // 12
    month = month % 12 + 1
    days = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30,
            31, 31, 30, 31, 30, 31][month - 1]

    return moment.replace(year=year, month=month, day=min(moment.day, days))


def backfill(apps, schema_editor):
    """Accounts already created by an order get the subscription that order
    would have given them: its package, paid from creation for its months."""
    Order = apps.get_model('orders', 'Order')
    Subscription = apps.get_model('orders', 'Subscription')

    for order in Order.objects.filter(status='active', applicant__isnull=False).exclude(zadara_domain_id=''):
        lines = (order.items or {}).get('lines') if isinstance(order.items, dict) else None
        limits = {line['resource']: int(line['quantity']) for line in (lines or []) if line.get('resource')}
        start = order.provisioned_at or order.paid_at or order.created_at
        Subscription.objects.get_or_create(
            origin=order,
            defaults={
                'applicant_id': order.applicant_id,
                'account_name': order.account_name,
                'zadara_domain_id': order.zadara_domain_id,
                'limits': limits,
                'paid_until': _add_months(start, order.months or 1),
            },
        )


class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0004_elastic_ips_used'),
        ('signup', '0002_applicant_kind'),
    ]

    operations = [
        migrations.CreateModel(
            name='Subscription',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('account_name', models.CharField(max_length=64, unique=True)),
                ('zadara_domain_id', models.CharField(max_length=64, unique=True)),
                ('limits', models.JSONField(default=dict)),
                ('paid_until', models.DateTimeField()),
                ('last_reminder', models.CharField(blank=True, default='', max_length=32)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                (
                    'applicant',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name='subscriptions', to='signup.applicant'
                    ),
                ),
                (
                    'origin',
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='created_subscription',
                        to='orders.order',
                    ),
                ),
            ],
            options={'db_table': 'subscriptions', 'ordering': ['paid_until']},
        ),
        migrations.AddField(
            model_name='order',
            name='kind',
            field=models.CharField(
                choices=[('signup', 'Sign-up'), ('renewal', 'Renewal')], db_index=True, default='signup', max_length=16
            ),
        ),
        migrations.AddField(
            model_name='order',
            name='method',
            field=models.CharField(
                choices=[('card', 'Card (Paylov)'), ('bank', 'Bank transfer')], default='card', max_length=8
            ),
        ),
        migrations.AddField(
            model_name='order',
            name='subscription',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='orders',
                to='orders.subscription',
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
                ],
                db_index=True,
                default='awaiting_payment',
                max_length=32,
            ),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
