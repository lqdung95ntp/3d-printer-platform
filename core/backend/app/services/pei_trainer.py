"""PEI Detection PatchCore Trainer and Calibrator.

Extracts ResNet-18 patch features from bare bed image ROI using ONNX Runtime,
computes k-Center Greedy Coreset to build memory_bank.npz, calculates threshold,
and hot-reloads the active detector into RAM.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

logger = logging.getLogger(__name__)


def k_center_greedy(features: np.ndarray, target_count: int) -> np.ndarray:
    """K-Center Greedy Coreset selection using vectorized NumPy distance matrices.

    Args:
        features: (N, D) float32 patch embeddings
        target_count: Target number of center vectors M

    Returns:
        (M, D) float32 coreset matrix
    """
    n, _ = features.shape
    if n <= target_count:
        return features.copy()

    # Pick first center as the point furthest from the mean feature vector
    mean_vec = np.mean(features, axis=0, keepdims=True)
    init_dist_sq = np.sum((features - mean_vec) ** 2, axis=1)
    centers = [int(np.argmax(init_dist_sq))]

    # Distances to the current set of centers
    min_dist_sq = np.sum((features - features[centers[0]]) ** 2, axis=1)

    for _ in range(1, target_count):
        new_center = int(np.argmax(min_dist_sq))
        centers.append(new_center)
        dist_sq_to_new = np.sum((features - features[new_center]) ** 2, axis=1)
        min_dist_sq = np.minimum(min_dist_sq, dist_sq_to_new)

    return features[centers]


def train_pei_model(
    image_bgr: np.ndarray,
    roi: tuple[float, float, float, float] | list[float],
    model_dir: Path | None = None,
) -> dict[str, Any]:
    """Train/calibrate PEI PatchCore model from a snapshot of the bare bed.

    Args:
        image_bgr: Full camera frame as BGR numpy array
        roi: Normalized ROI tuple (x_start, y_start, width, height) in 0.0-1.0
        model_dir: Optional directory containing backbone.onnx and config.json

    Returns:
        dict with success, threshold, vectors_count, elapsed_ms, etc.
    """
    import onnxruntime as ort

    from backend.app.services.plate_detection import get_pei_model_dir, reload_pei_detector

    if model_dir is None:
        model_dir = get_pei_model_dir()

    if not model_dir or not (model_dir / "backbone.onnx").exists():
        raise FileNotFoundError(f"backbone.onnx not found in model_dir: {model_dir}")

    t0 = time.time()
    h, w = image_bgr.shape[:2]
    rx, ry, rw, rh = roi
    x1 = max(0, min(w - 1, int(rx * w)))
    y1 = max(0, min(h - 1, int(ry * h)))
    x2 = max(x1 + 1, min(w, int((rx + rw) * w)))
    y2 = max(y1 + 1, min(h, int((ry + rh) * h)))

    crop = image_bgr[y1:y2, x1:x2]
    if crop.size == 0 or crop.shape[0] < 10 or crop.shape[1] < 10:
        raise ValueError("Selected ROI area is too small or invalid")

    # ImageNet normalization
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 1, 3)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 1, 3)

    def prep(img: np.ndarray) -> np.ndarray:
        resized = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2RGB), (256, 256), interpolation=cv2.INTER_LINEAR)
        norm = (resized.astype(np.float32) / 255.0 - mean) / std
        return np.transpose(norm, (2, 0, 1))[np.newaxis, ...]

    # Initialize ONNX inference session
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 4
    session = ort.InferenceSession(
        str(model_dir / "backbone.onnx"), sess_options=opts, providers=["CPUExecutionProvider"]
    )
    input_name = session.get_inputs()[0].name

    # Feature extraction on original crop + horizontal flip + mild brightness adjustment
    crops = [
        crop,
        cv2.flip(crop, 1),
        cv2.convertScaleAbs(crop, alpha=1.05, beta=5),
    ]

    all_features_list = []
    for c in crops:
        feats = session.run(None, {input_name: prep(c)})[0]  # (1024, 384)
        all_features_list.append(feats)

    all_features = np.vstack(all_features_list).astype(np.float32)  # (3072, 384)

    # Coreset selection: Target 1024 - 1536 vectors
    target_k = min(1536, len(all_features))
    memory_bank = k_center_greedy(all_features, target_k)

    # Compute self-distances of bare bed patches against new memory bank
    base_feats = all_features_list[0]
    mb_sq = np.sum(memory_bank**2, axis=1)
    dot = np.dot(base_feats, memory_bank.T)
    d_sq = np.maximum(0.0, np.sum(base_feats**2, axis=1, keepdims=True) + mb_sq[np.newaxis, :] - 2.0 * dot)
    min_d = np.sqrt(np.min(d_sq, axis=1))

    topk = max(1, int(len(min_d) * 0.01))
    s_bare = float(np.mean(np.partition(min_d, -topk)[-topk:]))

    # Calculate optimal threshold with safe margin
    # Bare bed typically has anomaly score 0.2 - 1.5; PEI plate is 5.0 - 12.0
    threshold = float(max(2.4, round(s_bare * 1.35 + 0.6, 2)))

    # Backup existing memory_bank.npz if present
    mb_file = model_dir / "memory_bank.npz"
    if mb_file.exists():
        backup_file = model_dir / "memory_bank.backup.npz"
        shutil.copy2(mb_file, backup_file)

    # Save new memory bank
    np.savez_compressed(mb_file, memory_bank=memory_bank)

    # Update config.json
    config_file = model_dir / "config.json"
    config_data = {}
    if config_file.exists():
        try:
            with open(config_file, encoding="utf-8") as f:
                config_data = json.load(f)
        except Exception:
            config_data = {}

    config_data["threshold"] = threshold
    config_data["roi"] = [x1, y1, x2, y2]
    config_data["roi_normalized"] = [rx, ry, rx + rw, ry + rh]
    config_data["feature_dim"] = int(memory_bank.shape[1])
    config_data["vectors_count"] = int(memory_bank.shape[0])
    config_data["calibrated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    with open(config_file, "w", encoding="utf-8") as f:
        json.dump(config_data, f, indent=2)

    # Hot-reload into RAM
    reload_pei_detector()

    elapsed_ms = round((time.time() - t0) * 1000.0, 1)
    logger.info(
        "Successfully calibrated PEI PatchCore model in %s ms. Vectors: %d, Threshold: %.2f",
        elapsed_ms,
        memory_bank.shape[0],
        threshold,
    )

    return {
        "success": True,
        "threshold": threshold,
        "vectors_count": int(memory_bank.shape[0]),
        "bare_bed_score": round(s_bare, 3),
        "elapsed_ms": elapsed_ms,
        "message": f"Model calibrated successfully in {elapsed_ms}ms (Threshold: {threshold})",
    }
