from django.db import migrations

# The three illustrative tiers from the product brief. PROPOSED prices: the platform administrator edits or confirms them.
# Limits are placeholders ("limited invoices" / "multiple users" have no numbers in the brief). No organization is assigned any plan.
PLANS = [
    ("starter", "Starter", "Basic invoicing for small businesses", "29.00", "290.00", ["basic_invoicing", "customer_records", "einvoicing"], 50, 1, 1),
    ("business", "Business", "Full accounting, VAT and purchases", "59.00", "590.00",
     ["basic_invoicing", "customer_records", "einvoicing", "full_accounting", "vat_reports", "purchases"], None, 1, 2),
    ("premium", "Premium", "Inventory, teams and advanced reports", "99.00", "990.00",
     ["basic_invoicing", "customer_records", "einvoicing", "full_accounting", "vat_reports", "purchases", "inventory", "advanced_reports",
      "priority_support"], None, None, 3),
]


def seed(apps, schema_editor):
    Plan = apps.get_model("subscriptions", "Plan")
    for code, name, desc, monthly, annual, features, invoices, users, order in PLANS:
        Plan.objects.get_or_create(code=code, defaults=dict(name=name, description=desc, monthly_price=monthly, annual_price=annual, features=features,
                                                            max_invoices_per_month=invoices, max_users=users, sort_order=order))


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
