from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("organizations", "0015_organization_requested_billing_period_and_more")]
    operations = [migrations.AddField("organization", "requested_einvoicing", models.BooleanField(default=False))]
