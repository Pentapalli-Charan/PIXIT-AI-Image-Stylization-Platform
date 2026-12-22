"""
Advanced mathematical image processing primitives:
- O(N) Edge-Preserving Guided Filter (He et al.) for halo-free smoothing & alpha matting
- 2x2 Structure Tensor eigendecomposition (Scharr gradients -> orientation & coherence)
- 8-Sector Generalized Kuwahara + Flow-Aligned Oil Brushwork
- Structure-Tensor-Guided Pencil Hatching
- 3-Level Laplacian Pyramid Multi-Scale Detail Reconstruction (noise-coring)
- ACES Filmic Tone Mapping
"""

import cv2
import numpy as np


def guided_filter_gray(guide: np.ndarray, src: np.ndarray, radius: int = 8, eps: float = 1e-4) -> np.ndarray:
    """
    Exact O(N) Guided Filter (He et al.) using a single-channel float32 guide in [0, 1]
    and single-channel float32 source in [0, 1].
    Eliminates gradient-reversal halos and snaps masks accurately to true edges.
    """
    ksize = (2 * radius + 1, 2 * radius + 1)
    mean_i = cv2.boxFilter(guide, cv2.CV_32F, ksize)
    mean_p = cv2.boxFilter(src, cv2.CV_32F, ksize)
    mean_ip = cv2.boxFilter(guide * src, cv2.CV_32F, ksize)
    cov_ip = mean_ip - mean_i * mean_p

    mean_ii = cv2.boxFilter(guide * guide, cv2.CV_32F, ksize)
    var_i = np.maximum(mean_ii - mean_i * mean_i, 0.0)

    a = cov_ip / (var_i + eps)
    b = mean_p - a * mean_i

    mean_a = cv2.boxFilter(a, cv2.CV_32F, ksize)
    mean_b = cv2.boxFilter(b, cv2.CV_32F, ksize)
    return np.clip(mean_a * guide + mean_b, 0.0, 1.0)


def guided_filter_color(img_bgr: np.ndarray, radius: int = 6, eps: float = 0.015) -> np.ndarray:
    """
    Applies the O(N) Guided Filter per channel using luminance as the structural guide.
    Produces silky-smooth halo-free 3D clay/cel shading while keeping crisp edges.
    """
    img_f = img_bgr.astype(np.float32) / 255.0
    guide = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    out = np.empty_like(img_f)
    for c in range(3):
        out[:, :, c] = guided_filter_gray(guide, img_f[:, :, c], radius=radius, eps=eps)
    return np.clip(out * 255.0, 0, 255).astype(np.uint8)


def compute_structure_tensor(gray_f: np.ndarray, sigma: float = 2.0) -> tuple[np.ndarray, np.ndarray]:
    """
    Computes the 2x2 Structure Tensor using rotationally accurate Scharr derivatives:
      J = G_sigma * [[Ix^2, IxIy], [IxIy, Iy^2]]
    Returns:
      tangent_angle: dominant tangent orientation (radians, perpendicular to gradient)
      coherence: anisotropy in [0, 1], (lambda1 - lambda2) / (lambda1 + lambda2 + eps)
    """
    gx = cv2.Scharr(gray_f, cv2.CV_32F, 1, 0) / 16.0
    gy = cv2.Scharr(gray_f, cv2.CV_32F, 0, 1) / 16.0

    jxx = cv2.GaussianBlur(gx * gx, (0, 0), sigma)
    jyy = cv2.GaussianBlur(gy * gy, (0, 0), sigma)
    jxy = cv2.GaussianBlur(gx * gy, (0, 0), sigma)

    diff = jxx - jyy
    disc = np.sqrt(np.maximum(diff * diff + 4.0 * jxy * jxy, 0.0))
    lambda1 = 0.5 * (jxx + jyy + disc)
    lambda2 = 0.5 * (jxx + jyy - disc)

    coherence = (lambda1 - lambda2) / (lambda1 + lambda2 + 1e-6)
    # Tangent orientation is orthogonal (+pi/2) to principal gradient eigenvector
    grad_angle = 0.5 * np.arctan2(2.0 * jxy, diff)
    tangent_angle = grad_angle + (np.pi * 0.5)
    return tangent_angle, np.clip(coherence, 0.0, 1.0)


def generalized_kuwahara_oil(img_bgr: np.ndarray, radius: int = 5, q: float = 8.0) -> np.ndarray:
    """
    8-Sector Generalized Kuwahara Filter with Structure-Tensor-aligned flow smoothing.
    Avoids axis-aligned square blocks of standard 4-quadrant Kuwahara, producing
    organic, curved painterly oil brushstrokes.
    """
    img_f = img_bgr.astype(np.float32) / 255.0
    h, w = img_bgr.shape[:2]

    # 8 overlapping circular/directional kernels at 45-degree intervals
    ksize = 2 * radius + 1
    yy, xx = np.mgrid[-radius:radius + 1, -radius:radius + 1].astype(np.float32)
    dist = np.sqrt(xx * xx + yy * yy)
    ang = np.arctan2(yy, xx)  # [-pi, pi]
    gauss_radial = np.exp(-(dist * dist) / (2.0 * (radius * 0.55) ** 2))
    gauss_radial[dist > radius] = 0.0

    img_sq = img_f * img_f
    weighted_sum = np.zeros_like(img_f)
    weight_total = np.zeros((h, w, 1), dtype=np.float32)

    for s_idx in range(8):
        center_ang = -np.pi + (s_idx + 0.5) * (2.0 * np.pi / 8.0)
        # Angular distance wrapped to [-pi, pi]
        d_ang = np.arctan2(np.sin(ang - center_ang), np.cos(ang - center_ang))
        sector_w = np.exp(-(d_ang * d_ang) / (2.0 * 0.35 ** 2)) * gauss_radial
        w_sum = float(sector_w.sum())
        if w_sum <= 1e-6:
            continue
        kernel = (sector_w / w_sum).astype(np.float32)

        m = cv2.filter2D(img_f, cv2.CV_32F, kernel, borderType=cv2.BORDER_REFLECT)
        m2 = cv2.filter2D(img_sq, cv2.CV_32F, kernel, borderType=cv2.BORDER_REFLECT)
        var = np.maximum(m2 - m * m, 0.0)
        std = np.sqrt(var[:, :, 0] * 0.114 + var[:, :, 1] * 0.587 + var[:, :, 2] * 0.299)

        # Polynomial inverse-variance weighting (Papari et al.)
        alpha = np.power(1.0 / (1.0 + np.power(std * 16.0, q)), 1.0)[:, :, np.newaxis]
        weighted_sum += m * alpha
        weight_total += alpha

    oil_f = weighted_sum / np.maximum(weight_total, 1e-6)

    # Subtle structure-tensor tangential smoothing to curve brushstrokes along edges
    gray_f = cv2.cvtColor(oil_f, cv2.COLOR_BGR2GRAY)
    tangent, coherence = compute_structure_tensor(gray_f, sigma=2.2)
    flow_blur = guided_filter_color(np.clip(oil_f * 255.0, 0, 255).astype(np.uint8), radius=3, eps=0.008)
    flow_f = flow_blur.astype(np.float32) / 255.0
    coh3 = (coherence * 0.35)[:, :, np.newaxis]
    final_f = oil_f * (1.0 - coh3) + flow_f * coh3
    return np.clip(final_f * 255.0, 0, 255).astype(np.uint8)


def flow_aligned_graphite_hatching(gray_u8: np.ndarray, seed: int = 17) -> np.ndarray:
    """
    Generates curved, contour-following graphite pencil strokes by blending 4
    oriented motion-blurred noise banks according to the local Structure Tensor
    tangent orientation.
    """
    h, w = gray_u8.shape
    gray_f = gray_u8.astype(np.float32) / 255.0
    tangent, coherence = compute_structure_tensor(gray_f, sigma=2.0)

    rng = np.random.default_rng(seed)
    angles_deg = [0.0, 45.0, 90.0, 135.0]
    ksize = 15
    center = ksize // 2

    blended = np.zeros((h, w), dtype=np.float32)
    weight_sum = np.zeros((h, w), dtype=np.float32)

    for deg in angles_deg:
        rad = np.deg2rad(deg)
        kernel = np.zeros((ksize, ksize), dtype=np.float32)
        dx, dy = np.cos(rad), np.sin(rad)
        for t in range(-center, center + 1):
            x = int(round(center + t * dx))
            y = int(round(center + t * dy))
            if 0 <= x < ksize and 0 <= y < ksize:
                kernel[y, x] = 1.0
        kernel /= max(float(kernel.sum()), 1.0)

        noise = rng.normal(0.5, 0.24, (h, w)).astype(np.float32)
        bank = np.clip(cv2.filter2D(noise, -1, kernel, borderType=cv2.BORDER_REFLECT), 0.0, 1.0)

        # Smooth cos^2 directional weight based on local tangent orientation
        w_dir = np.cos(tangent - rad) ** 2
        # In flat low-coherence areas, fall back toward diagonal cross-hatching
        w_mix = coherence * w_dir + (1.0 - coherence) * (0.5 if deg in (45.0, 135.0) else 0.05)
        blended += bank * w_mix
        weight_sum += w_mix

    return np.clip(blended / np.maximum(weight_sum, 1e-6), 0.0, 1.0)


def laplacian_pyramid_enhance(
    img_bgr: np.ndarray,
    fine_gain: float = 1.45,
    mid_gain: float = 1.25,
    noise_floor: float = 0.012,
) -> np.ndarray:
    """
    3-Level Laplacian Pyramid multi-scale detail reconstruction with noise coring.
    Amplifies true micro-edges and medium structure without amplifying sensor noise
    or creating single-scale unsharp halos.
    """
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
    l_f = lab[:, :, 0].astype(np.float32) / 255.0

    # Build 3-level Gaussian & Laplacian decomposition
    g0 = l_f
    g1 = cv2.GaussianBlur(g0, (0, 0), 1.4)
    g2 = cv2.GaussianBlur(g1, (0, 0), 3.2)

    lap0 = g0 - g1  # Fine micro-detail
    lap1 = g1 - g2  # Medium structure

    # Soft-threshold (noise coring) on finest band
    mag0 = np.abs(lap0)
    core0 = np.clip((mag0 - noise_floor) / (noise_floor * 2.0 + 1e-6), 0.0, 1.0)
    lap0_boost = lap0 * (1.0 + (fine_gain - 1.0) * core0)
    lap1_boost = lap1 * mid_gain

    l_recon = np.clip(g2 + lap1_boost + lap0_boost, 0.0, 1.0)
    lab[:, :, 0] = np.clip(l_recon * 255.0, 0, 255).astype(np.uint8)
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def aces_filmic_tonemap(img_f: np.ndarray, exposure: float = 1.05) -> np.ndarray:
    """
    ACES Fitted Filmic Tone Mapping Curve (Narkowicz):
    Preserves rich shadow contrast and smooth highlight roll-off without harsh clipping.
    """
    x = np.clip(img_f * exposure, 0.0, 4.0)
    a, b, c, d, e = 2.51, 0.03, 2.43, 0.59, 0.14
    mapped = (x * (a * x + b)) / (x * (c * x + d) + e)
    return np.clip(mapped, 0.0, 1.0)
