"""基金与ETF共用的时间验证边界；不提供自动调参或修改历史预测的入口。"""

from itertools import pairwise

import numpy as np
from sklearn.linear_model import LogisticRegression

from etf_quant.models import logit

CALIBRATION_POLICY = "POSITIVE_SLOPE_OR_RAW_V1"


def positive_calibrator(probabilities, labels, seed=42):
    """校准只修正概率尺度，不用负斜率把原模型方向翻转；不合格时保留RAW原因。"""
    if len(np.unique(labels)) < 2:
        return None, "SINGLE_CLASS_CALIBRATION"
    calibrator = LogisticRegression(random_state=seed, max_iter=500)
    calibrator.fit(logit(probabilities), labels)
    if not np.isfinite(calibrator.coef_).all() or float(calibrator.coef_[0, 0]) <= 0:
        return None, "NON_POSITIVE_CALIBRATION_SLOPE"
    return calibrator, None


def rolling_splits(sample, anchor_column, label_column):
    """三段连续历史检验，训练标签严格早于本折首个特征；调用方先隔离最终测试。"""
    cuts = [int(len(sample) * fraction) for fraction in (0.4, 0.6, 0.8)] + [len(sample)]
    for start, end in pairwise(cuts):
        test = sample.iloc[start:end]
        if test.empty:
            continue
        history = sample.iloc[:start]
        history = history.loc[history[label_column] < test[anchor_column].iloc[0]]
        yield history, test
