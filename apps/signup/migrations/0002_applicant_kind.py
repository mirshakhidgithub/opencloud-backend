# An applicant is an organisation or a private person (2026-12-12). Everyone
# who signed up before this was asked for company details, so they are companies.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('signup', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='applicant',
            name='kind',
            field=models.CharField(
                choices=[('company', 'Организация'), ('individual', 'Физическое лицо')],
                default='company',
                max_length=16,
            ),
        ),
    ]
