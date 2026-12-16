import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """The balance. Existing subscriptions keep `charged_through` empty: the
    first charge run turns the time they paid for into their opening balance
    (`subscriptions.open_balance`), at the prices of that day."""

    dependencies = [
        ('orders', '0006_upgrades'),
    ]

    operations = [
        migrations.AlterField(
            model_name='order',
            name='kind',
            field=models.CharField(
                choices=[('signup', 'Sign-up'), ('renewal', 'Top-up'), ('upgrade', 'Upgrade')],
                db_index=True,
                default='signup',
                max_length=16,
            ),
        ),
        migrations.RemoveField(model_name='subscription', name='pending_limits'),
        migrations.RemoveField(model_name='subscription', name='pending_from'),
        migrations.AddField(
            model_name='subscription',
            name='balance_tiyin',
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='subscription',
            name='charged_through',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name='LedgerEntry',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                (
                    'kind',
                    models.CharField(
                        choices=[
                            ('opening', 'Opening balance'),
                            ('payment', 'Payment'),
                            ('charge', 'Daily charge'),
                            ('change', 'Limits raised'),
                            ('reversal', 'Payment reversed'),
                        ],
                        max_length=16,
                    ),
                ),
                ('amount_tiyin', models.BigIntegerField()),
                ('balance_after', models.BigIntegerField()),
                ('day', models.DateField(blank=True, null=True)),
                ('limits', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                (
                    'order',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='ledger',
                        to='orders.order',
                    ),
                ),
                (
                    'subscription',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='ledger',
                        to='orders.subscription',
                    ),
                ),
            ],
            options={
                'db_table': 'subscription_ledger',
                'ordering': ['-created_at', '-pk'],
                'constraints': [
                    models.UniqueConstraint(
                        condition=models.Q(('kind', 'charge')),
                        fields=('subscription', 'day'),
                        name='ledger_one_charge_a_day',
                    )
                ],
            },
        ),
    ]
