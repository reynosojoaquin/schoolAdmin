from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0063_cafeinventorycutline_sales_consumption_quantity_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="caferevenueclosure",
            name="adjustment_amount",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=14, verbose_name="ajuste al ingreso"),
        ),
        migrations.AddField(
            model_name="caferevenueclosure",
            name="adjustment_reason",
            field=models.TextField(blank=True, verbose_name="explicacion del ajuste"),
        ),
        migrations.AddField(
            model_name="caferevenueclosure",
            name="adjusted_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="fecha del ajuste"),
        ),
        migrations.AddField(
            model_name="caferevenueclosure",
            name="adjusted_by",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="cafe_revenue_adjustments", to=settings.AUTH_USER_MODEL),
        ),
    ]
