"""比赛数据集的准备、退化配置合并与教师端重生成服务。

`manage.py prepare_data` 与教师面板共用这里，避免退化逻辑在命令行与视图层各写一份。
"""
from __future__ import annotations

import io
import json
import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from django.conf import settings
from django.core.management import call_command
from PIL import Image

from competition.config import TaskImage, TaskSpec, load_config
from competition.imaging import save_png
from competition.models import AppSetting, Submission
from competition.research import dataset, degradation, params, sources
from competition.services import leaderboard
from competition.services.scoring import score_submission

logger = logging.getLogger(__name__)

DEFAULT_PREFER_SCENES = [
    "0036_002_GP_06400_03200_3200_N",
    "0146_007_N6_00400_00400_4400_N",
]


class DataPrepError(RuntimeError):
    """数据准备或退化生成失败。"""


def manifest_path() -> Path:
    return Path(settings.BASE_DIR) / "data" / "private" / "manifest.json"


def load_manifest() -> Dict[str, Any]:
    path = manifest_path()
    if not path.exists():
        return {"generated_at": None, "sources": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("sources", {})
            return data
    except Exception:  # noqa: BLE001
        logger.warning("读取 manifest.json 失败，将重新生成。")
    return {"generated_at": None, "sources": {}}


def get_overrides(setting: Optional[AppSetting] = None) -> Dict[str, Any]:
    if setting is None:
        try:
            setting = AppSetting.get()
        except Exception:  # noqa: BLE001
            return {}
    raw = getattr(setting, "degradation_overrides", None)
    return dict(raw) if isinstance(raw, dict) else {}


def effective_crop_size(setting: Optional[AppSetting] = None) -> int:
    overrides = get_overrides(setting)
    raw = overrides.get("crop_size")
    try:
        val = int(raw)
        if val >= 64:
            return val
    except (TypeError, ValueError):
        pass
    return params.CROP_SIZE


def effective_degradation(
    img: TaskImage, setting: Optional[AppSetting] = None
) -> Dict[str, Any]:
    """合并 yaml 与数据库中保存的退化参数（数据库优先）。"""
    spec = dict(img.degradation)
    overrides = get_overrides(setting)
    per_image = (overrides.get("images") or {}).get(img.key)
    if isinstance(per_image, dict) and per_image:
        spec.update(per_image)
    return spec


def has_image_override(key: str, setting: Optional[AppSetting] = None) -> bool:
    overrides = get_overrides(setting)
    per_image = (overrides.get("images") or {}).get(key)
    return isinstance(per_image, dict) and bool(per_image)


def clear_public_thumbs(task_slug: str) -> None:
    thumb_dir = Path(settings.BASE_DIR) / "storage" / "thumbs" / "public" / task_slug
    if thumb_dir.exists():
        shutil.rmtree(thumb_dir, ignore_errors=True)


def prepare_tasks(
    tasks: Optional[List[TaskSpec]] = None,
    *,
    sidd_root: Optional[Path] = None,
    cadik_root: Optional[Path] = None,
    crop_size: Optional[int] = None,
    cli_sigma: Optional[float] = None,
    prefer: Optional[List[str]] = None,
    max_scan: int = 24,
    force: bool = False,
    use_db_overrides: bool = True,
) -> Dict[str, Any]:
    """按配置（与可选的数据库覆盖参数）生成比赛输入图、私有参考图及 manifest。"""
    config = load_config()
    target_tasks = tasks if tasks is not None else list(config.tasks)
    setting = AppSetting.get() if use_db_overrides else None

    size = int(crop_size) if crop_size is not None else effective_crop_size(setting)
    default_sigma = float(cli_sigma) if cli_sigma is not None else params.SYNTHETIC_SIGMA
    sidd_dir = Path(sidd_root) if sidd_root else Path(params.DEFAULT_SIDD_ROOT)
    cadik_dir = (
        Path(cadik_root)
        if cadik_root
        else Path(settings.BASE_DIR) / params.DEFAULT_CADIK_REL
    )
    prefer_list = prefer if prefer is not None else list(DEFAULT_PREFER_SCENES)

    manifest = load_manifest()
    sources_meta: Dict[str, Any] = dict(manifest.get("sources") or {})
    results: List[Dict[str, Any]] = []

    state: Dict[str, Any] = {
        "sidd_data_root": None,
        "sidd_pool": None,
        "sidd_used": set(),
    }

    def get_data_root() -> Path:
        if state["sidd_data_root"] is None:
            try:
                state["sidd_data_root"] = sources.find_sidd_data(sidd_dir)
            except FileNotFoundError as exc:
                raise DataPrepError(str(exc)) from exc
        return state["sidd_data_root"]

    def next_sidd_pair(prefer_scene: str = "") -> sources.SiddPair:
        data_root = get_data_root()
        if prefer_scene:
            pair = sources.load_scene(data_root, prefer_scene)
            if pair is None:
                raise DataPrepError(f"在 SIDD 数据目录中找不到场景：{prefer_scene}")
            state["sidd_used"].add(pair.folder.name)
            return pair

        if state["sidd_pool"] is None:
            pool: List[sources.SiddPair] = []
            for name in prefer_list:
                p = sources.load_scene(data_root, name)
                if p is not None:
                    pool.append(p)
            chosen = {p.folder.name for p in pool}
            pool += [
                p for p in sources.rank_scenes(data_root, max_scan)
                if p.folder.name not in chosen
            ]
            if not pool:
                raise DataPrepError("没有找到可用的 SIDD 噪声/参考图像对。")
            state["sidd_pool"] = pool

        while state["sidd_pool"]:
            pair = state["sidd_pool"].pop(0)
            if pair.folder.name in state["sidd_used"]:
                continue
            state["sidd_used"].add(pair.folder.name)
            return pair
        raise DataPrepError("SIDD 里没有更多可用场景，请增加扫描数量或减少去噪图数量。")

    for task in target_tasks:
        for img in task.images:
            plan = dataset.plan(task, img.key)
            spec = effective_degradation(img, setting) if use_db_overrides else dict(plan.degradation)
            kind = str(spec.get("kind", "") or "").strip().lower()
            source = str(spec.get("source", "") or "").strip().lower()

            need = [plan.input_path] + ([plan.reference_path] if plan.reference_path else [])
            if all(p.exists() for p in need) and not force:
                results.append({"key": plan.key, "task": task.slug, "skipped": True})
                continue

            if kind == "none":
                if source != "cadik":
                    raise DataPrepError(
                        f"{plan.key}: kind=none 目前只支持 source=cadik，当前为 {source or '空'}。"
                    )
                folder = str(spec.get("folder", "") or "")
                if not folder:
                    raise DataPrepError(f"{plan.key}: kind=none 需要指定 CADIK 子目录。")
                if not cadik_dir.is_dir():
                    raise DataPrepError(f"找不到 CADIK 图像目录：{cadik_dir}")
                src = sources.find_cadik_image(cadik_dir, folder)
                if src is None:
                    raise DataPrepError(f"CADIK 目录中找不到 {folder} 的原始图像。")
                with Image.open(src) as im:
                    plan.input_path.parent.mkdir(parents=True, exist_ok=True)
                    im.convert("RGB").save(plan.input_path, format="PNG", optimize=True)
                    width, height = im.size
                entry = {
                    "task": task.slug,
                    "kind": "none",
                    "dataset": "CADIK color-to-gray evaluation images (2008)",
                    "folder": folder,
                    "file": src.name,
                    "size": [width, height],
                }
                sources_meta[plan.key] = entry
                results.append({"key": plan.key, **entry, "skipped": False})
                continue

            if kind not in degradation.DENOISE_KINDS:
                raise DataPrepError(
                    f"{task.slug}/{plan.key} 的退化类型不支持：{kind or '空'}"
                )

            if plan.reference_path is None:
                raise DataPrepError(f"{task.slug}/{plan.key} 缺少参考图保存路径。")

            # 若未显式指定 scene，沿用 prefer_list 中按索引对应的默认场景，避免重跑时换掉原图
            explicit_scene = str(spec.get("scene", "") or "").strip()
            if not explicit_scene and kind != "real":
                idx = next(
                    (i for i, item in enumerate(task.images) if item.key == plan.key),
                    0,
                )
                if idx < len(prefer_list):
                    explicit_scene = prefer_list[idx]

            pair = next_sidd_pair(explicit_scene)
            with Image.open(pair.reference) as gt_img:
                if gt_img.width < size or gt_img.height < size:
                    raise DataPrepError(
                        f"场景 {pair.folder.name} 尺寸 ({gt_img.width}×{gt_img.height}) 小于裁切边长 {size}。"
                    )
                box = degradation.texture_crop_box(gt_img, size)
                clean = degradation.crop_square(gt_img, box, size)

            noisy_real = None
            if kind == "real":
                with Image.open(pair.noisy) as noisy_img:
                    noisy_real = degradation.crop_square(noisy_img, box, size)

            applied_spec = dict(spec)
            if "sigma" not in applied_spec and kind in {"gaussian", "gaussian_sp", "blur_gaussian"}:
                applied_spec["sigma"] = default_sigma
            noisy = degradation.apply_degradation(clean, applied_spec, noisy_real=noisy_real)

            save_png(noisy, plan.input_path)
            save_png(clean, plan.reference_path)
            init_psnr = round(degradation.psnr_of_pair(noisy, clean), 2)

            entry = {
                "task": task.slug,
                "kind": kind,
                "description": degradation.describe_degradation(applied_spec),
                "dataset": (
                    "SIDD Medium sRGB"
                    if kind == "real"
                    else "SIDD Medium sRGB（干净参考 + 人工退化）"
                ),
                "scene": pair.folder.name,
                "noisy": pair.noisy.name if kind == "real" else None,
                "reference": pair.reference.name,
                "crop_box": list(box),
                "crop_size": size,
                "initial_psnr": init_psnr,
                "params": {
                    k: v
                    for k, v in applied_spec.items()
                    if k not in {"source", "kind", "scene"}
                },
            }
            sources_meta[plan.key] = entry
            results.append({"key": plan.key, **entry, "skipped": False})

    manifest["generated_at"] = datetime.now().isoformat(timespec="seconds")
    manifest["sources"] = sources_meta
    mpath = manifest_path()
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    return {"manifest": manifest, "results": results}


def regenerate_denoise_from_staff(rescore_existing: bool = False) -> Dict[str, Any]:
    """教师端触发：重生成去噪题面 → 清理缩略图 → 重算基线 → 可选重算已有学生提交。"""
    config = load_config()
    task = config.task("denoise")
    if task is None:
        raise DataPrepError("配置中未找到去噪任务（denoise）。")

    prep = prepare_tasks([task], force=True, use_db_overrides=True)
    clear_public_thumbs(task.slug)

    buf = io.StringIO()
    call_command("run_baselines", task=task.slug, stdout=buf, stderr=buf)
    baseline_count = Submission.objects.filter(task=task.slug, is_baseline=True).count()

    rescored_ok = 0
    rescored_fail = 0
    if rescore_existing:
        subs = Submission.objects.filter(task=task.slug, is_baseline=False)
        for sub in subs:
            metrics = score_submission(sub, task)
            if metrics:
                rescored_ok += 1
            else:
                rescored_fail += 1
        leaderboard.refresh_objective(task)

    return {
        "results": prep["results"],
        "baseline_count": baseline_count,
        "rescored_ok": rescored_ok,
        "rescored_fail": rescored_fail,
    }
