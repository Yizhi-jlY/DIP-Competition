"""准备比赛数据：按 yaml（及教师端覆盖设置）从源数据生成输入图与参考图。

    python manage.py prepare_data \
        --sidd-root /mnt/share/public/Datasets/SIDD \
        --cadik-root data/_sources/cadik/cadik08perceptualEvaluation-images
"""
from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from competition.research import params
from competition.services import data_prep


class Command(BaseCommand):
    help = "按 yaml 与教师端退化声明生成比赛输入图与私有参考图"

    def add_arguments(self, parser):
        parser.add_argument(
            "--sidd-root",
            default=params.DEFAULT_SIDD_ROOT,
            help="SIDD 数据集根目录",
        )
        parser.add_argument(
            "--cadik-root",
            default=str(Path(settings.BASE_DIR) / params.DEFAULT_CADIK_REL),
            help="CADIK24 图像目录",
        )
        parser.add_argument(
            "--crop-size",
            type=int,
            default=None,
            help=f"裁切边长（默认优先教师设置，否则 {params.CROP_SIZE}）",
        )
        parser.add_argument(
            "--sigma",
            type=float,
            default=params.SYNTHETIC_SIGMA,
            help=f"合成高斯噪声标准差，未指定时使用（默认 {params.SYNTHETIC_SIGMA}）",
        )
        parser.add_argument("--force", action="store_true", help="覆盖已存在的输出文件")
        parser.add_argument(
            "--max-scan",
            type=int,
            default=24,
            help="最多扫描多少个 SIDD 场景用于选图",
        )
        parser.add_argument(
            "--prefer",
            default=",".join(data_prep.DEFAULT_PREFER_SCENES),
            help="优先使用的 SIDD 场景（逗号分隔）",
        )
        parser.add_argument(
            "--ignore-db",
            action="store_true",
            help="忽略数据库中教师设置的退化参数，仅按 yaml 生成",
        )

    def handle(self, *args, **options):
        prefer = [x.strip() for x in str(options["prefer"]).split(",") if x.strip()]
        try:
            out = data_prep.prepare_tasks(
                sidd_root=Path(options["sidd_root"]),
                cadik_root=Path(options["cadik_root"]),
                crop_size=options["crop_size"],
                cli_sigma=options["sigma"],
                prefer=prefer,
                max_scan=int(options["max_scan"]),
                force=bool(options["force"]),
                use_db_overrides=not bool(options["ignore_db"]),
            )
        except data_prep.DataPrepError as exc:
            raise CommandError(str(exc)) from exc

        for item in out["results"]:
            if item.get("skipped"):
                self.stdout.write(f"跳过已存在的 {item['key']}")
            elif item.get("kind") == "none":
                w, h = item.get("size", [0, 0])
                self.stdout.write(f"{item['key']}: 写入 {item['task']}/{item['key']}.png（{w}×{h}）")
            else:
                self.stdout.write(
                    f"{item['key']}: {item['description']}，场景 {item['scene']}，"
                    f"裁切 {item['crop_size']}×{item['crop_size']}，"
                    f"初始 PSNR={item['initial_psnr']:.2f} dB"
                )
        self.stdout.write(self.style.SUCCESS("数据准备完成，来源记录已写入 manifest.json"))
