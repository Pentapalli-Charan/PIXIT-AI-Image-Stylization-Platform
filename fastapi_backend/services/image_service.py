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


# ---------------------------------------------------------------------------
# Individual AI / Multi-Stage Filter Implementations
# ---------------------------------------------------------------------------

def _filter_anime(img: np.ndarray, intensity: float) -> np.ndarray:
    neural = run_animegan(img, variant="face_paint_512_v2")
    if neural is not None:
        # Blend neural anime result with subtle clean ink reinforcement
        alpha = 0.65 + 0.35 * intensity  # 0.65 to 1.0
        blended = cv2.addWeighted(img, 1.0 - alpha, neural, alpha, 0)
        blended = _boost_vibrance_and_saturation(blended, sat_scale=1.08 + 0.15 * intensity, val_scale=1.02, val_bias=3.0)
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
        # Quantize slightly for flat comic/cartoon cel blocks + crisp XDoG ink outlines
        cel = _mean_shift_smooth(neural, sp=10, sr=22)
        base = cv2.addWeighted(neural, 0.45, cel, 0.55, 0)
        gray = cv2.cvtColor(cv2.bilateralFilter(img, 7, 50, 50), cv2.COLOR_BGR2GRAY)
        lines = _xdog_edges(gray, sigma=0.9, k=1.65, eps=-0.02, phi=16.0)
        ink = (1.0 - (0.55 + 0.35 * intensity) * (1.0 - lines))[:, :, np.newaxis]
        cartoon_f = _to_float(base) * ink
        return cv2.addWeighted(img, max(0.0, 0.2 - 0.2 * intensity), _to_uint8(cartoon_f), min(1.0, 0.8 + 0.2 * intensity), 0)

    # Fallback: Mean-shift flat cel colors + XDoG clean comic ink lines
    cel = _mean_shift_smooth(img, sp=14, sr=30 + int(intensity * 12))
    cel = _boost_vibrance_and_saturation(cel, sat_scale=1.2 + 0.2 * intensity, val_scale=1.03, val_bias=4.0)
    gray = cv2.cvtColor(cv2.bilateralFilter(img, 9, 60, 60), cv2.COLOR_BGR2GRAY)
    lines = _xdog_edges(gray, sigma=0.95, k=1.65, eps=-0.02, phi=16.0)
    ink = (1.0 - (0.7 + 0.25 * intensity) * (1.0 - lines))[:, :, np.newaxis]
    return _to_uint8(_to_float(cel) * ink)


def _filter_pixar(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Stylized proportions/features via AnimeGANv2 + creamy 3D clay smoothing
    neural = run_animegan(img, variant="face_paint_512_v2")
    source = cv2.addWeighted(img, 0.25, neural, 0.75, 0) if neural is not None else img

    clay = cv2.edgePreservingFilter(source, flags=1, sigma_s=65, sigma_r=0.38)
    clay = _boost_vibrance_and_saturation(clay, sat_scale=1.18 + 0.22 * intensity, val_scale=1.04, val_bias=6.0)

    # 2. Subsurface scattering warmth + 3D specular highlight bloom
    clay_f = _to_float(clay)
    clay_f = _split_tone(clay_f, shadow_bgr=(0.16, 0.08, 0.14), highlight_bgr=(0.95, 0.92, 1.0), shadow_strength=0.14, highlight_strength=0.16)

    # Soft specular glow on bright regions (gives 3D vinyl/clay sheen)
    lum = (0.114 * clay_f[:, :, 0] + 0.587 * clay_f[:, :, 1] + 0.299 * clay_f[:, :, 2])
    spec = np.clip((lum - 0.65) / 0.35, 0.0, 1.0)[:, :, np.newaxis] * clay_f
    spec_blur = cv2.GaussianBlur(spec, (0, 0), 12)
    clay_f = _screen_blend(clay_f, spec_blur * (0.28 + 0.22 * intensity))

    # 3. 3D Depth-of-Field Bokeh separation using neural subject mask
    mask = get_subject_mask(img)
    if mask is not None:
        bg_blur = cv2.GaussianBlur(clay_f, (0, 0), 9 + int(intensity * 8))
        m3 = mask[:, :, np.newaxis]
        clay_f = clay_f * m3 + bg_blur * (1.0 - m3)

    clay_f = _add_vignette(clay_f, strength=0.22)
    return _to_uint8(clay_f)


def _filter_pencil(img: np.ndarray, intensity: float) -> np.ndarray:
    # Perceptual luminance via LAB L-channel + CLAHE for rich eye/shadow definition
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l_chan = lab[:, :, 0]
    clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
    gray = clahe.apply(l_chan)

    # Multi-scale dodge blend: fine contour detail + broad shading
    inv = 255 - gray
    blur_fine = cv2.GaussianBlur(inv, (0, 0), 3.0)
    blur_broad = cv2.GaussianBlur(inv, (0, 0), 12.0 + intensity * 16.0)

    sketch_fine = cv2.divide(gray, 255 - blur_fine, scale=256).astype(np.float32) / 255.0
    sketch_broad = cv2.divide(gray, 255 - blur_broad, scale=256).astype(np.float32) / 255.0
    sketch = 0.45 * sketch_fine + 0.55 * sketch_broad

    # Procedural diagonal graphite hatching modulated by shadow depth
    h, w = gray.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    hatch1 = 0.5 + 0.5 * np.sin((xx + yy) * 1.15)
    hatch2 = 0.5 + 0.5 * np.sin((xx - yy) * 1.15)
    hatch = 0.5 * hatch1 + 0.5 * hatch2
    shadow_weight = np.clip((0.72 - (gray.astype(np.float32) / 255.0)) / 0.72, 0.0, 1.0)
    hatch_effect = 1.0 - (0.18 + 0.16 * intensity) * shadow_weight * (1.0 - hatch)

    # Cold-press paper grain + deep charcoal contrast curve
    paper = _procedural_grain((h, w), strength=0.03, seed=7)[:, :, 0]
    combined = np.clip(sketch * hatch_effect + paper, 0.0, 1.0)
    combined = _filmic_s_curve(combined[:, :, np.newaxis], strength=4.2 + 1.8 * intensity)[:, :, 0]

    # Slight warm graphite paper tint
    out = np.stack([combined * 0.96, combined * 0.98, combined], axis=-1)
    return _to_uint8(out)


def _filter_watercolor(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Pigment pooling via mean-shift + edge-preserving wash
    wash = _mean_shift_smooth(img, sp=12, sr=26)
    wash = cv2.edgePreservingFilter(wash, flags=1, sigma_s=50, sigma_r=0.35)
    wash = _boost_vibrance_and_saturation(wash, sat_scale=1.18 + 0.22 * intensity, val_scale=1.06, val_bias=6.0)

    # 2. Wet-edge pigment granulation (darken boundaries of paint pools slightly)
    wash_f = _to_float(wash)
    gray_wash = cv2.cvtColor(wash, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    gx = cv2.Sobel(gray_wash, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray_wash, cv2.CV_32F, 0, 1, ksize=3)
    grad = np.clip(np.sqrt(gx * gx + gy * gy) * 2.5, 0.0, 1.0)[:, :, np.newaxis]
    wash_f = wash_f * (1.0 - (0.22 + 0.15 * intensity) * grad)

    # 3. Delicate ink-wash contour + cold-press paper grain
    edges = _xdog_edges(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), sigma=1.1, k=1.6, eps=-0.02, phi=10.0)[:, :, np.newaxis]
    wash_f = wash_f * (1.0 - 0.18 * (1.0 - edges))
    grain = _procedural_grain(img.shape[:2], strength=0.025, seed=19)
    wash_f = np.clip(wash_f + grain, 0.0, 1.0)
    return _to_uint8(wash_f)


def _filter_oil(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Thick painterly color blocks
    paint = _mean_shift_smooth(img, sp=14, sr=32)
    paint = cv2.stylization(paint, sigma_s=45 + int(intensity * 35), sigma_r=0.35 + 0.2 * intensity)
    paint = _boost_vibrance_and_saturation(paint, sat_scale=1.15 + 0.18 * intensity, val_scale=1.02, val_bias=2.0)

    # 2. Impasto brushstroke relief (directional emboss in luminance)
    paint_f = _to_float(paint)
    gray = cv2.cvtColor(paint, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    dx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    dy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    impasto = np.clip((dx + dy) * (0.28 + 0.25 * intensity), -0.15, 0.15)[:, :, np.newaxis]

    # 3. Subtle woven canvas texture
    h, w = img.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    canvas = (np.sin(xx * 1.4) * np.sin(yy * 1.4)) * 0.022
    paint_f = np.clip(paint_f + impasto + canvas[:, :, np.newaxis], 0.0, 1.0)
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
    # 1. Filmic S-curve with rich matte blacks
    graded = _filmic_s_curve(img_f, strength=4.5 + 1.5 * intensity, matte_lift=0.04)
    # 2. Hollywood Teal & Orange split-toning
    graded = _split_tone(
        graded,
        shadow_bgr=(0.42, 0.34, 0.08),   # Cool cinematic teal in BGR
        highlight_bgr=(0.24, 0.62, 0.95), # Warm golden amber in BGR
        shadow_strength=0.28 + 0.22 * intensity,
        highlight_strength=0.24 + 0.20 * intensity,
    )
    # 3. Subtle highlight halation + 35mm grain + vignette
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
    # Halo-free LAB L-channel unsharp mask with edge thresholding
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l_f = lab[:, :, 0].astype(np.float32)
    blurred = cv2.GaussianBlur(l_f, (0, 0), 1.4)
    detail = l_f - blurred
    # Suppress tiny sensor noise (< 2.5 levels) while sharpening real edges
    mask = np.clip((np.abs(detail) - 2.0) / 6.0, 0.0, 1.0)
    amount = 0.8 + 1.4 * intensity
    l_sharp = np.clip(l_f + detail * mask * amount, 0, 255).astype(np.uint8)
    lab[:, :, 0] = l_sharp
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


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
    # Subtle detail recovery on edges
    return _filter_sharpen(denoised, intensity=0.25)


def _filter_upscale(img: np.ndarray, intensity: float) -> np.ndarray:
    h, w = img.shape[:2]
    upscaled = cv2.resize(img, (int(w * 2), int(h * 2)), interpolation=cv2.INTER_LANCZOS4)
    # Frequency-aware detail reconstruction + gentle local contrast
    enhanced = _filter_sharpen(upscaled, intensity=0.45 + 0.35 * intensity)
    return enhanced


def _filter_face_enhance(img: np.ndarray, intensity: float) -> np.ndarray:
    # 1. Build skin-tone mask in YCrCb
    ycrcb = cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)
    lower_skin = np.array([0, 133, 77], dtype=np.uint8)
    upper_skin = np.array([255, 173, 127], dtype=np.uint8)
    skin_mask = cv2.inRange(ycrcb, lower_skin, upper_skin).astype(np.float32) / 255.0

    # Restrict/prioritize detected face regions if a face is found, otherwise use skin mask softly
    cascade = _get_face_cascade()
    face_box_mask = np.zeros(img.shape[:2], dtype=np.float32)
    if cascade is not None:
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(40, 40))
        for (x, y, fw, fh) in faces:
            pad_w, pad_h = int(fw * 0.2), int(fh * 0.25)
            x1, y1 = max(0, x - pad_w), max(0, y - pad_h)
            x2, y2 = min(img.shape[1], x + fw + pad_w), min(img.shape[0], y + fh + pad_h)
            face_box_mask[y1:y2, x1:x2] = 1.0

    if np.any(face_box_mask > 0):
        skin_mask = skin_mask * face_box_mask

    # Exclude high-contrast edges (eyes, eyebrows, lips, nostrils) from smoothing!
    gray_f = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    gx = cv2.Sobel(gray_f, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray_f, cv2.CV_32F, 0, 1, ksize=3)
    edge_preserve = 1.0 - np.clip(np.sqrt(gx * gx + gy * gy) * 4.0, 0.0, 1.0)
    smooth_mask = cv2.GaussianBlur(skin_mask * edge_preserve, (15, 15), 0)[:, :, np.newaxis]

    # 2. Smooth skin only, keep eyes/hair/features sharp
    smoothed = cv2.bilateralFilter(img, d=11, sigmaColor=45 + int(intensity * 30), sigmaSpace=45)
    blend_strength = 0.55 + 0.35 * intensity
    portrait_f = _to_float(img) * (1.0 - smooth_mask * blend_strength) + _to_float(smoothed) * (smooth_mask * blend_strength)
    portrait = _to_uint8(portrait_f)

    # 3. Micro-sharpen features (eyes/hair) + warm portrait vibrance
    portrait = _filter_sharpen(portrait, intensity=0.35 + 0.2 * intensity)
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
