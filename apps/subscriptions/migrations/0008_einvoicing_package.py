from django.db import migrations, models


def split_einvoicing(apps, schema_editor):
    """E-invoicing becomes its own package / paid add-on. Organizations that already have it through their plan keep it."""
    Plan = apps.get_model("subscriptions", "Plan")
    Subscription = apps.get_model("subscriptions", "Subscription")
    for plan in Plan.objects.exclude(code="einvoicing"):
        if "einvoicing" in plan.features:
            Subscription.objects.filter(plan=plan).update(einvoicing_addon=True)
            plan.features = [f for f in plan.features if f != "einvoicing"]
            plan.save()
    Plan.objects.get_or_create(code="einvoicing", defaults=dict(
        name="E-Invoicing", description="Send and receive UAE e-invoices. 15 documents a month, or 1,000 a year.", currency="AED",
        monthly_price="89.00", annual_price="890.00", features=["basic_invoicing", "customer_records", "einvoicing"],
        pricing_status="confirmed", sort_order=90))


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0007_open_existing_registrations")]
    operations = [
        migrations.AddField("subscription", "einvoicing_addon", models.BooleanField(default=False)),
        migrations.AddField("subscription", "einvoice_quota", models.PositiveIntegerField(blank=True, null=True)),
        migrations.RunPython(split_einvoicing, migrations.RunPython.noop),
    ]
