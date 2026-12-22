import logging
import os
import threading
from typing import Optional

import cv2
import numpy as np

logger = logging.getLogger("pixit.ai_models")

# Maximum dimension for neural style inference on CPU to keep latency (~1-3s) and RAM bounded.
NEURAL_MAX_DIM = int(os.environ.get("PIXIT_NEURAL_MAX_DIM", "768"))
DISABLE_NEURAL = os.environ.get("PIXIT_DISABLE_NEURAL", "0") == "1"

_model_lock = threading.Lock()
_animegan_models: dict = {}
_animegan_failed: set[str] = set()

_rembg_lock = threading.Lock()
_rembg_session = None
_rembg_failed = False


_ANIMEGAN_WEIGHT_URLS = {
    "face_paint_512_v2": "https://github.com/bryandlee/animegan2-pytorch/raw/main/weights/face_paint_512_v2.pt",
    "paprika": "https://github.com/bryandlee/animegan2-pytorch/raw/main/weights/paprika.pt",
    "celeba_distill": "https://github.com/bryandlee/animegan2-pytorch/raw/main/weights/celeba_distill.pt",
}


def _get_animegan_model(variant: str = "face_paint_512_v2"):
    """
    Lazy-loads and caches an AnimeGANv2 generator model using the local Generator
    architecture and cached .pt weights (auto-downloading once via httpx if missing).
    """
    if DISABLE_NEURAL or variant in _animegan_failed:
        return None

    if variant in _animegan_models:
        return _animegan_models[variant]

    with _model_lock:
        if variant in _animegan_models:
            return _animegan_models[variant]
        if variant in _animegan_failed:
            return None
        try:
            import torch
            from services.animegan_arch import Generator

            cache_dir = os.path.expanduser("~/.cache/pixit_models")
            os.makedirs(cache_dir, exist_ok=True)
            weight_path = os.path.join(cache_dir, f"{variant}.pt")

            if not os.path.exists(weight_path) or os.path.getsize(weight_path) < 1_000_000:
                url = _ANIMEGAN_WEIGHT_URLS.get(variant)
                if not url:
                    raise ValueError(f"Unknown AnimeGANv2 variant: {variant}")
                import httpx

                with httpx.stream("GET", url, follow_redirects=True, timeout=60) as resp:
                    resp.raise_for_status()
                    with open(weight_path, "wb") as f:
                        for chunk in resp.iter_bytes():
                            f.write(chunk)

            torch.set_grad_enabled(False)
            model = Generator()
            state = torch.load(weight_path, map_location="cpu", weights_only=True)
            model.load_state_dict(state)
            model.eval()
            _animegan_models[variant] = model
            logger.info("Loaded AnimeGANv2 model variant '%s' successfully.", variant)
            return model
        except Exception as exc:
            logger.warning("AnimeGANv2 ('%s') unavailable, using enhanced CV fallback: %s", variant, exc)
            _animegan_failed.add(variant)
            return None


def run_animegan(img_bgr: np.ndarray, variant: str = "face_paint_512_v2") -> Optional[np.ndarray]:
    """
    Runs AnimeGANv2 neural style transfer on a BGR uint8 image.
    Returns stylized BGR uint8 image at original dimensions, or None if unavailable.
    """
    model = _get_animegan_model(variant)
    if model is None:
        return None

    try:
        import torch

        orig_h, orig_w = img_bgr.shape[:2]

        # Scale down for fast CPU inference while preserving aspect ratio, aligned to multiples of 32
        scale = min(1.0, NEURAL_MAX_DIM / float(max(orig_h, orig_w)))
        infer_w = max(64, (int(orig_w * scale) // 32) * 32)
        infer_h = max(64, (int(orig_h * scale) // 32) * 32)

        resized = cv2.resize(img_bgr, (infer_w, infer_h), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 127.5 - 1.0
        tensor = torch.from_numpy(rgb).permute(2, 0, 1).unsqueeze(0)

        with torch.no_grad():
            out_tensor = model(tensor)

        out_np = out_tensor.squeeze(0).permute(1, 2, 0).cpu().numpy()
        out_np = np.clip((out_np + 1.0) * 127.5, 0, 255).astype(np.uint8)
        out_bgr = cv2.cvtColor(out_np, cv2.COLOR_RGB2BGR)

        if (infer_h, infer_w) != (orig_h, orig_w):
            out_bgr = cv2.resize(out_bgr, (orig_w, orig_h), interpolation=cv2.INTER_LANCZOS4)

        return out_bgr
    except Exception as exc:
        logger.warning("AnimeGANv2 inference failed for '%s': %s", variant, exc)
        return None


_U2NETP_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2netp.onnx"


def _get_u2net_session():
    """
    Lazy-loads and caches an onnxruntime InferenceSession for u2netp.onnx.
    Avoids rembg's heavy numba/pymatting import (~45s) and runs in ~0.2s on CPU.
    """
    global _rembg_session, _rembg_failed
    if DISABLE_NEURAL or _rembg_failed:
        return None
    if _rembg_session is not None:
        return _rembg_session

    with _rembg_lock:
        if _rembg_session is not None:
            return _rembg_session
        if _rembg_failed:
            return None
        try:
            import onnxruntime as ort

            candidates = [
                os.path.expanduser("~/.u2net/u2netp.onnx"),
                os.path.expanduser("~/.cache/pixit_models/u2netp.onnx"),
            ]
            model_path = next((p for p in candidates if os.path.exists(p) and os.path.getsize(p) > 1_000_000), None)

            if model_path is None:
                import httpx

                cache_dir = os.path.expanduser("~/.cache/pixit_models")
                os.makedirs(cache_dir, exist_ok=True)
                model_path = os.path.join(cache_dir, "u2netp.onnx")
                with httpx.stream("GET", _U2NETP_URL, follow_redirects=True, timeout=60) as resp:
                    resp.raise_for_status()
                    with open(model_path, "wb") as f:
                        for chunk in resp.iter_bytes():
                            f.write(chunk)

            sess_opts = ort.SessionOptions()
            sess_opts.inter_op_num_threads = 2
            sess_opts.intra_op_num_threads = 4
            _rembg_session = ort.InferenceSession(
                model_path,
                sess_options=sess_opts,
                providers=["CPUExecutionProvider"],
            )
            logger.info("Loaded u2netp ONNX segmentation session from %s.", model_path)
            return _rembg_session
        except Exception as exc:
            logger.warning("u2netp ONNX session unavailable, using GrabCut fallback: %s", exc)
            _rembg_failed = True
            return None


def get_subject_mask(img_bgr: np.ndarray) -> Optional[np.ndarray]:
    """
    Returns a smooth float32 foreground mask in [0.0, 1.0] of shape (H, W)
    using u2netp ONNX neural saliency, or None if unavailable.
    """
    session = _get_u2net_session()
    if session is None:
        return None

    try:
        h, w = img_bgr.shape[:2]
        rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
        resized = cv2.resize(rgb, (320, 320), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0

        # Standard ImageNet normalization expected by U2NetP
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        norm = (resized - mean) / std
        inp = np.transpose(norm, (2, 0, 1))[np.newaxis, :, :, :].astype(np.float32)

        input_name = session.get_inputs()[0].name
        outputs = session.run(None, {input_name: inp})
        pred = outputs[0][0, 0]

        # Min-max normalize saliency map
        p_min, p_max = float(pred.min()), float(pred.max())
        if p_max - p_min > 1e-6:
            pred = (pred - p_min) / (p_max - p_min)
        else:
            pred = np.zeros_like(pred)

        mask = cv2.resize(pred.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
        # Guided-filter alpha matting snaps the 320x320 saliency mask to full-res edges & hair strands
        from services.math_filters import guided_filter_gray

        guide = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
        mask = guided_filter_gray(guide, mask, radius=8, eps=1e-4)
        return np.clip(mask, 0.0, 1.0)
    except Exception as exc:
        logger.warning("Subject mask inference failed: %s", exc)
        return None


def remove_background_neural(img_bgr: np.ndarray) -> Optional[np.ndarray]:
    """
    Performs neural background removal using rembg (u2netp) with edge feathering
    and slight foreground color decontamination. Returns BGRA uint8 image or None.
    """
    mask = get_subject_mask(img_bgr)
    if mask is None:
        return None

    # Clean up faint background haze while preserving soft hair/edge transitions
    alpha = np.clip((mask - 0.08) / 0.84, 0.0, 1.0)
    alpha_u8 = (alpha * 255.0).astype(np.uint8)

    bgra = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2BGRA)
    bgra[:, :, 3] = alpha_u8
    return bgra
