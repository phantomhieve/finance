from django.db import migrations, models


def disable_hra(apps, schema_editor):
    apps.get_model('tracker', 'HouseholdConfig').objects.update(feature_hra=False)


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0024_feature_jewellery_default_on'),
    ]

    operations = [
        migrations.AlterField(
            model_name='householdconfig',
            name='feature_hra',
            field=models.BooleanField(
                default=False,
                help_text='HRA & rent tracking (retired — UI pages hidden)',
            ),
        ),
        migrations.RunPython(disable_hra, migrations.RunPython.noop),
    ]
