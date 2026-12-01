"""退化算子：从干净图构造比赛用的输入图。

全部是纯数组 / 纯图像运算，不读写磁盘、不依赖 Django。
`prepare_data` 命令与教师面板只负责找到源图、调用这里的函数、把结果写成 PNG。

去噪任务支持的退化（对应 yaml / 教师面板的 `degradation.kind`）：

    real          真实噪声：源数据自带 (noisy, clean) 成对图，只做同框裁切
    gaussian      合成高斯：Y = clip(X + N(0, σ²), 0, 255)
    salt_pepper   椒盐噪声：随机 proportion=amount 的像素置为 255（盐）或 0（椒）
    poisson       泊松散粒：Y = clip(Poisson(X/255 · peak) / peak · 255, 0, 255)
    speckle       乘性斑点：Y = clip(X · (1 + N(0, σ_s²)), 0, 255)
    gaussian_sp   混合噪声：先加高斯噪声，再叠加椒盐噪声
    blur_gaussian 模糊加噪：先高斯模糊，再加高斯噪声
    none          无退化：彩色原图直接作为输入（去色任务），参考图就是它自己

裁切策略 `texture_crop_box` 在干净图上找梯度能量最高的方形窗口，
让题目尽量包含边缘、文字与纹理，而不是大片平坦天空。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter

from competition.research import params


@dataclass(frozen=True)
class DegradationSpec:
    kind: str
    label: str
    formula: str
    params_used: Tuple[str, ...]


DEGRADATION_SPECS: Tuple[DegradationSpec, ...] = (
    DegradationSpec(
        "real",
        "SIDD 真实噪声",
        "源数据自带 NOISY / GT 成对裁切（不人工加噪）",
        (),
    ),
    DegradationSpec(
        "gaussian",
        "高斯白噪声",
        "Y = clip(X + N(0, σ²), 0, 255)",
        ("sigma", "seed"),
    ),
    DegradationSpec(
        "salt_pepper",
        "椒盐噪声",
        "随机抽取 amount 比例像素置为 255（盐）或 0（椒）",
        ("amount", "salt_ratio", "seed"),
    ),
    DegradationSpec(
        "poisson",
        "泊松散粒噪声",
        "Y = clip(Poisson(X/255 · peak) / peak · 255, 0, 255)",
        ("peak", "seed"),
    ),
    DegradationSpec(
        "speckle",
        "乘性斑点噪声",
        "Y = clip(X · (1 + N(0, σ_s²)), 0, 255)",
        ("speckle_sigma", "seed"),
    ),
    DegradationSpec(
        "gaussian_sp",
        "高斯 + 椒盐混合",
        "先叠加高斯噪声 N(0, σ²)，再叠加椒盐脉冲噪声",
        ("sigma", "amount", "salt_ratio", "seed"),
    ),
    DegradationSpec(
        "blur_gaussian",
        "高斯模糊 + 高斯噪声",
        "先用 σ_b 高斯核模糊，再叠加高斯噪声 N(0, σ²)",
        ("blur_sigma", "sigma", "seed"),
    ),
)

DENOISE_KINDS: Dict[str, DegradationSpec] = {s.kind: s for s in DEGRADATION_SPECS}


def texture_crop_box(image: Image.Image, size: int, scale: int = 4) -> Tuple[int, int]:
    """在 image 上找 size×size 内梯度能量最高的位置，返回原图坐标 (left, top)。

    为了快，先把图缩到 1/scale 再滑窗；梯度用前向差分近似 |∂x g| + |∂y g|，
    窗口能量用积分图 O(1) 求，避免逐窗口重算。
    """
    small = image.convert("L").resize(
        (max(1, image.width // scale), max(1, image.height // scale))
    )
    g = np.asarray(small, dtype=np.float32)
    gx = np.abs(np.diff(g, axis=1, prepend=g[:, :1]))
    gy = np.abs(np.diff(g, axis=0, prepend=g[:1, :]))
    energy = gx + gy

    win = max(8, size // scale)
    if g.shape[0] <= win or g.shape[1] <= win:
        return 0, 0

    integral = np.zeros((energy.shape[0] + 1, energy.shape[1] + 1), dtype=np.float64)
    integral[1:, 1:] = energy.cumsum(axis=0).cumsum(axis=1)

    def window_sum(y: int, x: int) -> float:
        return float(
            integral[y + win, x + win] - integral[y, x + win]
            - integral[y + win, x] + integral[y, x]
        )

    best_score, best_x, best_y = -1.0, 0, 0
    step = max(8, win // 4)
    for y in range(0, g.shape[0] - win + 1, step):
        for x in range(0, g.shape[1] - win + 1, step):
            score = window_sum(y, x)
            if score > best_score:
                best_score, best_x, best_y = score, x, y

    left = min(best_x * scale, max(0, g.shape[1] * scale - size))
    top = min(best_y * scale, max(0, g.shape[0] * scale - size))
    return left, top


def crop_square(image: Image.Image, box: Tuple[int, int], size: int) -> np.ndarray:
    """按 (left, top) 裁出 size×size 的 RGB uint8 数组，越界时贴边裁。"""
    left = min(max(0, box[0]), max(0, image.width - size))
    top = min(max(0, box[1]), max(0, image.height - size))
    return np.asarray(
        image.convert("RGB").crop((left, top, left + size, top + size)), dtype=np.uint8
    )


def gaussian_noise(
    clean: np.ndarray, sigma: Optional[float] = None, seed: Optional[int] = None
) -> np.ndarray:
    """Y = clip(X + N(0, σ²), 0, 255)，返回 uint8。

    σ 与像素值同尺度（0–255）。同一 clean、σ、seed 必得同一结果，
    保证 D02 这类合成噪声图可复现。
    """
    sigma = params.SYNTHETIC_SIGMA if sigma is None else float(sigma)
    seed = params.SYNTHETIC_SEED if seed is None else int(seed)
    rng = np.random.default_rng(seed)
    x = clean.astype(np.float64)
    noisy = np.clip(x + rng.normal(0.0, sigma, x.shape), 0, 255)
    return np.round(noisy).astype(np.uint8)


def salt_pepper_noise(
    clean: np.ndarray,
    amount: Optional[float] = None,
    salt_ratio: Optional[float] = None,
    seed: Optional[int] = None,
) -> np.ndarray:
    """椒盐（脉冲）噪声：以像素为单位随机置为纯白 (255) 或纯黑 (0)。"""
    amount = params.SALT_PEPPER_AMOUNT if amount is None else float(amount)
    salt_ratio = params.SALT_PEPPER_RATIO if salt_ratio is None else float(salt_ratio)
    seed = params.SYNTHETIC_SEED if seed is None else int(seed)
    amount = max(0.0, min(1.0, amount))
    salt_ratio = max(0.0, min(1.0, salt_ratio))

    out = clean.copy()
    if amount <= 0.0:
        return out
    rng = np.random.default_rng(seed)
    h, w = out.shape[:2]
    draw = rng.random((h, w))
    salt_thresh = amount * salt_ratio
    out[draw < salt_thresh] = 255
    out[(draw >= salt_thresh) & (draw < amount)] = 0
    return out


def poisson_noise(
    clean: np.ndarray, peak: Optional[float] = None, seed: Optional[int] = None
) -> np.ndarray:
    """泊松散粒噪声：Y = clip(Poisson(X/255 · peak) / peak · 255, 0, 255)。"""
    peak = params.POISSON_PEAK if peak is None else max(1e-3, float(peak))
    seed = params.SYNTHETIC_SEED if seed is None else int(seed)
    rng = np.random.default_rng(seed)
    lam = np.maximum(clean.astype(np.float64) / 255.0, 0.0) * peak
    noisy = np.clip((rng.poisson(lam) / peak) * 255.0, 0.0, 255.0)
    return np.round(noisy).astype(np.uint8)


def speckle_noise(
    clean: np.ndarray, speckle_sigma: Optional[float] = None, seed: Optional[int] = None
) -> np.ndarray:
    """乘性斑点噪声：Y = clip(X · (1 + N(0, σ_s²)), 0, 255)。"""
    speckle_sigma = params.SPECKLE_SIGMA if speckle_sigma is None else float(speckle_sigma)
    seed = params.SYNTHETIC_SEED if seed is None else int(seed)
    rng = np.random.default_rng(seed)
    x = clean.astype(np.float64)
    noisy = np.clip(x * (1.0 + rng.normal(0.0, speckle_sigma, x.shape)), 0.0, 255.0)
    return np.round(noisy).astype(np.uint8)


def gaussian_blur(clean: np.ndarray, blur_sigma: Optional[float] = None) -> np.ndarray:
    """空间高斯模糊（仅在空间维度滤波，不跨通道混色）。"""
    blur_sigma = params.BLUR_SIGMA if blur_sigma is None else float(blur_sigma)
    if blur_sigma <= 0:
        return clean.copy()
    x = clean.astype(np.float64)
    sigma = (blur_sigma, blur_sigma, 0.0) if x.ndim == 3 else (blur_sigma, blur_sigma)
    blurred = np.clip(gaussian_filter(x, sigma=sigma), 0.0, 255.0)
    return np.round(blurred).astype(np.uint8)


def apply_degradation(
    clean: np.ndarray, spec: Dict[str, Any], noisy_real: Optional[np.ndarray] = None
) -> np.ndarray:
    """按退化声明对干净图像施加算子，返回 uint8 结果。"""
    kind = str(spec.get("kind", "") or "").strip().lower()
    seed = int(spec.get("seed", params.SYNTHETIC_SEED))

    if kind == "real":
        if noisy_real is None:
            raise ValueError("real 退化需要提供源数据自带的含噪图像。")
        return noisy_real
    if kind == "none":
        return identity(clean)
    if kind == "gaussian":
        return gaussian_noise(clean, sigma=spec.get("sigma"), seed=seed)
    if kind == "salt_pepper":
        return salt_pepper_noise(
            clean, amount=spec.get("amount"), salt_ratio=spec.get("salt_ratio"), seed=seed
        )
    if kind == "poisson":
        return poisson_noise(clean, peak=spec.get("peak"), seed=seed)
    if kind == "speckle":
        return speckle_noise(clean, speckle_sigma=spec.get("speckle_sigma"), seed=seed)
    if kind == "gaussian_sp":
        step1 = gaussian_noise(clean, sigma=spec.get("sigma"), seed=seed)
        return salt_pepper_noise(
            step1, amount=spec.get("amount"), salt_ratio=spec.get("salt_ratio"), seed=seed + 1
        )
    if kind == "blur_gaussian":
        step1 = gaussian_blur(clean, blur_sigma=spec.get("blur_sigma"))
        return gaussian_noise(step1, sigma=spec.get("sigma"), seed=seed)
    raise ValueError(f"不支持的退化类型：{kind or '空'}")


def describe_degradation(spec: Dict[str, Any]) -> str:
    """生成给学生与教师查看的一句话退化说明。"""
    kind = str(spec.get("kind", "") or "").strip().lower()
    if kind == "real":
        return "SIDD 手机真实噪声（原始成对裁切）"
    if kind == "gaussian":
        sigma = float(spec.get("sigma", params.SYNTHETIC_SIGMA))
        return f"合成高斯白噪声 σ={sigma:g}/255"
    if kind == "salt_pepper":
        amount = float(spec.get("amount", params.SALT_PEPPER_AMOUNT)) * 100.0
        ratio = float(spec.get("salt_ratio", params.SALT_PEPPER_RATIO)) * 100.0
        return f"椒盐噪声 密度 {amount:g}%（白点占比 {ratio:g}%）"
    if kind == "poisson":
        peak = float(spec.get("peak", params.POISSON_PEAK))
        return f"泊松散粒噪声 peak={peak:g}"
    if kind == "speckle":
        sigma_s = float(spec.get("speckle_sigma", params.SPECKLE_SIGMA))
        return f"乘性斑点噪声 σ_s={sigma_s:g}"
    if kind == "gaussian_sp":
        sigma = float(spec.get("sigma", params.SYNTHETIC_SIGMA))
        amount = float(spec.get("amount", params.SALT_PEPPER_AMOUNT)) * 100.0
        return f"高斯噪声 σ={sigma:g}/255 + 椒盐 {amount:g}%"
    if kind == "blur_gaussian":
        blur_sigma = float(spec.get("blur_sigma", params.BLUR_SIGMA))
        sigma = float(spec.get("sigma", params.SYNTHETIC_SIGMA))
        return f"高斯模糊 σ_b={blur_sigma:g} + 高斯噪声 σ={sigma:g}/255"
    if kind == "none":
        return "原始彩色图像"
    return kind or "未配置"


def degradation_choices() -> List[Dict[str, Any]]:
    """供前端表单渲染的退化算子元数据列表。"""
    return [
        {
            "kind": s.kind,
            "label": s.label,
            "formula": s.formula,
            "params": list(s.params_used),
        }
        for s in DEGRADATION_SPECS
    ]


def identity(image: np.ndarray) -> np.ndarray:
    """无退化：原样返回。去色任务的输入图就是彩色原图本身。"""
    return image


def psnr_of_pair(a: np.ndarray, b: np.ndarray) -> float:
    """两张 uint8 图的 PSNR，只用于数据准备时的自检输出（不参与评分）。"""
    mse = np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2)
    return 99.0 if mse == 0 else float(10 * np.log10(255.0 ** 2 / mse))
