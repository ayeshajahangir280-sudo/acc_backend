from django.db import migrations


def adjust_plans(apps, schema_editor):
    """Price list: "Multiple users" is a Premium feature; "Limited invoices" is on Starter but no number was given. Only plans whose
    pricing is still proposed are touched. Numeric limits become empty (to be set by an administrator), not invented."""
    Plan = apps.get_model("subscriptions", "Plan")
    for p in Plan.objects.filter(pricing_status="proposed"):
        p.max_invoices_per_month = None
        p.max_users = None
        if p.code == "premium" and "multiple_users" not in p.features:
            p.features = list(p.features) + ["multiple_users"]
        p.save()


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0003_subscriptionpayment")]
    operations = [migrations.RunPython(adjust_plans, migrations.RunPython.noop)]
