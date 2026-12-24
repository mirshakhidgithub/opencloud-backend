from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0003_provisioning'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='elastic_ips_used',
            field=models.PositiveIntegerField(default=0),
        ),
    ]
