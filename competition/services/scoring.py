"""把一张已保存的结果图评分，并把指标与像素能量统计写回提交记录。

指标怎么算不在这里 —— 见 `competition/research/evaluators.py`（任务 → 指标族）
与 `competition/research/params.py`（阈值、窗口、种子）。
本模块只负责「调用 → 成功写回 / 失败留痕」。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Tuple

from django.utils import timezone

from competition.config import TaskSpec
from competition.models import Submission
from competition.research import evaluators

logger = logging.getLogger(__name__)


def score_submission(submission: Submission, task: TaskSpec) -> Dict[str, float]:
    """对已保存的提交评分并统计像素能量，异常写入 score_error。"""
    path = Path(submission.file.path)
    try:
        metrics = evaluators.evaluate(task, submission.image_key, path)
    except Exception as exc:  # noqa: BLE001 - 评分失败必须留痕而不是 500
        submission.score_error = str(exc)[:200]
        submission.scored_at = timezone.now()
        submission.save(update_fields=["score_error", "scored_at"])
        logger.warning("评分失败 submission=%s: %s", submission.pk, exc)
        return {}

    try:
        energy_stats = evaluators.evaluate_energy(task, submission.image_key, path)
    except Exception as exc:  # noqa: BLE001 - 能量统计失败不阻断正常评分
        logger.warning("能量检测失败 submission=%s: %s", submission.pk, exc)
        energy_stats = {}

    submission.metrics = metrics
    submission.rank_value = metrics.get(task.ranking_metric)
    submission.energy_stats = energy_stats
    submission.score_error = ""
    submission.scored_at = timezone.now()
    submission.save(
        update_fields=["metrics", "rank_value", "energy_stats", "score_error", "scored_at"]
    )
    return metrics


def backfill_energy_stats(task: TaskSpec) -> Tuple[int, int]:
    """为指定任务的所有已有提交（含基线）补算或重算像素能量统计。"""
    ok, fail = 0, 0
    for sub in Submission.objects.filter(task=task.slug).iterator():
        try:
            stats = evaluators.evaluate_energy(
                task, sub.image_key, Path(sub.file.path)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("补算能量失败 submission=%s: %s", sub.pk, exc)
            fail += 1
            continue
        if stats:
            Submission.objects.filter(pk=sub.pk).update(energy_stats=stats)
            ok += 1
        else:
            fail += 1
    return ok, fail
