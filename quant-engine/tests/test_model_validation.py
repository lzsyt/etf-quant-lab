"""校准方向、真实标签时间隔离与生产/评估工件的行为回归。"""

import numpy as np
import pandas as pd
import pytest

from etf_quant.model_validation import positive_calibrator, rolling_splits
from etf_quant.models import logit


def test_calibration_cannot_reverse_ranking():
    """反相关的独立校准样本不能把低原始概率变成高概率，必须明确拒用校准器。"""
    raw = np.linspace(0.05, 0.95, 120)
    calibrator, reason = positive_calibrator(raw, (raw < 0.5).astype(int))
    assert calibrator is None
    assert reason == "NON_POSITIVE_CALIBRATION_SLOPE"
    calibrated, reason = positive_calibrator(raw, (raw > 0.5).astype(int))
    assert reason is None
    assert (np.diff(calibrated.predict_proba(logit(raw))[:, 1]) > 0).all()


def test_single_class_calibration_never_creates_probability():
    """缺少一个类别时不能虚构有效校准结果。"""
    calibrator, reason = positive_calibrator(np.full(60, 0.7), np.ones(60))
    assert calibrator is None and reason == "SINGLE_CLASS_CALIBRATION"


@pytest.mark.parametrize("horizon", [5, 20, 60])
def test_rolling_splits_purge_by_label_end_not_row_count(horizon):
    """长周期与缺日样本按实际标签日期清除，三折测试连续且互不重复。"""
    days = pd.bdate_range("2020-01-01", periods=1200)
    frame = pd.DataFrame({"anchor": days[:-horizon], "label": days[horizon:]})
    frame = frame.drop(index=range(7, 80, 3))
    seen = set()
    for train, test in rolling_splits(frame, "anchor", "label"):
        assert train.label.max() < test.anchor.min()
        assert not seen.intersection(test.index)
        seen.update(test.index)
