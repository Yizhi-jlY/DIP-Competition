"""教师端：总览、互评分配、主观榜重拟合、去噪退化参数、运行设置、导出、作品讲评。"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_GET, require_POST

from competition.config import TaskSpec, load_config
from competition.imaging import load_rgb_u8, reference_size
from competition.models import AppSetting, Profile, Submission
from competition.metrics import energy as energy_metric
from competition.research import degradation, params, sources
from datetime import datetime
from zoneinfo import ZoneInfo
from django.utils import timezone
from competition.services import data_prep, export as export_service, phase as phase_service, scoring
from competition.services import leaderboard, reviews
from competition.views.base import public_image_urls, render_page

logger = logging.getLogger(__name__)


def _parse_bounded_float(
    raw: Optional[str], label: str, lo: float, hi: float, default: float
) -> float:
    text = (raw or "").strip()
    if text == "":
        return default
    try:
        val = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是数字。") from exc
    if val < lo or val > hi:
        raise ValueError(f"{label}需在 {lo:g}–{hi:g} 之间。")
    return val


def _parse_bounded_int(
    raw: Optional[str], label: str, lo: int, hi: int, default: int
) -> int:
    text = (raw or "").strip()
    if text == "":
        return default
    try:
        val = int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是整数。") from exc
    if val < lo or val > hi:
        raise ValueError(f"{label}需在 {lo}–{hi} 之间。")
    return val


def _image_initial_psnr(
    task: TaskSpec, key: str, manifest_entry: Dict[str, Any]
) -> Optional[float]:
    val = manifest_entry.get("initial_psnr")
    if isinstance(val, (int, float)):
        return float(val)
    pub = task.public_image(key)
    gt = task.ground_truth(key)
    if pub.exists() and gt.exists():
        try:
            return round(degradation.psnr_of_pair(load_rgb_u8(pub), load_rgb_u8(gt)), 2)
        except Exception:  # noqa: BLE001
            return None
    return None


def _denoise_panel_context(config, setting: AppSetting) -> Optional[Dict[str, Any]]:
    denoise = config.task("denoise")
    if denoise is None:
        return None

    manifest = data_prep.load_manifest()
    sources_meta = manifest.get("sources") or {}
    crop_size = data_prep.effective_crop_size(setting)
    sidd_scenes = sources.list_sidd_scenes(Path(params.DEFAULT_SIDD_ROOT))

    images: List[Dict[str, Any]] = []
    for idx, img in enumerate(denoise.images):
        spec = data_prep.effective_degradation(img, setting)
        m_entry = dict(sources_meta.get(img.key) or {})
        kind = str(spec.get("kind", "gaussian") or "gaussian").strip().lower()
        default_scene = (
            data_prep.DEFAULT_PREFER_SCENES[idx]
            if idx < len(data_prep.DEFAULT_PREFER_SCENES)
            else ""
        )
        scene = str(spec.get("scene") or m_entry.get("scene") or default_scene)
        pub_path = denoise.public_image(img.key)
        urls = public_image_urls(denoise.slug, img.key, pub_path)
        baselines = list(
            Submission.objects.filter(
                task=denoise.slug, image_key=img.key, is_baseline=True
            ).order_by("-rank_value")
        )
        images.append(
            {
                "spec": img,
                "exists": pub_path.exists(),
                "url": urls["url"],
                "thumb_url": urls["thumb_url"],
                "size": reference_size(denoise, img.key),
                "initial_psnr": _image_initial_psnr(denoise, img.key, m_entry),
                "description": degradation.describe_degradation(spec),
                "baselines": baselines,
                "values": {
                    "kind": kind,
                    "scene": scene,
                    "sigma": float(spec.get("sigma", params.SYNTHETIC_SIGMA)),
                    "amount": float(spec.get("amount", params.SALT_PEPPER_AMOUNT)),
                    "salt_ratio": float(spec.get("salt_ratio", params.SALT_PEPPER_RATIO)),
                    "peak": float(spec.get("peak", params.POISSON_PEAK)),
                    "speckle_sigma": float(spec.get("speckle_sigma", params.SPECKLE_SIGMA)),
                    "blur_sigma": float(spec.get("blur_sigma", params.BLUR_SIGMA)),
                    "seed": int(spec.get("seed", params.SYNTHETIC_SEED)),
                },
            }
        )

    return {
        "task": denoise,
        "crop_size": crop_size,
        "kinds": degradation.degradation_choices(),
        "sidd_scenes": sidd_scenes,
        "images": images,
        "has_override": bool(data_prep.get_overrides(setting)),
        "student_submissions": Submission.objects.filter(
            task=denoise.slug, is_baseline=False
        ).count(),
    }




def _energy_panel_context(config, setting: AppSetting) -> Optional[Dict[str, Any]]:
    denoise = config.task("denoise")
    if denoise is None:
        return None

    threshold_pct = float(setting.energy_threshold_pct)
    check_mode = (
        setting.energy_check_mode
        if setting.energy_check_mode in energy_metric.CHECK_MODES
        else "energy"
    )

    reference_rows: List[Dict[str, Any]] = []
    for img in denoise.images:
        gt_path = denoise.ground_truth(img.key)
        noisy_path = denoise.public_image(img.key)
        row: Dict[str, Any] = {"spec": img, "ready": gt_path.exists() and noisy_path.exists()}
        if row["ready"]:
            try:
                sum_gt, energy_gt = energy_metric.pixel_stats(load_rgb_u8(gt_path))
                sum_noisy, energy_noisy = energy_metric.pixel_stats(load_rgb_u8(noisy_path))
                row.update(
                    {
                        "sum_gt": sum_gt,
                        "energy_gt": energy_gt,
                        "sum_noisy": sum_noisy,
                        "energy_noisy": energy_noisy,
                        "noisy_energy_err_pct": (
                            abs(energy_noisy - energy_gt) / energy_gt * 100.0
                            if energy_gt > 0
                            else 0.0
                        ),
                        "noisy_sum_err_pct": (
                            abs(sum_noisy - sum_gt) / sum_gt * 100.0
                            if sum_gt > 0
                            else 0.0
                        ),
                    }
                )
            except Exception:  # noqa: BLE001
                row["ready"] = False
        reference_rows.append(row)

    finals = (
        Submission.objects.filter(
            task=denoise.slug, is_baseline=False, is_final=True
        )
        .select_related("student", "student__profile")
    )

    audited: List[Dict[str, Any]] = []
    total_checked = 0
    for sub in finals:
        estats = sub.energy_stats or {}
        if not estats:
            continue
        total_checked += 1
        anomaly = energy_metric.is_energy_anomaly(estats, threshold_pct, check_mode)
        err_key = "sum_err_pct" if check_mode == "sum" else "energy_err_pct"
        sort_val = max(
            float(estats.get("energy_err_pct") or 0.0),
            float(estats.get("sum_err_pct") or 0.0),
        ) if check_mode == "both" else float(estats.get(err_key) or 0.0)
        profile = getattr(sub.student, "profile", None)
        audited.append(
            {
                "sub": sub,
                "code": profile.contest_code if profile else (sub.student.username if sub.student_id else "—"),
                "name": profile.real_name if profile else "—",
                "stats": estats,
                "psnr": (sub.metrics or {}).get("psnr"),
                "anomaly": anomaly,
                "sort_val": sort_val,
            }
        )

    audited.sort(key=lambda r: r["sort_val"], reverse=True)
    flagged_rows = [r for r in audited if r["anomaly"]]
    missing_count = Submission.objects.filter(
        task=denoise.slug, is_baseline=False, energy_stats={}
    ).count()

    return {
        "threshold_pct": threshold_pct,
        "check_mode": check_mode,
        "check_modes": energy_metric.CHECK_MODES,
        "reference_rows": reference_rows,
        "total_finals": finals.count(),
        "total_checked": total_checked,
        "missing_count": missing_count,
        "anomaly_count": len(flagged_rows),
        "flagged_rows": flagged_rows,
        "top_rows": audited[:12],
    }


@staff_member_required
@require_GET
def staff_dashboard(request: HttpRequest):
    config = load_config()
    setting = AppSetting.get()

    review_rows = []
    for task in config.review_tasks():
        stats = leaderboard.review_stats(task)
        total_count = reviews.effective_count(task, config)
        n_images = max(1, len(task.images))
        review_rows.append(
            {
                "task": task,
                "stats": stats,
                "count": total_count,
                "per_image": total_count // n_images,
                "image_count": len(task.images),
            }
        )
    assigned = sum(r["stats"]["assigned"] for r in review_rows)
    done = sum(r["stats"]["done"] for r in review_rows)
    review_totals = {
        "assigned": assigned,
        "done": done,
        "progress": round(done / assigned * 100, 1) if assigned else 0,
    }

    student_count = Profile.objects.count()
    baseline_count = Submission.objects.filter(is_baseline=True).count()
    final_count = Submission.objects.filter(is_final=True, is_baseline=False).count()

    checks = [
        {
            "label": "比赛数据就绪（公开输入 + 私有参考）",
            "ok": all(t.images_ready() and t.reference_ready() for t in config.tasks),
            "detail": "、".join(f"{t.slug}" for t in config.tasks),
        },
        {
            "label": "经典算法基线已生成",
            "ok": baseline_count >= len(config.tasks),
            "detail": f"{baseline_count} 条基线记录",
        },
        {
            "label": "学生账号可用",
            "ok": student_count > 0,
            "detail": f"{student_count} 个账号",
        },
        {
            "label": "最终作品已确认",
            "ok": final_count > 0,
            "detail": f"{final_count} 张图像",
        },
        {
            "label": "互评任务已分配",
            "ok": bool(review_rows) and all(r["stats"]["assigned"] for r in review_rows),
            "detail": "、".join(
                f"{r['task'].short_name} {r['stats']['assigned']} 条" for r in review_rows
            ) or "未配置互评任务",
        },
        {
            "label": "互评投票进行中",
            "ok": done > 0,
            "detail": f"{done} 次已记录",
        },
        {
            "label": "自助注册已开放",
            "ok": setting.registration_open,
            "detail": "教师面板可随时开关",
        },
        {
            "label": "排行榜已公开",
            "ok": setting.leaderboard_public,
            "detail": "可在运行设置中切换",
        },
    ]

    total_weights, total_mode = leaderboard.total_settings()

    return render_page(
        request,
        "staff.html",
        {
            "config": config,
            "setting": setting,
            "review_rows": review_rows,
            "review_totals": review_totals,
            "student_count": student_count,
            "baseline_count": baseline_count,
            "final_count": final_count,
            "checks": checks,
            "total_weights": total_weights,
            "total_mode": total_mode,
            "total_modes": leaderboard.TOTAL_MODES,
            "has_combined": len(review_rows) >= 2,
            "subjective_label": (
                "主观综合"
                if len(review_rows) >= 2
                else (f"{review_rows[0]['task'].short_name}主观" if review_rows else "主观")
            ),
            "denoise_panel": _denoise_panel_context(config, setting),
            "effective_schedule": phase_service.effective_schedule(config),
            "has_schedule_override": any([setting.submission_open, setting.submission_close, setting.review_open, setting.review_close]),
            "energy_panel": _energy_panel_context(config, setting),
        },
    )


@staff_member_required
@require_POST
def staff_degradation(request: HttpRequest):
    """修改去噪退化算子与参数，并按需重生成题目图与基线。"""
    config = load_config()
    denoise = config.task("denoise")
    if denoise is None:
        messages.error(request, "配置中没有去噪任务。")
        return redirect("staff_dashboard")

    setting = AppSetting.get()
    action = request.POST.get("action", "apply")
    rescore_existing = request.POST.get("rescore_existing") == "on"

    if action == "reset":
        setting.degradation_overrides = {}
        setting.save(update_fields=["degradation_overrides", "updated_at"])
        try:
            summary = data_prep.regenerate_denoise_from_staff(
                rescore_existing=rescore_existing
            )
        except data_prep.DataPrepError as exc:
            messages.warning(request, f"已恢复 yaml 默认参数，但重生成图像失败：{exc}")
            return redirect("staff_dashboard")
        detail = "；".join(
            f"{r['key']} 初始 PSNR {r['initial_psnr']:.2f} dB"
            for r in summary["results"]
            if not r.get("skipped")
        )
        messages.success(
            request,
            f"已恢复 yaml 默认退化参数并重新生成去噪题面（{detail}），已重算 {summary['baseline_count']} 条基线。",
        )
        return redirect("staff_dashboard")

    try:
        crop_size = _parse_bounded_int(
            request.POST.get("crop_size"), "裁切边长", 128, 1536, params.CROP_SIZE
        )
        per_image: Dict[str, Dict[str, Any]] = {}
        for img in denoise.images:
            k = img.key
            kind = (request.POST.get(f"kind_{k}") or "").strip().lower()
            if kind not in degradation.DENOISE_KINDS:
                raise ValueError(f"{k} 的退化类型无效。")
            scene = (request.POST.get(f"scene_{k}") or "").strip()
            entry: Dict[str, Any] = {
                "kind": kind,
                "sigma": _parse_bounded_float(
                    request.POST.get(f"sigma_{k}"), f"{k} 高斯标准差 σ", 0.0, 150.0, params.SYNTHETIC_SIGMA
                ),
                "amount": _parse_bounded_float(
                    request.POST.get(f"amount_{k}"), f"{k} 椒盐密度", 0.0, 0.8, params.SALT_PEPPER_AMOUNT
                ),
                "salt_ratio": _parse_bounded_float(
                    request.POST.get(f"salt_ratio_{k}"), f"{k} 白点占比", 0.0, 1.0, params.SALT_PEPPER_RATIO
                ),
                "peak": _parse_bounded_float(
                    request.POST.get(f"peak_{k}"), f"{k} 泊松峰值 peak", 1.0, 500.0, params.POISSON_PEAK
                ),
                "speckle_sigma": _parse_bounded_float(
                    request.POST.get(f"speckle_sigma_{k}"), f"{k} 斑点标准差", 0.0, 2.0, params.SPECKLE_SIGMA
                ),
                "blur_sigma": _parse_bounded_float(
                    request.POST.get(f"blur_sigma_{k}"), f"{k} 模糊核 σ_b", 0.0, 10.0, params.BLUR_SIGMA
                ),
                "seed": _parse_bounded_int(
                    request.POST.get(f"seed_{k}"), f"{k} 随机种子", 0, 2_147_483_647, params.SYNTHETIC_SEED
                ),
            }
            if scene:
                entry["scene"] = scene
            per_image[k] = entry
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("staff_dashboard")

    setting.degradation_overrides = {"crop_size": crop_size, "images": per_image}
    setting.save(update_fields=["degradation_overrides", "updated_at"])

    if action == "save_only":
        messages.success(
            request,
            "去噪退化参数已保存。点击「保存并重新生成题目图」后才会更新输入图、参考图与基线。",
        )
        return redirect("staff_dashboard")

    try:
        summary = data_prep.regenerate_denoise_from_staff(
            rescore_existing=rescore_existing
        )
    except data_prep.DataPrepError as exc:
        messages.error(request, f"参数已保存，但生成题目图失败：{exc}")
        return redirect("staff_dashboard")

    parts = [
        f"{r['key']}（{r['description']}，初始 PSNR {r['initial_psnr']:.2f} dB）"
        for r in summary["results"]
        if not r.get("skipped")
    ]
    msg = "已更新退化参数并生成题目图：" + "；".join(parts) + f"；已重算 {summary['baseline_count']} 条去噪基线。"
    if rescore_existing:
        msg += f" 已有学生提交重算：成功 {summary['rescored_ok']}，失败 {summary['rescored_fail']}。"
    messages.success(request, msg)
    return redirect("staff_dashboard")




@staff_member_required
@require_POST
def staff_energy(request: HttpRequest):
    """更新防作弊像素能量预警阈值，并按需补算/重算全部去噪提交的能量统计。"""
    config = load_config()
    setting = AppSetting.get()
    action = request.POST.get("action", "save")

    try:
        threshold = _parse_bounded_float(
            request.POST.get("energy_threshold_pct"),
            "能量误差预警阈值(%)",
            0.1,
            100.0,
            params.ENERGY_ERR_THRESHOLD_PCT,
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("staff_dashboard")

    mode = (request.POST.get("energy_check_mode") or "energy").strip().lower()
    if mode not in energy_metric.CHECK_MODES:
        messages.error(request, "能量检测主口径无效。")
        return redirect("staff_dashboard")

    setting.energy_threshold_pct = threshold
    setting.energy_check_mode = mode
    setting.save(update_fields=["energy_threshold_pct", "energy_check_mode", "updated_at"])

    if action == "recompute":
        denoise = config.task("denoise")
        if denoise is None:
            messages.error(request, "配置中没有去噪任务。")
            return redirect("staff_dashboard")
        ok, fail = scoring.backfill_energy_stats(denoise)
        messages.success(
            request,
            f"已保存能量预警设置（{energy_metric.CHECK_MODES[mode]}，阈值 {threshold:g}%），"
            f"并重算去噪提交能量：成功 {ok} 条，失败 {fail} 条。",
        )
    else:
        messages.success(
            request,
            f"能量预警设置已保存（{energy_metric.CHECK_MODES[mode]}，阈值 {threshold:g}%）。",
        )
    return redirect("staff_dashboard")


@staff_member_required
@require_POST
def staff_allocate(request: HttpRequest):
    config = load_config()
    slug = request.POST.get("task", "")
    if slug in {"", "all"}:
        targets = config.review_tasks()
        if not targets:
            messages.error(request, "配置中没有开放互评的任务。")
            return redirect("staff_dashboard")
    else:
        target = config.task(slug)
        if target is None or not config.peer_review.for_task(slug).enabled:
            messages.error(request, "该任务未开放互评。")
            return redirect("staff_dashboard")
        targets = [target]

    replace = request.POST.get("mode", "replace") != "incremental"
    lines, problems = [], []
    for task in targets:
        try:
            summary = reviews.allocate_reviews(task, replace=replace)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        lines.append(
            f"{task.name}：生成 {summary['assignments']} 条任务，覆盖 {summary['reviewers']} 位学生，"
            f"每人 {summary['per_student']} 份，每张图平均被评 {summary['coverage']['mean']} 次"
            f"（最少 {summary['coverage']['min']} 次）"
        )
        problems.extend(summary["issues"][:3])

    if lines:
        messages.success(request, "；".join(lines) + "。")
    if problems:
        messages.warning(request, "检查提示：" + "；".join(problems[:5]))

    # 分配完成后顺手刷新主观榜，教师无需再点一次
    if lines:
        for task in targets:
            try:
                leaderboard.refresh_subjective(task)
            except Exception:  # noqa: BLE001 - 没有投票时排序为空是正常的
                logger.exception("refresh_subjective failed task=%s", task.slug)
    return redirect("staff_dashboard")


@staff_member_required
@require_POST
def staff_refresh_subjective(request: HttpRequest):
    """重算两类排名快照：客观排名（按指标）+ 主观排名（Bradley–Terry 重拟合）。"""
    config = load_config()
    subjective = []
    for task in config.review_tasks():
        count = leaderboard.refresh_subjective(task)
        subjective.append(f"{task.short_name} {count} 条")
    objective = leaderboard.refresh_all_objective()

    parts = []
    if objective:
        parts.append("客观 " + "、".join(f"{k} {v} 条" for k, v in objective.items()))
    if subjective:
        parts.append("主观（Bradley–Terry）" + "、".join(subjective))
    if parts:
        messages.success(request, "已重算排名快照：" + "；".join(parts) + "。")
    else:
        messages.error(request, "配置中没有可用任务，未重算排名。")
    return redirect("staff_dashboard")


@staff_member_required
@require_POST
def staff_settings(request: HttpRequest):
    """教师面板的参数设置：互评份数、总排名权重与注册开关。"""
    config = load_config()
    setting = AppSetting.get()
    section = request.POST.get("section")

    if section == "review":
        counts: Dict[str, int] = {}
        details: List[str] = []
        for task in config.review_tasks():
            n_images = max(1, len(task.images))
            raw_per_img = request.POST.get(f"per_image_{task.slug}")
            raw_total = request.POST.get(f"count_{task.slug}")
            if raw_per_img is not None and raw_per_img != "":
                try:
                    per_img = int(raw_per_img)
                except (TypeError, ValueError):
                    messages.error(request, f"{task.name}的每题份数必须是整数。")
                    return redirect("staff_dashboard")
                if per_img < 0 or per_img > 100:
                    messages.error(request, f"{task.name}的每题份数需在 0–100 之间。")
                    return redirect("staff_dashboard")
                total_val = per_img * n_images
                counts[task.slug] = total_val
                details.append(f"{task.short_name}每题 {per_img} 份（每人共 {total_val} 份）")
            elif raw_total is not None and raw_total != "":
                try:
                    value = int(raw_total)
                except (TypeError, ValueError):
                    messages.error(request, f"{task.name}的份数必须是整数。")
                    return redirect("staff_dashboard")
                if value < 0 or value > 200:
                    messages.error(request, f"{task.name}的份数需在 0–200 之间。")
                    return redirect("staff_dashboard")
                counts[task.slug] = value
                details.append(f"{task.short_name}每人共 {value} 份")
        setting.review_counts = counts
        setting.save(update_fields=["review_counts", "updated_at"])
        messages.success(
            request,
            "评价份数已保存：" + ("、".join(details) if details else "未变更")
            + "。修改份数后请重新分配对应任务的互评。",
        )

    elif section == "total":
        raw: Dict[str, float] = {}
        labels = {"denoise": "去噪客观", "decolor": "去色客观", "subjective": "主观综合"}
        for key, label in labels.items():
            text = (request.POST.get(f"w_{key}") or "").strip()
            try:
                value = float(text)
            except (TypeError, ValueError):
                messages.error(request, f"{label}权重必须是数字。")
                return redirect("staff_dashboard")
            if value < 0 or value > 100:
                messages.error(request, f"{label}权重需在 0–100 之间。")
                return redirect("staff_dashboard")
            raw[key] = value
        if sum(raw.values()) <= 0:
            messages.error(request, "三项权重之和必须大于 0，否则无法计算总排名。")
            return redirect("staff_dashboard")
        mode = request.POST.get("total_normalize", "score")
        if mode not in leaderboard.TOTAL_MODES:
            mode = "score"
        setting.total_weights = raw
        setting.total_normalize = mode
        setting.save(update_fields=["total_weights", "total_normalize", "updated_at"])

        weights = leaderboard.total_settings()[0]
        messages.success(
            request,
            "总排名权重已保存："
            + "、".join(f"{labels[k]} {v * 100:.1f}%" for k, v in weights.items())
            + f"（{leaderboard.TOTAL_MODES[mode]}）。",
        )

    elif section == "registration":
        setting.registration_open = request.POST.get("registration_open") == "on"
        setting.save(update_fields=["registration_open", "updated_at"])
        messages.success(
            request,
            "已开放自助注册，学生可用学号在注册页自建账号。"
            if setting.registration_open
            else "已关闭自助注册，注册页不再接受新账号。",
        )

    elif section == "schedule":
        if request.POST.get("schedule_action") == "reset":
            setting.submission_open = None
            setting.submission_close = None
            setting.review_open = None
            setting.review_close = None
            setting.save(
                update_fields=[
                    "submission_open", "submission_close",
                    "review_open", "review_close", "updated_at",
                ]
            )
            messages.success(request, "已清除赛程覆盖，恢复 config/competition.yaml 默认时间。")
            return redirect("staff_dashboard")

        tz = ZoneInfo(config.timezone)

        def parse_dt(field: str, label: str):
            raw = (request.POST.get(field) or "").strip()
            if not raw:
                return None
            try:
                dt = datetime.fromisoformat(raw)
            except ValueError as exc:
                raise ValueError(f"{label}格式无效。") from exc
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt

        try:
            s_open = parse_dt("submission_open", "开放提交时间")
            s_close = parse_dt("submission_close", "截止提交时间")
            r_open = parse_dt("review_open", "开放互评时间")
            r_close = parse_dt("review_close", "截止互评时间")
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("staff_dashboard")

        if s_open and s_close and s_open >= s_close:
            messages.error(request, "截止提交时间必须晚于开放提交时间。")
            return redirect("staff_dashboard")
        if r_open and r_close and r_open >= r_close:
            messages.error(request, "截止互评时间必须晚于开放互评时间。")
            return redirect("staff_dashboard")

        setting.submission_open = s_open
        setting.submission_close = s_close
        setting.review_open = r_open
        setting.review_close = r_close
        setting.save(
            update_fields=[
                "submission_open", "submission_close",
                "review_open", "review_close", "updated_at",
            ]
        )
        messages.success(request, "赛程时间已更新并立即生效。")

    else:
        messages.error(request, "未知的设置项。")

    return redirect("staff_dashboard")


@staff_member_required
@require_GET
def export_scores(request: HttpRequest):
    csv_text = export_service.scores_csv()
    resp = HttpResponse(csv_text, content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="dip_scores.csv"'
    return resp


@staff_member_required
@require_GET
def export_submissions(request: HttpRequest):
    buffer = export_service.submissions_zip()
    resp = HttpResponse(buffer.getvalue(), content_type="application/zip")
    resp["Content-Disposition"] = 'attachment; filename="dip_final_submissions.zip"'
    return resp


@staff_member_required
@require_GET
def staff_gallery(request: HttpRequest):
    """课堂讲评用：每个任务展示排名最高与最低的最终作品。"""
    config = load_config()
    sections = []
    for task in config.tasks:
        rows, _, _ = leaderboard.objective_rows(task)
        if len(rows) < 2:
            continue
        picked = [(rows[0], "best"), (rows[-1], "worst")]
        if len(rows) >= 4:
            picked.append((rows[1], "best"))
            picked.append((rows[-2], "worst"))
        cards = []
        for row, kind in picked:
            subs = {
                s.image_key: s
                for s in Submission.objects.filter(
                    student=row.student, task=task.slug, is_final=True
                )
            }
            cards.append({"row": row, "subs": subs, "kind": kind})
        sections.append({"task": task, "cards": cards})
    return render_page(request, "gallery.html", {"config": config, "sections": sections})
