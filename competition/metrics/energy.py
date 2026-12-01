"""像素能量与像素值和对比（防作弊检测）。

对去噪任务的每份提交，同时计算三张图的像素值和（ΣI）与平方能量和（ΣI²）：
    1. 真实参考图（ground truth）
    2. 退化 / 带噪声输入图（noisy input）
    3. 学生算法处理后的结果图（output）

通过比较结果图与真实参考图的相对误差，识别可能由大模型重绘导致的整体亮度、色调或能量异常偏移。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np

from competition.imaging import load_rgb_u8
from competition.research import params

CHECK_MODES: Dict[str, str] = {
    "energy": "按平方能量（ΣI²）相对误差",
    "sum": "按像素值和（ΣI）相对误差",
    "both": "平方能量或像素值和任一超限",
}


def pixel_stats(image: np.ndarray) -> Tuple[float, float]:
    """返回单张图像的 (像素值和 ΣI, 像素平方能量和 ΣI²)。"""
    arr = np.asarray(image, dtype=np.float64)
    pixel_sum = float(arr.sum())
    pixel_energy = float(np.square(arr).sum())
    return pixel_sum, pixel_energy


def _rel_err_pct(value: float, ref: float) -> float:
    if ref <= 0.0:
        return 0.0 if value <= 0.0 else 100.0
    return abs(value - ref) / ref * 100.0


def evaluate_denoise_energy(
    gt_path: Path | str,
    noisy_path: Path | str,
    result_path: Path | str,
) -> Dict[str, float]:
    """计算真实图、退化带噪图、结果图三者的像素值和与平方能量，并返回相对误差(%)。"""
    gt_arr = load_rgb_u8(gt_path)
    noisy_arr = load_rgb_u8(noisy_path)
    out_arr = load_rgb_u8(result_path)

    sum_gt, energy_gt = pixel_stats(gt_arr)
    sum_noisy, energy_noisy = pixel_stats(noisy_arr)
    sum_out, energy_out = pixel_stats(out_arr)

    return {
        "sum_gt": round(sum_gt, 2),
        "sum_noisy": round(sum_noisy, 2),
        "sum_out": round(sum_out, 2),
        "energy_gt": round(energy_gt, 2),
        "energy_noisy": round(energy_noisy, 2),
        "energy_out": round(energy_out, 2),
        "sum_err_pct": round(_rel_err_pct(sum_out, sum_gt), 4),
        "energy_err_pct": round(_rel_err_pct(energy_out, energy_gt), 4),
    }


def is_energy_anomaly(
    stats: Optional[Dict[str, Any]],
    threshold_pct: float = params.ENERGY_ERR_THRESHOLD_PCT,
    check_mode: str = "energy",
) -> bool:
    """判断一份能量统计是否超过教师设定的预警阈值。"""
    if not stats:
        return False
    mode = (check_mode or "energy").strip().lower()
    energy_err = stats.get("energy_err_pct")
    sum_err = stats.get("sum_err_pct")

    energy_hit = isinstance(energy_err, (int, float)) and float(energy_err) > threshold_pct
    sum_hit = isinstance(sum_err, (int, float)) and float(sum_err) > threshold_pct

    if mode == "sum":
        return sum_hit
    if mode == "both":
        return energy_hit or sum_hit
    return energy_hit

