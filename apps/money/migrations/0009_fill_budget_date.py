from django.db import migrations


def fill(apps, schema_editor):
    from apps.budgets.months import settle_all

    for household in apps.get_model("households", "Household").objects.all():
        settle_all(household)


class Migration(migrations.Migration):

    dependencies = [
        ("money", "0008_budget_month"),
        ("households", "0005_household_month_start_day_and_more"),
    ]

    operations = [
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
