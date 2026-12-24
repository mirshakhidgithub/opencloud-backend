# Generated for apps.orders (Paylov checkout, stage 1).

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name='Order',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('awaiting_payment', 'Awaiting payment'),
                            ('paid', 'Paid'),
                            ('expired', 'Expired'),
                            ('payment_cancelled', 'Payment cancelled'),
                        ],
                        db_index=True,
                        default='awaiting_payment',
                        max_length=32,
                    ),
                ),
                ('email', models.EmailField(blank=True, default='', max_length=254)),
                ('description', models.CharField(blank=True, default='', max_length=255)),
                ('items', models.JSONField(blank=True, default=list)),
                ('amount_tiyin', models.PositiveBigIntegerField()),
                ('currency', models.PositiveSmallIntegerField(default=860)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('expires_at', models.DateTimeField()),
                ('paid_at', models.DateTimeField(blank=True, null=True)),
            ],
            options={
                'db_table': 'orders',
                'ordering': ['-created_at'],
            },
        ),
        migrations.CreateModel(
            name='Payment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('provider', models.CharField(default='paylov', max_length=32)),
                ('transaction_id', models.CharField(max_length=64)),
                ('amount_tiyin', models.PositiveBigIntegerField()),
                ('currency', models.PositiveSmallIntegerField(default=860)),
                ('is_duplicate', models.BooleanField(default=False)),
                ('provider_status', models.CharField(blank=True, default='', max_length=32)),
                ('verified_at', models.DateTimeField(blank=True, null=True)),
                ('checked_at', models.DateTimeField(blank=True, null=True)),
                ('cancelled_at', models.DateTimeField(blank=True, null=True)),
                ('performed_at', models.DateTimeField(auto_now_add=True)),
                ('payload', models.JSONField(blank=True, default=dict)),
                (
                    'order',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name='payments', to='orders.order'
                    ),
                ),
            ],
            options={
                'db_table': 'payments',
                'ordering': ['-performed_at'],
                'constraints': [
                    models.UniqueConstraint(fields=('provider', 'transaction_id'), name='payment_unique_transaction')
                ],
            },
        ),
    ]
