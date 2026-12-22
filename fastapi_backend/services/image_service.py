import gc
import os
import uuid

import cv2
import numpy as np
from fastapi import Request, UploadFile
from fastapi.concurrency import run_in_threadpool

from services.ai_models import (
    get_subject_mask,
    remove_background_neural,
    run_animegan,
)
from services.math_filters import (
    aces_filmic_tonemap,
    flow_aligned_graphite_hatching,
    generalized_kuwahara_oil,
    guided_filter_color,
    laplacian_pyramid_enhance,
)

UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Cap processing dimension so high-res phone photos don't exceed 512MB RAM limits (e.g. Render Free Tier)
MAX_PROCESS_DIM = 1600

_FACE_CASCADE = None


def _get_face_cascade():
    global _FACE_CASCADE
    if _FACE_CASCADE is None:
        cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
        if os.path.exists(cascade_path):
            _FACE_CASCADE = cv2.CascadeClassifier(cascade_path)
    return _FACE_CASCADE


# ---------------------------------------------------------------------------
# Reusable Mathematical & Artistic Image Processing Helpers
# ---------------------------------------------------------------------------

def _to_float(img_bgr: np.ndarray) -> np.ndarray:
    return img_bgr.astype(np.float32) / 255.0


def _to_uint8(img_f: np.ndarray) -> np.ndarray:
    return np.clip(img_f * 255.0, 0, 255).astype(np.uint8)


def _screen_blend(base_f: np.ndarray, glow_f: np.ndarray) -> np.ndarray:
    """Optical screen blend: brightens highlights without clipping harshly."""
    return 1.0 - (1.0 - np.clip(base_f, 0.0, 1.0)) * (1.0 - np.clip(glow_f, 0.0, 1.0))


def _xdog_edges(
    gray_u8: np.ndarray,
    sigma: float = 0.9,
    k: float = 1.6,
    gamma: float = 0.98,
    eps: float = -0.02,
    phi: float = 12.0,
) -> np.ndarray:
    """
    Extended Difference of Gaussians (XDoG) for clean, smooth comic/anime ink lines
    without the noisy speckle artifacts of adaptiveThreshold.
    Returns float32 mask in [0.0, 1.0] where 0.0 = black ink line, 1.0 = white/paper.
    """
    g_f = gray_u8.astype(np.float32) / 255.0
    g1 = cv2.GaussianBlur(g_f, (0, 0), sigma)
    g2 = cv2.GaussianBlur(g_f, (0, 0), sigma * k)
    dog = g1 - gamma * g2
    edges = np.where(dog >= eps, 1.0, 1.0 + np.tanh(phi * (dog - eps)))
    return np.clip(edges, 0.0, 1.0).astype(np.float32)


def _boost_vibrance_and_saturation(
    img_bgr: np.ndarray, sat_scale: float = 1.25, val_scale: float = 1.04, val_bias: float = 4.0
) -> np.ndarray:
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    # Vibrance: boost lower-saturation pixels more than already-saturated ones
    sat_norm = hsv[:, :, 1] / 255.0
    adaptive_boost = 1.0 + (sat_scale - 1.0) * (1.0 - 0.55 * sat_norm)
    hsv[:, :, 1] = np.clip(hsv[:, :, 1] * adaptive_boost, 0, 255)
    hsv[:, :, 2] = np.clip(hsv[:, :, 2] * val_scale + val_bias, 0, 255)
    return cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)


def _split_tone(
    img_f: np.ndarray,
    shadow_bgr: tuple[float, float, float],
    highlight_bgr: tuple[float, float, float],
    shadow_strength: float = 0.35,
    highlight_strength: float = 0.35,
) -> np.ndarray:
    """Smooth luminance-based shadow & highlight color grading."""
    lum = (0.114 * img_f[:, :, 0] + 0.587 * img_f[:, :, 1] + 0.299 * img_f[:, :, 2])[:, :, np.newaxis]
    shadow_mask = np.clip((0.55 - lum) / 0.55, 0.0, 1.0) ** 1.5
    high_mask = np.clip((lum - 0.45) / 0.55, 0.0, 1.0) ** 1.5

    s_color = np.array(shadow_bgr, dtype=np.float32).reshape(1, 1, 3)
    h_color = np.array(highlight_bgr, dtype=np.float32).reshape(1, 1, 3)

    graded = img_f * (1.0 - shadow_strength * shadow_mask) + s_color * (shadow_strength * shadow_mask)
    graded = graded * (1.0 - highlight_strength * high_mask) + h_color * (highlight_strength * high_mask)
    return np.clip(graded, 0.0, 1.0)


def _filmic_s_curve(img_f: np.ndarray, strength: float = 5.0, matte_lift: float = 0.0) -> np.ndarray:
    """Smooth sigmoid contrast curve with optional matte black lift."""
    mid = 0.5
    sig = 1.0 / (1.0 + np.exp(-strength * (img_f - mid)))
    s_min = 1.0 / (1.0 + np.exp(-strength * (0.0 - mid)))
    s_max = 1.0 / (1.0 + np.exp(-strength * (1.0 - mid)))
    curved = (sig - s_min) / (s_max - s_min)
    if matte_lift > 0.0:
        curved = curved * (1.0 - matte_lift) + matte_lift
    return np.clip(curved, 0.0, 1.0)


def _add_vignette(img_f: np.ndarray, strength: float = 0.35) -> np.ndarray:
    rows, cols = img_f.shape[:2]
    y_idx, x_idx = np.ogrid[:rows, :cols]
    dist = np.sqrt(((y_idx - rows / 2.0) / (rows / 2.0)) ** 2 + ((x_idx - cols / 2.0) / (cols / 2.0)) ** 2)
    mask = np.clip(1.0 - (dist ** 1.8) * (strength * 0.55), 0.25, 1.0).astype(np.float32)
    return np.clip(img_f * mask[:, :, np.newaxis], 0.0, 1.0)


def _procedural_grain(shape: tuple[int, int], strength: float = 0.035, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    h, w = shape
    # Generate slightly coarser film grain at half-res and upsample for organic look
    small = rng.normal(0.0, strength, (max(1, h // 2), max(1, w // 2), 1)).astype(np.float32)
    grain = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    if grain.ndim == 2:
        grain = grain[:, :, np.newaxis]
    return grain


def _mean_shift_smooth(img_bgr: np.ndarray, sp: int = 12, sr: int = 28) -> np.ndarray:
    """Fast pyramid mean-shift filtering (runs at <= 720px then upscales for speed & memory)."""
    h, w = img_bgr.shape[:2]
    max_dim = 720
    scale = min(1.0, max_dim / float(max(h, w)))
    if scale < 1.0:
        small = cv2.resize(img_bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        shifted = cv2.pyrMeanShiftFiltering(small, sp=sp, sr=sr)
        return cv2.resize(shifted, (w, h), interpolation=cv2.INTER_LINEAR)
    return cv2.pyrMeanShiftFiltering(img_bgr, sp=sp, sr=sr)


def _kuwahara_oil(img_bgr: np.ndarray, radius: int = 4) -> np.ndarray:
    """
    Fast vectorized 4-quadrant Kuwahara filter for authentic painterly oil brushstrokes
    without harsh emboss/outline artifacts.
    """
    img_f = img_bgr.astype(np.float32) / 255.0
    pad = radius
    padded = cv2.copyMakeBorder(img_f, pad, pad, pad, pad, cv2.BORDER_REFLECT)
    padded_sq = padded * padded

    h, w = img_bgr.shape[:2]
    k = radius + 1
    area = float(k * k)

    # Compute box sums on padded image; slice each of the 4 quadrants around (y, x)
    box_mean = cv2.boxFilter(padded, -1, (k, k), normalize=False) / area
    box_sq = cv2.boxFilter(padded_sq, -1, (k, k), normalize=False) / area

    # Center offsets for the 4 quadrants in the padded+boxFilter coordinate frame
    r = radius
    slices = [
        (slice(0, h), slice(0, w)),          # top-left
        (slice(0, h), slice(r, r + w)),      # top-right
        (slice(r, r + h), slice(0, w)),      # bottom-left
        (slice(r, r + h), slice(r, r + w)),  # bottom-right
    ]

    means = []
    vars_ = []
    for sy, sx in slices:
        m = box_mean[sy, sx]
        v = np.maximum(box_sq[sy, sx] - m * m, 0.0)
        # Luminance-weighted variance across channels
        v_sum = v[:, :, 0] * 0.114 + v[:, :, 1] * 0.587 + v[:, :, 2] * 0.299
        means.append(m)
        vars_.append(v_sum)

    var_stack = np.stack(vars_, axis=0)      # (4, H, W)
    mean_stack = np.stack(means, axis=0)     # (4, H, W, 3)
    best_idx = np.argmin(var_stack, axis=0)  # (H, W)

    yy, xx = np.ogrid[:h, :w]
    out = mean_stack[best_idx, yy, xx]
    return np.clip(out * 255.0, 0, 255).astype(np.uint8)


def _organic_graphite_hatching(shape: tuple[int, int], seed: int = 17) -> np.ndarray:
    """
    Generates organic hand-drawn directional graphite pencil strokes (no regular grid)
    by motion-blurring noise along +42 and -42 degree line kernels.
    """
    h, w = shape
    rng = np.random.default_rng(seed)
    noise1 = rng.normal(0.5, 0.22, (h, w)).astype(np.float32)
    noise2 = rng.normal(0.5, 0.22, (h, w)).astype(np.float32)

    ksize = 13
    k_pos = np.zeros((ksize, ksize), dtype=np.float32)
    k_neg = np.zeros((ksize, ksize), dtype=np.float32)
    for i in range(ksize):
        k_pos[i, i] = 1.0
        k_neg[i, ksize - 1 - i] = 1.0
    k_pos /= k_pos.sum()
    k_neg /= k_neg.sum()

    stroke1 = cv2.filter2D(noise1, -1, k_pos)
    stroke2 = cv2.filter2D(noise2, -1, k_neg)
    strokes = np.clip(0.55 * stroke1 + 0.45 * stroke2, 0.0, 1.0)
    return strokes


# ---------------------------------------------------------------------------
# Individual AI / Multi-Stage Filter Implementations
# ---------------------------------------------------------------------------

def _filter_anime(img: np.ndarray, intensity: float) -> np.ndarray:
    neural = run_animegan(img, variant="face_paint_512_v2")
    if neural is not None:
        # Keep strong neural anime transformation (85% to 100%) instead of diluting with photo
        alpha = min(1.0, 0.80 + 0.20 * intensity)
        blended = cv2.addWeighted(img, 1.0 - alpha, neural, alpha, 0)
        blended = _boost_vibrance_and_saturation(blended, sat_scale=1.12 + 0.18 * intensity, val_scale=1.03, val_bias=4.0)
        return blended

    # High-craft CV fallback: edge-preserving cel shading + XDoG lineart + anime palette
    smooth = cv2.edgePreservingFilter(img, flags=1, sigma_s=55, sigma_r=0.35)
    smooth = _boost_vibrance_and_saturation(smooth, sat_scale=1.25 + 0.25 * intensity, val_scale=1.04, val_bias=6.0)
    gray = cv2.cvtColor(cv2.bilateralFilter(img, 7, 50, 50), cv2.COLOR_BGR2GRAY)
    lines = _xdog_edges(gray, sigma=0.85, k=1.6, eps=-0.015, phi=14.0)
    line_strength = 0.45 + 0.35 * intensity
    lines_3c = (1.0 - line_strength * (1.0 - lines))[:, :, np.newaxis]
    return _to_uint8(_to_float(smooth) * lines_3c)


def _filter_cartoon(img: np.ndarray, intensity: float) -> np.ndarray:
    neural = run_animegan(img, variant="paprika")
    if neural is not None:
        cel = _mean_shift_smooth(neural, sp=10, sr=22)
        base = cv2.addWeighted(neural, 0.55, cel, 0.45, 0)
        base = _boost_vibrance_and_saturation(base, sat_scale=1.15 + 0.15 * intensity, val_scale=1.03, val_bias=4.0)
        gray = cv2.cvtColor(cv2.bilateralFilter(img, 7, 50, 50), cv2.COLOR_BGR2GRAY)
        lines = _xdog_edges(gray, sigma=0.9, k=1.65, eps=-0.02, phi=16.0)
        ink = (1.0 - (0.55 + 0.35 * intensity) * (1.0 - lines))[:, :, np.newaxis]
        return _to_uint8(_to_float(base) * ink)

    cel = _mean_shift_smooth(img, sp=14, sr=30 + int(intensity * 12))
    cel = _boost_vibrance_and_saturation(cel, sat_scale=1.2 + 0.2 * intensity, val_scale=1.03, val_bias=4.0)
    gray = cv2.cvtColor(cv2.bilateralFilter(img, 9, 60, 60), cv2.COLOR_BGR2GRAY)
    lines = _xdog_edges(gray, sigma=0.95, k=1.65, eps=-0.02, phi=16.0)
    ink = (1.0 - (0.7 + 0.25 * intensity) * (1.0 - lines))[:, :, np.newaxis]
    return _to_uint8(_to_float(cel) * ink)


def _filter_pixar(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Halo-free O(N) Guided Filter clay base before & after AnimeGANv2
    soft_src = guided_filter_color(img, radius=6, eps=0.015)
    neural = run_animegan(soft_src, variant="face_paint_512_v2")
    source = cv2.addWeighted(soft_src, 0.20, neural, 0.80, 0) if neural is not None else soft_src

    clay = guided_filter_color(source, radius=7, eps=0.018)
    clay = _boost_vibrance_and_saturation(clay, sat_scale=1.22 + 0.22 * intensity, val_scale=1.08, val_bias=10.0)

    clay_f = _to_float(clay)
    clay_f = _split_tone(clay_f, shadow_bgr=(0.24, 0.14, 0.18), highlight_bgr=(0.94, 0.94, 1.0), shadow_strength=0.16, highlight_strength=0.18)

    lum = 0.114 * clay_f[:, :, 0] + 0.587 * clay_f[:, :, 1] + 0.299 * clay_f[:, :, 2]
    spec = np.clip((lum - 0.58) / 0.42, 0.0, 1.0)[:, :, np.newaxis] * clay_f
    spec_blur = cv2.GaussianBlur(spec, (0, 0), 12)
    clay_f = _screen_blend(clay_f, spec_blur * (0.30 + 0.22 * intensity))

    mask = get_subject_mask(img)
    if mask is not None:
        bg_blur = cv2.GaussianBlur(clay_f, (0, 0), 4.5 + intensity * 3.5)
        m3 = mask[:, :, np.newaxis]
        clay_f = clay_f * m3 + bg_blur * (1.0 - m3)

    clay_f = _add_vignette(clay_f, strength=0.18)
    return _to_uint8(clay_f)


def _filter_pencil(img: np.ndarray, intensity: float) -> np.ndarray:
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l_chan = lab[:, :, 0]
    clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
    gray = clahe.apply(l_chan)

    inv = 255 - gray
    blur_fine = cv2.GaussianBlur(inv, (0, 0), 3.0)
    blur_broad = cv2.GaussianBlur(inv, (0, 0), 12.0 + intensity * 16.0)

    sketch_fine = cv2.divide(gray, 255 - blur_fine, scale=256).astype(np.float32) / 255.0
    sketch_broad = cv2.divide(gray, 255 - blur_broad, scale=256).astype(np.float32) / 255.0
    sketch = 0.45 * sketch_fine + 0.55 * sketch_broad

    # Structure-Tensor-aligned curved graphite strokes following local contours
    h, w = gray.shape
    strokes = flow_aligned_graphite_hatching(gray)
    shadow_weight = np.clip((0.68 - (gray.astype(np.float32) / 255.0)) / 0.68, 0.0, 1.0)
    hatch_effect = 1.0 - (0.26 + 0.18 * intensity) * shadow_weight * (1.0 - strokes)

    paper = _procedural_grain((h, w), strength=0.025, seed=7)[:, :, 0]
    combined = np.clip(sketch * hatch_effect + paper, 0.0, 1.0)
    combined = _filmic_s_curve(combined[:, :, np.newaxis], strength=4.2 + 1.8 * intensity)[:, :, 0]

    out = np.stack([combined * 0.96, combined * 0.98, combined], axis=-1)
    return _to_uint8(out)


def _filter_watercolor(img: np.ndarray, intensity: float) -> np.ndarray:
    wash = _mean_shift_smooth(img, sp=12, sr=26)
    wash = guided_filter_color(wash, radius=5, eps=0.014)
    wash = _boost_vibrance_and_saturation(wash, sat_scale=1.18 + 0.22 * intensity, val_scale=1.06, val_bias=6.0)

    wash_f = _to_float(wash)
    gray_wash = cv2.cvtColor(wash, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    gx = cv2.Scharr(gray_wash, cv2.CV_32F, 1, 0) / 16.0
    gy = cv2.Scharr(gray_wash, cv2.CV_32F, 0, 1) / 16.0
    grad = np.clip(np.sqrt(gx * gx + gy * gy) * 2.2, 0.0, 1.0)[:, :, np.newaxis]
    wash_f = wash_f * (1.0 - (0.18 + 0.12 * intensity) * grad)

    edges = _xdog_edges(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), sigma=1.1, k=1.6, eps=-0.02, phi=10.0)[:, :, np.newaxis]
    wash_f = wash_f * (1.0 - 0.16 * (1.0 - edges))
    grain = _procedural_grain(img.shape[:2], strength=0.025, seed=19)
    wash_f = np.clip(wash_f + grain, 0.0, 1.0)
    return _to_uint8(wash_f)


def _filter_oil(img: np.ndarray, intensity: float) -> np.ndarray:
    # 8-Sector Generalized Kuwahara + Structure-Tensor tangential flow smoothing
    radius = 4 + int(intensity * 3)  # 4 to 7
    paint = generalized_kuwahara_oil(img, radius=radius, q=8.0)
    paint = _boost_vibrance_and_saturation(paint, sat_scale=1.16 + 0.18 * intensity, val_scale=1.02, val_bias=3.0)

    paint_f = _to_float(paint)
    h, w = img.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    canvas = (np.sin(xx * 1.3) * np.sin(yy * 1.3)) * 0.016
    paint_f = np.clip(paint_f + canvas[:, :, np.newaxis], 0.0, 1.0)
    return _to_uint8(paint_f)


def _filter_cyberpunk(img: np.ndarray, intensity: float) -> np.ndarray:
    img_f = _to_float(img)
    # 1. High-contrast futuristic base
    graded = _filmic_s_curve(img_f, strength=4.2 + 1.5 * intensity)
    # 2. Deep electric cyan/indigo shadows + hot neon magenta highlights
    graded = _split_tone(
        graded,
        shadow_bgr=(0.72, 0.22, 0.05),   # Deep cyan/blue in BGR
        highlight_bgr=(0.85, 0.18, 0.98), # Hot magenta/pink in BGR
        shadow_strength=0.38 + 0.22 * intensity,
        highlight_strength=0.35 + 0.22 * intensity,
    )

    # 3. Anamorphic neon bloom on bright regions
    lum = 0.114 * graded[:, :, 0] + 0.587 * graded[:, :, 1] + 0.299 * graded[:, :, 2]
    bright = np.clip((lum - 0.58) / 0.42, 0.0, 1.0)[:, :, np.newaxis] * graded
    bloom = cv2.GaussianBlur(bright, (0, 0), 14 + int(intensity * 10))
    graded = _screen_blend(graded, bloom * (0.55 + 0.35 * intensity))

    # 4. Subject-aware cyan/magenta rim accent
    mask = get_subject_mask(img)
    if mask is not None:
        rim = np.clip(cv2.GaussianBlur(mask, (0, 0), 9) - mask, 0.0, 1.0)
        rim = np.clip(rim * 3.5, 0.0, 1.0)[:, :, np.newaxis]
        neon_rim = np.array([0.95, 0.35, 0.95], dtype=np.float32).reshape(1, 1, 3)
        graded = _screen_blend(graded, rim * neon_rim * (0.45 + 0.3 * intensity))

    graded = _add_vignette(graded, strength=0.35)
    return _to_uint8(graded)


def _filter_cinematic(img: np.ndarray, intensity: float) -> np.ndarray:
    img_f = _to_float(img)
    # 1. ACES Filmic Tone Mapping + subtle matte lift
    graded = aces_filmic_tonemap(img_f, exposure=1.05 + 0.15 * intensity)
    graded = np.clip(graded * 0.96 + 0.03, 0.0, 1.0)
    # 2. Hollywood Teal & Orange split-toning
    graded = _split_tone(
        graded,
        shadow_bgr=(0.42, 0.34, 0.08),
        highlight_bgr=(0.24, 0.62, 0.95),
        shadow_strength=0.28 + 0.22 * intensity,
        highlight_strength=0.24 + 0.20 * intensity,
    )
    lum = 0.114 * graded[:, :, 0] + 0.587 * graded[:, :, 1] + 0.299 * graded[:, :, 2]
    bright = np.clip((lum - 0.72) / 0.28, 0.0, 1.0)[:, :, np.newaxis] * graded
    halation = cv2.GaussianBlur(bright, (0, 0), 10)
    graded = _screen_blend(graded, halation * 0.22)
    graded = np.clip(graded + _procedural_grain(img.shape[:2], strength=0.018, seed=11), 0.0, 1.0)
    graded = _add_vignette(graded, strength=0.38 + 0.18 * intensity)
    return _to_uint8(graded)


def _filter_vintage(img: np.ndarray, intensity: float) -> np.ndarray:
    img_f = _to_float(img)
    # Kodachrome-inspired warm analog color matrix (BGR order)
    koda_matrix = np.array([
        [0.78, 0.10, 0.04],
        [0.06, 0.88, 0.10],
        [0.05, 0.18, 0.92],
    ], dtype=np.float32)
    retro = np.clip(np.matmul(img_f, koda_matrix.T), 0.0, 1.0)
    # Warm faded matte blacks + rolled-off highlights
    retro = _filmic_s_curve(retro, strength=3.4, matte_lift=0.06 + 0.05 * intensity)
    retro = _split_tone(
        retro,
        shadow_bgr=(0.24, 0.26, 0.18),
        highlight_bgr=(0.55, 0.82, 0.96),
        shadow_strength=0.22 + 0.15 * intensity,
        highlight_strength=0.22 + 0.18 * intensity,
    )
    retro = np.clip(retro + _procedural_grain(img.shape[:2], strength=0.028 + 0.015 * intensity, seed=31), 0.0, 1.0)
    retro = _add_vignette(retro, strength=0.45 + 0.2 * intensity)
    blended = img_f * (1.0 - (0.65 + 0.35 * intensity)) + retro * (0.65 + 0.35 * intensity)
    return _to_uint8(blended)


def _filter_neon(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Darkened, moody midnight base
    base_f = _to_float(img) * 0.28
    base_f = _split_tone(base_f, shadow_bgr=(0.25, 0.05, 0.15), highlight_bgr=(0.45, 0.15, 0.55), shadow_strength=0.5, highlight_strength=0.3)

    # 2. Clean structural contours (bilateral pre-smooth suppresses texture noise)
    smooth = cv2.bilateralFilter(img, 9, 65, 65)
    gray = cv2.cvtColor(smooth, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 40, 130).astype(np.float32) / 255.0
    edges = cv2.dilate(edges, np.ones((2, 2), np.uint8), iterations=1)

    # 3. Horizontal cyan-to-magenta gradient across neon edges
    h, w = img.shape[:2]
    grad_x = np.linspace(0.0, 1.0, w, dtype=np.float32).reshape(1, w, 1)
    cyan = np.array([1.0, 0.92, 0.1], dtype=np.float32).reshape(1, 1, 3)
    magenta = np.array([0.85, 0.12, 1.0], dtype=np.float32).reshape(1, 1, 3)
    neon_palette = cyan * (1.0 - grad_x) + magenta * grad_x

    neon_lines = edges[:, :, np.newaxis] * neon_palette
    # 3-tier optical bloom: white-hot core + medium aura + wide atmospheric glow
    core = cv2.GaussianBlur(neon_lines, (0, 0), 1.5) * 1.1
    mid_glow = cv2.GaussianBlur(neon_lines, (0, 0), 7.0 + 4.0 * intensity) * 0.85
    wide_glow = cv2.GaussianBlur(neon_lines, (0, 0), 19.0 + 8.0 * intensity) * 0.55

    result = _screen_blend(base_f, core + mid_glow + wide_glow)
    return _to_uint8(result)


def _filter_sharpen(img: np.ndarray, intensity: float) -> np.ndarray:
    # 3-Level Laplacian Pyramid detail reconstruction with noise coring
    return laplacian_pyramid_enhance(
        img,
        fine_gain=1.25 + 0.65 * intensity,
        mid_gain=1.10 + 0.25 * intensity,
        noise_floor=0.012,
    )


def _filter_denoise(img: np.ndarray, intensity: float) -> np.ndarray:
    # Strong chroma denoising + gentle luma denoising so details stay crisp
    ycrcb = cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)
    y, cr, cb = cv2.split(ycrcb)
    h_luma = 3.0 + 4.0 * intensity
    h_chroma = 8.0 + 8.0 * intensity
    y_clean = cv2.fastNlMeansDenoising(y, None, h=h_luma, templateWindowSize=7, searchWindowSize=21)
    cr_clean = cv2.fastNlMeansDenoising(cr, None, h=h_chroma, templateWindowSize=7, searchWindowSize=21)
    cb_clean = cv2.fastNlMeansDenoising(cb, None, h=h_chroma, templateWindowSize=7, searchWindowSize=21)
    denoised = cv2.cvtColor(cv2.merge([y_clean, cr_clean, cb_clean]), cv2.COLOR_YCrCb2BGR)
    return laplacian_pyramid_enhance(denoised, fine_gain=1.2, mid_gain=1.08, noise_floor=0.015)


def _filter_upscale(img: np.ndarray, intensity: float) -> np.ndarray:
    h, w = img.shape[:2]
    upscaled = cv2.resize(img, (int(w * 2), int(h * 2)), interpolation=cv2.INTER_LANCZOS4)
    # Anti-ringing Guided Filter pass + 3-Level Laplacian Pyramid multi-scale detail reconstruction
    clean = guided_filter_color(upscaled, radius=2, eps=0.004)
    lab = cv2.cvtColor(clean, cv2.COLOR_BGR2LAB)
    l_chan, a_chan, b_chan = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=1.2 + 0.5 * intensity, tileGridSize=(8, 8))
    l_chan = clahe.apply(l_chan)
    reconstructed = cv2.cvtColor(cv2.merge((l_chan, a_chan, b_chan)), cv2.COLOR_LAB2BGR)
    return laplacian_pyramid_enhance(
        reconstructed,
        fine_gain=1.35 + 0.45 * intensity,
        mid_gain=1.18 + 0.20 * intensity,
        noise_floor=0.010,
    )


def _filter_face_enhance(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Build skin-tone mask in YCrCb
    ycrcb = cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)
    lower_skin = np.array([0, 133, 77], dtype=np.uint8)
    upper_skin = np.array([255, 173, 127], dtype=np.uint8)
    skin_mask = cv2.inRange(ycrcb, lower_skin, upper_skin).astype(np.float32) / 255.0

    # Restrict/prioritize detected face regions if a face is found, otherwise use skin mask softly
    cascade = _get_face_cascade()
    face_box_mask = np.zeros(img.shape[:2], dtype=np.float32)
    eye_mask = np.zeros(img.shape[:2], dtype=np.float32)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if cascade is not None:
        faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(40, 40))
        eye_cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_eye.xml")
        eye_cascade = cv2.CascadeClassifier(eye_cascade_path) if os.path.exists(eye_cascade_path) else None
        for (x, y, fw, fh) in faces:
            pad_w, pad_h = int(fw * 0.2), int(fh * 0.25)
            x1, y1 = max(0, x - pad_w), max(0, y - pad_h)
            x2, y2 = min(img.shape[1], x + fw + pad_w), min(img.shape[0], y + fh + pad_h)
            face_box_mask[y1:y2, x1:x2] = 1.0
            if eye_cascade is not None:
                eyes = eye_cascade.detectMultiScale(gray[y:y + fh, x:x + fw], scaleFactor=1.1, minNeighbors=5, minSize=(16, 16))
                for (ex, ey, ew, eh) in eyes:
                    eye_mask[y + ey:y + ey + eh, x + ex:x + ex + ew] = 1.0

    if np.any(face_box_mask > 0):
        skin_mask = skin_mask * face_box_mask

    # Exclude eyes & high-contrast facial edges from smoothing
    gray_f = gray.astype(np.float32) / 255.0
    gx = cv2.Sobel(gray_f, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray_f, cv2.CV_32F, 0, 1, ksize=3)
    edge_preserve = 1.0 - np.clip(np.sqrt(gx * gx + gy * gy) * 4.0, 0.0, 1.0)
    smooth_mask = cv2.GaussianBlur(skin_mask * edge_preserve * (1.0 - eye_mask), (15, 15), 0)[:, :, np.newaxis]

    # 2. Frequency Separation: smooth mid-frequency blemishes while preserving subtle natural skin texture
    img_f = _to_float(img)
    low_freq = _to_float(cv2.bilateralFilter(img, d=11, sigmaColor=45 + int(intensity * 30), sigmaSpace=45))
    high_freq = img_f - _to_float(cv2.GaussianBlur(img, (0, 0), 1.8))
    skin_airbrushed = np.clip(low_freq + high_freq * 0.35, 0.0, 1.0)

    blend_strength = 0.6 + 0.35 * intensity
    portrait_f = img_f * (1.0 - smooth_mask * blend_strength) + skin_airbrushed * (smooth_mask * blend_strength)
    portrait = _to_uint8(portrait_f)

    # 3. Micro-sharpen features (with extra clarity on detected eyes) + warm portrait vibrance
    portrait = _filter_sharpen(portrait, intensity=0.40 + 0.25 * intensity)
    if np.any(eye_mask > 0):
        eye_sharp = _filter_sharpen(portrait, intensity=0.9)
        em = cv2.GaussianBlur(eye_mask, (9, 9), 0)[:, :, np.newaxis]
        portrait = _to_uint8(_to_float(portrait) * (1.0 - em * 0.6) + _to_float(eye_sharp) * (em * 0.6))
    portrait = _boost_vibrance_and_saturation(portrait, sat_scale=1.08, val_scale=1.03, val_bias=4.0)
    return portrait


def _filter_enhance(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Gentle percentile auto-white-balance / dynamic range stretch
    img_f = img.astype(np.float32)
    for c in range(3):
        lo, hi = np.percentile(img_f[:, :, c], (1.0, 99.0))
        if hi - lo > 20.0:
            stretched = (img_f[:, :, c] - lo) * (255.0 / (hi - lo))
            img_f[:, :, c] = np.clip(0.55 * img_f[:, :, c] + 0.45 * stretched, 0, 255)
    balanced = img_f.astype(np.uint8)

    # 2. LAB-space CLAHE for natural local contrast
    lab = cv2.cvtColor(balanced, cv2.COLOR_BGR2LAB)
    l_chan, a_chan, b_chan = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=1.4 + 1.6 * intensity, tileGridSize=(8, 8))
    l_enhanced = clahe.apply(l_chan)
    enhanced = cv2.cvtColor(cv2.merge((l_enhanced, a_chan, b_chan)), cv2.COLOR_LAB2BGR)

    # 3. Edge-masked sharpening + smart vibrance
    enhanced = _filter_sharpen(enhanced, intensity=0.45 + 0.3 * intensity)
    enhanced = _boost_vibrance_and_saturation(enhanced, sat_scale=1.10 + 0.12 * intensity, val_scale=1.01, val_bias=2.0)
    return enhanced


def _filter_background_removal(img: np.ndarray) -> np.ndarray:
    # 1. Try neural background removal (rembg u2netp)
    neural_bgra = remove_background_neural(img)
    if neural_bgra is not None:
        return neural_bgra

    # 2. Fallback: GrabCut with feathered mask
    h, w = img.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    bgd_model = np.zeros((1, 65), np.float64)
    fgd_model = np.zeros((1, 65), np.float64)
    margin_w = max(1, int(w * 0.05))
    margin_h = max(1, int(h * 0.05))
    rect = (margin_w, margin_h, w - 2 * margin_w, h - 2 * margin_h)
    cv2.grabCut(img, mask, rect, bgd_model, fgd_model, 5, cv2.GC_INIT_WITH_RECT)
    mask2 = np.where((mask == 2) | (mask == 0), 0, 1).astype("uint8")
    mask_blur = cv2.GaussianBlur(mask2 * 255, (5, 5), 0)
    processed = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
    processed[:, :, 3] = mask_blur
    return processed


_STYLE_HANDLERS = {
    "anime": _filter_anime,
    "cartoon": _filter_cartoon,
    "pixar": _filter_pixar,
    "pencil": _filter_pencil,
    "watercolor": _filter_watercolor,
    "oil": _filter_oil,
    "cyberpunk": _filter_cyberpunk,
    "cinematic": _filter_cinematic,
    "vintage": _filter_vintage,
    "neon": _filter_neon,
    "sharpen": _filter_sharpen,
    "denoise": _filter_denoise,
    "upscale": _filter_upscale,
    "face_enhance": _filter_face_enhance,
    "enhance": _filter_enhance,
}


class ImageService:
    @staticmethod
    async def process_image(file: UploadFile, style: str, request: Request, settings: dict = None) -> tuple[str, str]:
        """
        Reads the uploaded image, applies the requested AI/stylization filter,
        and saves both the original and processed files.
        Returns: (original_file_url, processed_file_url)
        """
        contents = await file.read()

        file_ext = file.filename.split(".")[-1].lower()
        if file_ext not in ["jpg", "jpeg", "png", "webp"]:
            file_ext = "jpg"

        original_filename = f"{uuid.uuid4()}_orig.{file_ext}"
        original_path = os.path.join(UPLOAD_DIR, original_filename)
        with open(original_path, "wb") as buffer:
            buffer.write(contents)

        nparr = np.frombuffer(contents, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_UNCHANGED)
        del contents, nparr

        if img is None:
            raise ValueError("Failed to decode uploaded image.")

        has_alpha = False
        alpha_channel = None
        if len(img.shape) == 3 and img.shape[2] == 4:
            has_alpha = True
            alpha_channel = img[:, :, 3]
            img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        elif len(img.shape) == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)

        h, w = img.shape[:2]
        if max(h, w) > MAX_PROCESS_DIM:
            scale = MAX_PROCESS_DIM / float(max(h, w))
            new_size = (int(w * scale), int(h * scale))
            img = cv2.resize(img, new_size, interpolation=cv2.INTER_AREA)
            if has_alpha and alpha_channel is not None:
                alpha_channel = cv2.resize(alpha_channel, new_size, interpolation=cv2.INTER_AREA)

        processed_img = await run_in_threadpool(
            ImageService.apply_filter, img, style, has_alpha, alpha_channel, settings
        )
        del img, alpha_channel

        processed_ext = "png" if (style == "background_removal" or has_alpha) else "jpg"
        processed_filename = f"{uuid.uuid4()}_proc.{processed_ext}"
        processed_path = os.path.join(UPLOAD_DIR, processed_filename)

        if processed_ext == "png":
            cv2.imwrite(processed_path, processed_img)
        else:
            cv2.imwrite(processed_path, processed_img, [int(cv2.IMWRITE_JPEG_QUALITY), 95])

        del processed_img
        gc.collect()

        base_url = str(request.base_url)
        original_url = f"{base_url}static/{original_filename}"
        processed_url = f"{base_url}static/{processed_filename}"

        return original_url, processed_url

    @staticmethod
    def apply_filter(
        img: np.ndarray,
        style: str,
        has_alpha: bool,
        alpha_channel: np.ndarray,
        settings: dict = None,
    ) -> np.ndarray:
        intensity = float(settings.get("intensity", 0.5)) if settings else 0.5
        intensity = max(0.0, min(1.0, intensity))
        contrast = float(settings.get("contrast", 1.0)) if settings else 1.0
        brightness = int(settings.get("brightness", 0)) if settings else 0

        if contrast != 1.0 or brightness != 0:
            img = cv2.convertScaleAbs(img, alpha=contrast, beta=brightness)

        if style == "background_removal":
            return _filter_background_removal(img)

        handler = _STYLE_HANDLERS.get(style)
        if handler is not None:
            processed = handler(img, intensity)
        else:
            processed = img.copy()

        if has_alpha and style != "background_removal":
            if processed.shape[:2] != alpha_channel.shape[:2]:
                alpha_channel = cv2.resize(
                    alpha_channel,
                    (processed.shape[1], processed.shape[0]),
                    interpolation=cv2.INTER_LANCZOS4,
                )
            processed = cv2.cvtColor(processed, cv2.COLOR_BGR2BGRA)
            processed[:, :, 3] = alpha_channel

        return processed
