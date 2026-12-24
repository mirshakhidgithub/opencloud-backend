from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('compute', '0002_project_key'),
    ]

    operations = [
        migrations.CreateModel(
            name='ConsolePassword',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('vm_id', models.CharField(max_length=64, unique=True)),
                ('login', models.CharField(max_length=64)),
                ('password', models.TextField(help_text='Fernet-encrypted.')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
