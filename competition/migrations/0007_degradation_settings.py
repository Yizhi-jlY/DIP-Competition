"""去噪退化算子与参数设置（教师面板可调，空值表示沿用 yaml）。"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("competition", "0006_total_ranking"),
    ]

    operations = [
        migrations.AddField(
            model_name="appsetting",
            name="degradation_overrides",
            field=models.JSONField(blank=True, default=dict, verbose_name="退化参数设置"),
        ),
    ]
