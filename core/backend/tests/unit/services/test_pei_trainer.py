"""Unit tests for PEI PatchCore trainer."""

import numpy as np
import pytest

from backend.app.services.pei_trainer import k_center_greedy, train_pei_model


class TestPeiTrainer:
    def test_k_center_greedy_basic(self):
        # 100 points, 16 dimensions
        np.random.seed(42)
        X = np.random.randn(100, 16).astype(np.float32)
        target_k = 20
        centers = k_center_greedy(X, target_k)
        assert centers.shape == (20, 16)

    def test_k_center_greedy_when_n_less_than_k(self):
        X = np.random.randn(10, 8).astype(np.float32)
        centers = k_center_greedy(X, 20)
        assert centers.shape == (10, 8)

    def test_train_pei_invalid_roi(self):
        img = np.zeros((100, 100, 3), dtype=np.uint8)
        # Invalid ROI width/height near 0
        with pytest.raises(ValueError, match="too small"):
            train_pei_model(img, [0.0, 0.0, 0.001, 0.001])
