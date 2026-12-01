"""防作弊像素能量检测字段（Submission.energy_stats 与 AppSetting 预警阈值）。"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("competition", "0007_degradation_settings"),
    ]

    operations = [
        migrations.AddField(
            model_name="submission",
            name="energy_stats",
            field=models.JSONField(blank=True, default=dict, verbose_name="像素能量检测"),
        ),
        migrations.AddField(
            model_name="appsetting",
            name="energy_threshold_pct",
            field=models.FloatField(default=5.0, verbose_name="能量误差预警阈值(%)"),
        ),
        migrations.AddField(
            model_name="appsetting",
            name="energy_check_mode",
            field=models.CharField(
                blank=True, default="energy", max_length=16, verbose_name="能量检测主口径"
            ),
        ),
    ]
