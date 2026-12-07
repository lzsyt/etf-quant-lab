"""基金5观测上涨概率与20/60观测净值变化；独立测试、不可变工件与冻结预测。"""

import hashlib
import json
import os
import threading
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path, PureWindowsPath
from typing import Literal
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRegressor
from pydantic import AwareDatetime, BaseModel, Field, field_validator
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import mean_absolute_error
from threadpoolctl import threadpool_limits
from xgboost import XGBClassifier, XGBRegressor

from etf_quant.forward_models import probability_diagnostics
from etf_quant.fund_data import FundCode, FundObservation, canonical_hash
from etf_quant.model_validation import (
    CALIBRATION_POLICY,
    positive_calibrator,
    rolling_splits,
)
from etf_quant.models import estimator, logit

FEATURES = ["return_5", "return_20", "return_60", "vol_20", "vol_60", "drawdown_60"]
FEATURE_VERSION = "fund-nav-trend-vol-drawdown-v1"
TARGET_VERSION = "fund-nav-change-20-60-v1"
SHORT_TARGET_VERSION = "fund-nav-up-5-v1"
TRAINING_VERSION = "fund-production-refit-monotone-v2"
TRAIN_LOCK = threading.Lock()
MODEL_FAMILIES = {
    "lightgbm": "FUND_NAV_LGBM_REGRESSOR",
    "xgboost": "FUND_NAV_XGB_REGRESSOR",
}
SHORT_MODEL_FAMILIES = {
    "lightgbm": "FUND_NAV_LGBM_CLASSIFIER",
    "xgboost": "FUND_NAV_XGB_CLASSIFIER",
}


class FundTrainRequest(BaseModel):
    """基金独立工件族，不能接收旧ETF方向模型。"""

    fund_code: FundCode
    observations: list[FundObservation] = Field(max_length=20000)
    horizons: list[int] = Field(default_factory=lambda: [20, 60], min_length=1, max_length=3)
    code_version: str = Field(default="UNKNOWN", max_length=80)
    algorithms: list[Literal["lightgbm", "xgboost"]] = Field(
        default_factory=lambda: ["lightgbm", "xgboost"], min_length=1, max_length=2
    )

    @field_validator("algorithms")
    @classmethod
    def unique_algorithms(cls, value):
        """每个算法在同次请求只训练一次，避免相同方案重复生成工件。"""
        if len(value) != len(set(value)):
            raise ValueError("DUPLICATE_FUND_ALGORITHM")
        return value


class FundPredictRequest(BaseModel):
    """只读取登记工件；未核验未来开放日时，不猜精确目标日期。"""

    fund_code: FundCode
    observations: list[FundObservation] = Field(max_length=20000)
    models: list[dict] = Field(max_length=6)
    generated_at: AwareDatetime | None = None
    target_dates: dict[str, date] = Field(default_factory=dict)
    calendar_source: str | None = None


class FundEvaluateRequest(BaseModel):
    """只返回可追加验证对象，原始冻结预测由Java保留且不可覆盖。"""

    forecast: dict
    observations: list[FundObservation] = Field(max_length=20000)
    evaluated_at: AwareDatetime | None = None


def fund_frame(observations, fund_code, cutoff=None):
    """只用本基金真实净值，按截止时间选择已观测修订；历史下载不宣称严格PIT。"""
    rows = []
    for item in observations:
        value = item if isinstance(item, FundObservation) else FundObservation.model_validate(item)
        if value.fund_code != fund_code:
            raise ValueError("FUND_CODE_MISMATCH")
        if value.nature != "REAL":
            raise ValueError("REAL_MODEL_REJECTS_DEMO")
        if value.quality_status == "REJECTED":
            continue
        # 初次可得时间不能替代本次修订的抓取时间；截止后取得的内容不能回灌过去预测。
        if cutoff and (value.first_observed_at > cutoff or value.fetched_at > cutoff):
            continue
        rows.append(value.model_dump(mode="json"))
    if not rows:
        raise ValueError("NAV_NOT_AVAILABLE_AT_CUTOFF")
    frame = pd.DataFrame(rows)
    frame = frame.sort_values(["nav_date", "first_observed_at", "fetched_at"])
    frame = frame.drop_duplicates("nav_date", keep="last").reset_index(drop=True)
    frame["nav"] = frame["unit_nav"].map(float)
    frame["session_index"] = np.arange(len(frame))
    daily = frame["nav"].pct_change(fill_method=None)
    for lag in (5, 20, 60):
        frame[f"return_{lag}"] = frame["nav"].pct_change(lag, fill_method=None)
    for lag in (20, 60):
        frame[f"vol_{lag}"] = daily.rolling(lag).std()
    frame["drawdown_60"] = frame["nav"] / frame["nav"].rolling(60).max() - 1
    return frame


def labels(frame, horizon):
    """标签按后续有效净值观测数计数，未公布的目标值不参与训练。"""
    if horizon not in (5, 20, 60):
        raise ValueError("UNSUPPORTED_FUND_HORIZON")
    result = frame.copy()
    result["target_index"] = result["session_index"] + horizon
    result["target_date"] = result["nav_date"].shift(-horizon)
    # 先用真实十进制净值计算标签，最后才转为训练数值；平盘不能因浮点误差变成上涨。
    prices = result["unit_nav"].map(Decimal)
    future = prices.shift(-horizon)
    result["target_return"] = [
        float(end / start - Decimal(1)) if pd.notna(end) else np.nan
        for start, end in zip(prices, future, strict=True)
    ]
    result["target_up"] = [
        float(end > start) if pd.notna(end) else np.nan
        for start, end in zip(prices, future, strict=True)
    ]
    return result.dropna(subset=FEATURES + ["target_return", "target_date"])


def purged_split(labeled):
    """固定时间顺序三分，训练标签早于验证首日，验证标签早于测试首日。"""
    size = len(labeled)
    validation_start = int(size * 0.60)
    test_start = int(size * 0.80)
    if size < 400:
        raise ValueError("INSUFFICIENT_MATURED_SAMPLES")
    val_boundary = int(labeled.iloc[validation_start]["session_index"])
    test_boundary = int(labeled.iloc[test_start]["session_index"])
    train = labeled.iloc[:validation_start]
    train = train[train["target_index"] < val_boundary]
    validation = labeled.iloc[validation_start:test_start]
    validation = validation[validation["target_index"] < test_boundary]
    test = labeled.iloc[test_start:]
    if min(len(train), len(validation), len(test)) < 40:
        raise ValueError("INSUFFICIENT_PURGED_SAMPLES")
    return train, validation, test


def new_regressor(algorithm="lightgbm"):
    """两个算法各自创建固定CPU单线程回归器，不能静默替换为另一种模型。"""
    if algorithm == "xgboost":
        return XGBRegressor(
            objective="reg:squarederror",
            n_estimators=100,
            max_depth=3,
            learning_rate=0.04,
            min_child_weight=30,
            reg_lambda=1.0,
            n_jobs=1,
            random_state=42,
            tree_method="hist",
            device="cpu",
            verbosity=0,
        )
    if algorithm != "lightgbm":
        raise ValueError("UNSUPPORTED_FUND_ALGORITHM")
    return LGBMRegressor(
        n_estimators=100,
        num_leaves=7,
        max_depth=3,
        learning_rate=0.04,
        min_child_samples=30,
        reg_lambda=1.0,
        n_jobs=1,
        random_state=42,
        verbosity=-1,
    )


def evaluation_metrics(actual, predicted, training_mean, horizon):
    """同时间同标签比较零收益和训练均值，并披露重叠样本依赖。"""
    actual = np.asarray(actual)
    predicted = np.asarray(predicted)
    return {
        "samples": len(actual),
        "approx_nonoverlapping_samples": len(actual) // horizon,
        "mae": str(float(mean_absolute_error(actual, predicted))),
        "zero_return_mae": str(float(np.mean(np.abs(actual)))),
        "training_mean_mae": str(float(np.mean(np.abs(actual - training_mean)))),
        "direction_accuracy": str(float(np.mean((actual > 0) == (predicted > 0)))),
        "always_up_accuracy": str(float(np.mean(actual > 0))),
        "always_non_up_accuracy": str(float(np.mean(actual <= 0))),
        "observations_are_independent": False,
        "overlap_warning": "OVERLAPPING_HORIZON_LABELS",
    }


def artifact_root():
    """工件限定在已有模型根目录下的基金命名空间，禁止任意路径加载。"""
    return Path(os.getenv("ETF_MODEL_DIR", ".runtime/models")).resolve() / "fund-nav"


def save_fund_artifact(
    model, metadata, calibrator=None, evaluation_model=None, evaluation_calibrator=None
):
    """生产与评估模型在同一不可变工件中分开保存，XGBoost均采用原生JSON。"""
    path = artifact_root() / (metadata["id"] + ".joblib")
    path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {"metadata": metadata}
    if metadata["algorithm"] == "xgboost":
        artifact["model_json"] = bytes(model.get_booster().save_raw(raw_format="json"))
        if evaluation_model is not None:
            artifact["evaluation_model_json"] = bytes(
                evaluation_model.get_booster().save_raw(raw_format="json")
            )
    else:
        artifact["model"] = model
        if evaluation_model is not None:
            artifact["evaluation_model"] = evaluation_model
    if metadata["horizon"] == 5:
        artifact["calibrator"] = calibrator
        artifact["evaluation_calibrator"] = evaluation_calibrator
    with path.open("xb") as handle:
        joblib.dump(artifact, handle)
    metadata["artifact_path"] = str(path)
    metadata["artifact_hash"] = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_suffix(".json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    return metadata


def probability_split(labeled):
    """5观测分类固定60/10/10/20切分，每段标签在下一段首个观测前结束。"""
    size = len(labeled)
    if size < 400:
        raise ValueError("INSUFFICIENT_MATURED_SAMPLES")
    cuts = (0, int(size * 0.6), int(size * 0.7), int(size * 0.8), size)
    sections = []
    for start, end in pairwise(cuts):
        part = labeled.iloc[start:end]
        if end < size:
            part = part[part["target_index"] < labeled.iloc[end]["session_index"]]
        sections.append(part)
    if min(map(len, sections)) < 30:
        raise ValueError("INSUFFICIENT_PURGED_PROBABILITY_SAMPLES")
    if sections[0]["target_up"].nunique() < 2:
        raise ValueError("SINGLE_CLASS_FIT")
    return tuple(sections)


def short_probability(model, frame, calibrator=None):
    """短期输出是真实分类概率，绝不从收益点估计伪造概率。"""
    raw = np.asarray(model.predict_proba(frame[FEATURES])[:, 1], dtype=float)
    values = raw if calibrator is None else calibrator.predict_proba(logit(raw))[:, 1]
    if not np.isfinite(values).all() or (values < 0).any() or (values > 1).any():
        raise ValueError("INVALID_MODEL_PROBABILITY")
    return values


def fund_range(section):
    """记录真实参与拟合的净值锚点与成熟标签边界，空校准段明确为空。"""
    return {
        "samples": len(section),
        "start": section.iloc[0]["nav_date"] if len(section) else None,
        "end": section.iloc[-1]["nav_date"] if len(section) else None,
        "last_label_date": section["target_date"].max() if len(section) else None,
    }


def select_short_candidate(fit, calibration, validation, algorithm):
    """RAW与正向Platt仅由验证概率误差选型，不依据最终测试挑选训练窗口。"""
    if fit["target_up"].nunique() < 2:
        raise ValueError("SINGLE_CLASS_FIT")
    model = estimator(algorithm, 42)
    model.fit(fit[FEATURES], fit["target_up"])
    calibrator, reason = positive_calibrator(
        short_probability(model, calibration), calibration["target_up"]
    )
    candidates, reports = {}, {}
    for scheme, fitted_calibrator in (("RAW", None), ("PLATT", calibrator)):
        if scheme == "PLATT" and reason:
            reports[scheme] = {"status": "SKIPPED", "reason": reason}
            continue
        report = probability_diagnostics(
            validation["target_up"], short_probability(model, validation, fitted_calibrator)
        )
        reports[scheme] = {"status": "SUCCEEDED", "validation": report}
        candidates[scheme] = fitted_calibrator
    selected = min(
        candidates,
        key=lambda key: (
            reports[key]["validation"]["brier_score"],
            reports[key]["validation"]["log_loss"],
            key != "RAW",
        ),
    )
    return model, candidates[selected], selected, reports, reports[selected]["validation"]


def production_short_model(sample, algorithm, scheme):
    """选型冻结后重训可见成熟历史，最近校准段仍与树拟合严格隔离。"""
    recent = sample
    size = min(120, len(recent) // 5) if scheme == "PLATT" else 0
    calibration = recent.iloc[-size:] if size else recent.iloc[:0]
    fit = recent.iloc[:-size] if size else recent
    if size:
        fit = fit.loc[fit["target_date"] < calibration.iloc[0]["nav_date"]]
    if fit["target_up"].nunique() < 2:
        raise ValueError("PRODUCTION_SINGLE_CLASS_FIT")
    model = estimator(algorithm, 42)
    model.fit(fit[FEATURES], fit["target_up"])
    calibrator, reason = None, None
    if size:
        calibrator, reason = positive_calibrator(
            short_probability(model, calibration), calibration["target_up"]
        )
    if reason:
        # 校准近期失效只能保留RAW，不把历史测试重新拿来挑选回退概率。
        fit, calibration, scheme = recent, recent.iloc[:0], "RAW"
        model = estimator(algorithm, 42)
        model.fit(fit[FEATURES], fit["target_up"])
    return model, calibrator, scheme, fit, calibration, reason


def fund_walk_forward(sample, algorithm, horizon):
    """三折完整重演过去选型、当时重训、后续评价，最终留出不进入任一折。"""
    folds = []
    for history, test in rolling_splits(sample, "nav_date", "target_date"):
        evidence = {"history": fund_range(history), "test": fund_range(test)}
        a, b = int(len(history) * 0.6), int(len(history) * 0.8)
        if a < 100:
            folds.append({**evidence, "status": "SKIPPED", "reason": "INSUFFICIENT_FIT_HISTORY"})
            continue
        fit = history.iloc[:a]
        fit = fit.loc[fit["target_date"] < history.iloc[a]["nav_date"]]
        validation = history.iloc[b:] if horizon == 5 else history.iloc[a:]
        if len(fit) < 40:
            folds.append({**evidence, "status": "SKIPPED", "reason": "INSUFFICIENT_PURGED_HISTORY"})
            continue
        if horizon == 5:
            calibration = history.iloc[a:b]
            calibration = calibration.loc[
                calibration["target_date"] < validation.iloc[0]["nav_date"]
            ]
            try:
                reference_model, reference_calibrator, scheme, _, _ = select_short_candidate(
                    fit, calibration, validation, algorithm
                )
                model, calibrator, actual_scheme, production_fit, production_cal, reason = (
                    production_short_model(history, algorithm, scheme)
                )
            except ValueError as error:
                if str(error) not in ("SINGLE_CLASS_FIT", "PRODUCTION_SINGLE_CLASS_FIT"):
                    raise
                folds.append({**evidence, "status": "SKIPPED", "reason": str(error)})
                continue
            raw = short_probability(model, test)
            report = probability_diagnostics(
                test["target_up"], short_probability(model, test, calibrator), raw
            )
            detail = {
                "selected_calibration": scheme,
                "production_calibration": actual_scheme,
                "production_calibration_reason": reason,
                "production_calibration_range": fund_range(production_cal),
                "raw_metrics": probability_diagnostics(test["target_up"], raw),
                "frequency_baseline": probability_diagnostics(
                    test["target_up"],
                    np.full(len(test), float(production_fit["target_up"].mean())),
                ),
                "static_reference": probability_diagnostics(
                    test["target_up"],
                    short_probability(reference_model, test, reference_calibrator),
                ),
            }
        else:
            production_fit = history
            model = new_regressor(algorithm)
            model.fit(production_fit[FEATURES], production_fit["target_return"])
            report = evaluation_metrics(
                test["target_return"],
                model.predict(test[FEATURES]),
                float(production_fit["target_return"].mean()),
                horizon,
            )
            reference_model = new_regressor(algorithm)
            reference_model.fit(fit[FEATURES], fit["target_return"])
            detail = {
                "static_reference": evaluation_metrics(
                    test["target_return"],
                    reference_model.predict(test[FEATURES]),
                    float(fit["target_return"].mean()),
                    horizon,
                )
            }
        report.update(
            approx_nonoverlapping_samples=len(test) // horizon,
            observations_are_independent=False,
            overlap_warning="OVERLAPPING_HORIZON_LABELS",
        )
        folds.append(
            {
                **evidence,
                **detail,
                "status": "SUCCEEDED",
                "production_fit": fund_range(production_fit),
                "metrics": report,
            }
        )
    return folds


def train_short_fund(request, frame, snapshot_hash, now):
    """冻结历史选型和测试后，再独立训练生产模型；两套工件和日期不可混用。"""
    sample = labels(frame, 5)
    fit, calibration, validation, test = probability_split(sample)
    records = []
    for algorithm in request.algorithms:
        model, selected_calibrator, selected, reports, val_report = select_short_candidate(
            fit, calibration, validation, algorithm
        )
        frequency = float(fit["target_up"].mean())
        baseline = probability_diagnostics(
            validation["target_up"], np.full(len(validation), frequency)
        )
        # 单类验证虽能计算Brier，但不能作为已证明两类区分能力的依据。
        eligible = (
            validation["target_up"].nunique() == 2
            and val_report["brier_score"] < baseline["brier_score"]
            and val_report["log_loss"] < baseline["log_loss"]
        )
        raw_test = short_probability(model, test)
        test_probabilities = short_probability(model, test, selected_calibrator)
        test_report = probability_diagnostics(test["target_up"], test_probabilities, raw_test)
        development = sample.loc[sample["target_date"] < test.iloc[0]["nav_date"]]
        walk_forward = fund_walk_forward(development, algorithm, 5)
        (
            production_model,
            production_calibrator,
            production_scheme,
            production_fit,
            production_calibration,
            production_reason,
        ) = production_short_model(sample, algorithm, selected)
        reasons = ["NO_FORWARD_EVIDENCE", "NOT_TOTAL_RETURN", "NOT_STRICT_PIT"]
        if not eligible:
            reasons.append("VALIDATION_BASELINES_NOT_BEATEN")
        if validation["target_up"].nunique() < 2:
            reasons.append("SINGLE_CLASS_VALIDATION")
        if test["target_up"].nunique() < 2:
            reasons.append("SINGLE_CLASS_TEST_AUC_UNDEFINED")
        for report in (val_report, test_report):
            report.update(
                approx_nonoverlapping_samples=report["samples"] // 5,
                observations_are_independent=False,
                overlap_warning="OVERLAPPING_HORIZON_LABELS",
            )
        metadata = {
            "id": f"fund-{request.fund_code}-{algorithm}-h5-{uuid.uuid4()}",
            "fund_code": request.fund_code,
            "horizon": 5,
            "algorithm": algorithm,
            "model_family": SHORT_MODEL_FAMILIES[algorithm],
            "status": "TRAINED",
            "nature": "REAL",
            "evidence_type": "HISTORICAL_RESEARCH",
            "capability": "PROBABILITY",
            "target_basis": "NAV_CHANGE",
            "target_version": SHORT_TARGET_VERSION,
            "feature_version": FEATURE_VERSION,
            "training_version": TRAINING_VERSION,
            "prediction_model_role": "FUND_FORWARD_PRODUCTION",
            "historical_predictions_model_role": "PURGED_HELD_OUT_EVALUATION",
            "generated_at": now.isoformat(),
            "fit_end_at": datetime.now(UTC).isoformat(),
            "training_cutoff": production_fit.iloc[-1]["target_date"],
            "evaluation_training_cutoff": fit.iloc[-1]["target_date"],
            "production_training_range": {
                "fit": fund_range(production_fit),
                "calibration": fund_range(production_calibration),
            },
            "production_training_policy": "EXPANDING_MATURED_HISTORY",
            "data_available_through": frame.iloc[-1]["nav_date"],
            "data_snapshot_id": snapshot_hash,
            "input_revisions": frame[["nav_date", "revision_hash", "first_observed_at"]].to_dict(
                "records"
            ),
            "code_version": request.code_version,
            "validation_status": "RESEARCH_ONLY" if eligible else "FAILED",
            "adjustment_eligible": False,
            "selection_policy": "VALIDATION_BRIER_LOGLOSS_MONOTONE_V2",
            "calibration_policy": CALIBRATION_POLICY,
            "candidate_selected_on_validation": eligible,
            "calibration_scheme": production_scheme,
            "evaluation_calibration_scheme": selected,
            "production_calibration_reason": production_reason,
            "probability_validation_status": "HISTORICAL_ONLY",
            "reason_codes": reasons,
            "metrics": {
                "validation": val_report,
                "test": test_report,
                "test_raw": probability_diagnostics(test["target_up"], raw_test),
                "validation_frequency_baseline": baseline,
                "test_frequency_baseline": probability_diagnostics(
                    test["target_up"], np.full(len(test), frequency)
                ),
                "frequency_baseline": frequency,
                "calibration_candidates": reports,
                "selection_frozen_before_test": True,
                "walk_forward": walk_forward,
            },
            "oos_predictions": [
                {
                    "signal_date": row.nav_date,
                    "target_date": row.target_date,
                    "raw_probability": str(float(raw)),
                    "probability": str(float(probability)),
                    "actual_return": str(float(row.target_return)),
                    "actual_up": bool(row.target_up),
                    "evaluation_type": "HISTORICAL_OOS",
                }
                for row, raw, probability in zip(
                    test.itertuples(), raw_test, test_probabilities, strict=True
                )
            ],
            "split": {
                **{
                    f"{name}_{field}": value
                    for name, part in zip(
                        ("train", "calibration", "validation", "test"),
                        (fit, calibration, validation, test),
                        strict=True,
                    )
                    for field, value in {
                        "count": len(part),
                        "start": part.iloc[0]["nav_date"],
                        "last_anchor": part.iloc[-1]["nav_date"],
                        "last_label_end": part.iloc[-1]["target_date"],
                    }.items()
                },
                "purged": True,
            },
            "global_feature_importance": dict(
                zip(FEATURES, map(float, model.feature_importances_), strict=True)
            ),
            "feature_explanation_type": "GLOBAL_IMPORTANCE_NOT_CAUSAL",
        }
        records.append(
            save_fund_artifact(
                production_model, metadata, production_calibrator, model, selected_calibrator
            )
        )
    return records


def train_funds(request: FundTrainRequest):
    """先隔离最终测试，再仅用验证集选择候选；保存失败研究证据和不可变工件。"""
    if len(set(request.horizons)) != len(request.horizons):
        raise ValueError("DUPLICATE_HORIZON")
    now = datetime.now(UTC)
    frame = fund_frame(request.observations, request.fund_code, now)
    snapshot_hash = canonical_hash(
        frame[["nav_date", "unit_nav", "revision_hash", "first_observed_at"]].to_dict("records")
    )
    result = []
    with TRAIN_LOCK, threadpool_limits(limits=1):
        for horizon in request.horizons:
            if horizon == 5:
                try:
                    result.extend(train_short_fund(request, frame, snapshot_hash, now))
                except ValueError as error:
                    for algorithm in request.algorithms:
                        result.append(
                            {
                                "fund_code": request.fund_code,
                                "horizon": 5,
                                "algorithm": algorithm,
                                "model_family": SHORT_MODEL_FAMILIES[algorithm],
                                "status": "INVALID_DATA",
                                "validation_status": "FAILED",
                                "reason_codes": [str(error)],
                            }
                        )
                continue
            try:
                sample = labels(frame, horizon)
                train, validation, test = purged_split(sample)
            except ValueError as error:
                # 数据条件共同不满足时仍为每个计划算法分别返回缺口，不制造成功模型。
                for algorithm in request.algorithms:
                    result.append(
                        {
                            "fund_code": request.fund_code,
                            "horizon": horizon,
                            "algorithm": algorithm,
                            "model_family": MODEL_FAMILIES[algorithm],
                            "status": "INVALID_DATA",
                            "validation_status": "FAILED",
                            "reason_codes": [str(error)],
                        }
                    )
                continue
            for algorithm in request.algorithms:
                model = new_regressor(algorithm)
                model.fit(train[FEATURES], train["target_return"])
                mean = float(train["target_return"].mean())
                val_result = evaluation_metrics(
                    validation["target_return"], model.predict(validation[FEATURES]), mean, horizon
                )
                candidate_selected = float(val_result["mae"]) < min(
                    float(val_result["zero_return_mae"]), float(val_result["training_mean_mae"])
                )
                test_predictions = model.predict(test[FEATURES])
                test_result = evaluation_metrics(
                    test["target_return"], test_predictions, mean, horizon
                )
                development = sample.loc[sample["target_date"] < test.iloc[0]["nav_date"]]
                walk_forward = fund_walk_forward(development, algorithm, horizon)
                production_fit = sample
                production_model = new_regressor(algorithm)
                production_model.fit(production_fit[FEATURES], production_fit["target_return"])
                model_id = f"fund-{request.fund_code}-{algorithm}-h{horizon}-{uuid.uuid4()}"
                metadata = {
                    "id": model_id,
                    "fund_code": request.fund_code,
                    "horizon": horizon,
                    "status": "TRAINED",
                    "nature": "REAL",
                    "evidence_type": "HISTORICAL_RESEARCH",
                    "capability": "RETURN_POINT",
                    "target_basis": "NAV_CHANGE",
                    "target_version": TARGET_VERSION,
                    "feature_version": FEATURE_VERSION,
                    "training_version": TRAINING_VERSION,
                    "prediction_model_role": "FUND_FORWARD_PRODUCTION",
                    "historical_predictions_model_role": "PURGED_HELD_OUT_EVALUATION",
                    "algorithm": algorithm,
                    "model_family": MODEL_FAMILIES[algorithm],
                    "generated_at": now.isoformat(),
                    "fit_end_at": datetime.now(UTC).isoformat(),
                    "training_cutoff": production_fit.iloc[-1]["target_date"],
                    "evaluation_training_cutoff": train.iloc[-1]["target_date"],
                    "production_training_range": {"fit": fund_range(production_fit)},
                    "production_training_policy": "EXPANDING_MATURED_HISTORY",
                    "data_available_through": frame.iloc[-1]["nav_date"],
                    "data_snapshot_id": snapshot_hash,
                    "input_revisions": frame[
                        ["nav_date", "revision_hash", "first_observed_at"]
                    ].to_dict("records"),
                    "code_version": request.code_version,
                    "validation_status": "RESEARCH_ONLY" if candidate_selected else "FAILED",
                    "adjustment_eligible": False,
                    "selection_policy": "VALIDATION_MAE_BEATS_ZERO_AND_TRAIN_MEAN_V1",
                    "candidate_selected_on_validation": candidate_selected,
                    "reason_codes": ["NO_FORWARD_EVIDENCE", "NOT_TOTAL_RETURN", "NOT_STRICT_PIT"],
                    "metrics": {
                        "validation": val_result,
                        "test": test_result,
                        "walk_forward": walk_forward,
                        "selection_frozen_before_test": True,
                    },
                    "oos_predictions": [
                        {
                            "signal_date": row.nav_date,
                            "target_date": row.target_date,
                            "point_return": str(float(value)),
                            "actual_return": str(float(row.target_return)),
                            "evaluation_type": "HISTORICAL_OOS",
                        }
                        for row, value in zip(test.itertuples(), test_predictions, strict=True)
                    ],
                    "split": {
                        "train_count": len(train),
                        "validation_count": len(validation),
                        "test_count": len(test),
                        "train_start": train.iloc[0]["nav_date"],
                        "train_last_anchor": train.iloc[-1]["nav_date"],
                        "train_last_label_end": train.iloc[-1]["target_date"],
                        "validation_start": validation.iloc[0]["nav_date"],
                        "validation_last_label_end": validation.iloc[-1]["target_date"],
                        "test_start": test.iloc[0]["nav_date"],
                        "test_last_label_end": test.iloc[-1]["target_date"],
                        "purged": True,
                    },
                    "global_feature_importance": dict(
                        zip(FEATURES, map(float, model.feature_importances_), strict=True)
                    ),
                    "feature_explanation_type": "GLOBAL_IMPORTANCE_NOT_CAUSAL",
                }
                if not candidate_selected:
                    metadata["reason_codes"].append("VALIDATION_BASELINES_NOT_BEATEN")
                result.append(
                    save_fund_artifact(production_model, metadata, evaluation_model=model)
                )
    return {"fund_code": request.fund_code, "models": result, "nature": "REAL"}


def load_fund_model(record, fund_code, *, evaluation=False):
    """校验受控路径和摘要，工件内外身份、算法及真实模型类型必须一致。"""
    stored_path = record["artifact_path"]
    windows_path = PureWindowsPath(stored_path)
    if os.name != "nt" and windows_path.is_absolute():
        # Windows迁移到WSL时只重定位原专属目录中的同ID工件，不改写不可变历史或模型内容。
        # 父目录必须精确匹配；随后仍检查真实路径，拒绝穿越、换名和符号链接逃逸。
        if windows_path.parent != PureWindowsPath(r"C:\ETFQuantLab\models\fund-nav") or (
            windows_path.name != record["id"] + ".joblib"
        ):
            raise ValueError("MODEL_PATH_DENIED")
        path = (artifact_root() / windows_path.name).resolve()
    else:
        path = Path(stored_path).resolve()
    if not path.is_relative_to(artifact_root()) or path.suffix != ".joblib":
        raise ValueError("MODEL_PATH_DENIED")
    if not path.is_file():
        raise ValueError("MODEL_ARTIFACT_MISSING")
    if hashlib.sha256(path.read_bytes()).hexdigest() != record.get("artifact_hash"):
        raise ValueError("MODEL_ARTIFACT_HASH_MISMATCH")
    payload = joblib.load(path)
    metadata = payload["metadata"]
    algorithm = model_algorithm(metadata)
    registered_algorithm = model_algorithm(record)
    if metadata.get("horizon") not in (5, 20, 60):
        raise ValueError("MODEL_IDENTITY_MISMATCH_HORIZON")
    short = metadata.get("horizon") == 5
    target_version = SHORT_TARGET_VERSION if short else TARGET_VERSION
    if (
        metadata["fund_code"] != fund_code
        or metadata["feature_version"] != FEATURE_VERSION
        or metadata["target_version"] != target_version
        or algorithm != registered_algorithm
        or any(
            metadata.get(key) != record.get(key)
            for key in (
                "id",
                "fund_code",
                "horizon",
                "feature_version",
                "target_version",
                "nature",
                "capability",
                "target_basis",
                "calibration_scheme",
            )
        )
    ):
        raise ValueError("MODEL_IDENTITY_MISMATCH")
    if (short or metadata.get("training_version") == TRAINING_VERSION) and metadata != {
        key: value for key, value in record.items() if key not in ("artifact_path", "artifact_hash")
    }:
        # 新分类工件完整核验时间、规则和验证证据，不能仅改外层登记绕过时点或方案身份。
        # 旧20/60工件继续沿用既有字段兼容，不强制补写历史元数据。
        raise ValueError("MODEL_METADATA_MISMATCH")
    if algorithm == "xgboost":
        if "model" in payload or not isinstance(payload.get("model_json"), bytes):
            raise ValueError("MODEL_ALGORITHM_MISMATCH")
        model = (XGBClassifier if short else XGBRegressor)(n_jobs=1, device="cpu")
        model.load_model(bytearray(payload["model_json"]))
        objective = "binary:logistic" if short else "reg:squarederror"
        if model.objective != objective or model.get_booster().feature_names != FEATURES:
            raise ValueError("MODEL_ALGORITHM_MISMATCH")
        payload["model"] = model
    elif (
        not isinstance(payload.get("model"), LGBMClassifier if short else LGBMRegressor)
        or "model_json" in payload
    ):
        raise ValueError("MODEL_ALGORITHM_MISMATCH")
    if short:
        calibrator = payload.get("calibrator")
        scheme = metadata.get("calibration_scheme")
        if not (
            scheme == "RAW"
            and calibrator is None
            or scheme == "PLATT"
            and isinstance(calibrator, LogisticRegression)
        ):
            raise ValueError("MODEL_CALIBRATION_IDENTITY_MISMATCH")
    if evaluation and metadata.get("prediction_model_role") == "FUND_FORWARD_PRODUCTION":
        # 历史成绩只能由评估模型复核，不能用已经学习后续数据的生产模型回测。
        if algorithm == "xgboost":
            evaluation_model = (XGBClassifier if short else XGBRegressor)(n_jobs=1, device="cpu")
            evaluation_model.load_model(bytearray(payload["evaluation_model_json"]))
            payload["model"] = evaluation_model
        else:
            payload["model"] = payload["evaluation_model"]
        if short:
            payload["calibrator"] = payload["evaluation_calibrator"]
    return payload


def model_algorithm(metadata):
    """旧无算法字段的原基金工件仅兼容LightGBM，未知算法或矛盾族标记一律拒绝。"""
    algorithm = metadata.get("algorithm", "lightgbm")
    if not isinstance(algorithm, str) or algorithm not in MODEL_FAMILIES:
        raise ValueError("UNSUPPORTED_FUND_ALGORITHM")
    families = SHORT_MODEL_FAMILIES if metadata.get("horizon") == 5 else MODEL_FAMILIES
    if metadata.get("model_family") != families[algorithm]:
        raise ValueError("MODEL_ALGORITHM_MISMATCH")
    return algorithm


def predict_funds(request: FundPredictRequest):
    """生成真实端点，不插值每日路径；资格不足仍保留研究预测及原因。"""
    generated = request.generated_at or datetime.now(UTC)
    if generated > datetime.now(UTC):
        raise ValueError("GENERATION_IN_FUTURE")
    frame = fund_frame(request.observations, request.fund_code, generated)
    latest = frame.iloc[-1]
    if latest[FEATURES].isna().any():
        raise ValueError("INSUFFICIENT_FEATURE_HISTORY")
    snapshot = canonical_hash(
        frame[["nav_date", "unit_nav", "revision_hash", "first_observed_at"]].to_dict("records")
    )
    forecasts = []
    for record in request.models:
        payload = load_fund_model(record, request.fund_code)
        metadata = payload["metadata"]
        if datetime.fromisoformat(metadata["fit_end_at"]) > generated:
            raise ValueError("MODEL_FIT_AFTER_GENERATION")
        horizon = metadata["horizon"]
        short = horizon == 5
        target = request.target_dates.get(str(horizon))
        if target and (not request.calendar_source or str(target) <= latest["nav_date"]):
            raise ValueError("TARGET_CALENDAR_EVIDENCE_REQUIRED")
        reasons = list(metadata["reason_codes"])
        if not target:
            reasons.append("CALENDAR_UNVERIFIED")
        if (generated.date() - date.fromisoformat(latest["nav_date"])).days > 7:
            reasons.append("NAV_STALE")
        if (generated - datetime.fromisoformat(metadata["fit_end_at"])).days > 45:
            reasons.append("MODEL_STALE")
        with threadpool_limits(limits=1):
            value = float(
                short_probability(payload["model"], frame.iloc[-1:], payload.get("calibrator"))[0]
                if short
                else payload["model"].predict(frame.iloc[-1:][FEATURES])[0]
            )
        if not np.isfinite(value):
            raise ValueError("INVALID_MODEL_OUTPUT")
        forecasts.append(
            {
                "id": str(uuid.uuid4()),
                "fund_code": request.fund_code,
                "nature": "REAL",
                "evidence_type": "FORWARD_VALIDATION",
                "status": "FROZEN",
                "capability": "PROBABILITY" if short else "RETURN_POINT",
                "target_basis": "NAV_CHANGE",
                "target_version": SHORT_TARGET_VERSION if short else TARGET_VERSION,
                "feature_version": FEATURE_VERSION,
                "horizon_unit": "FUND_NAV_OBSERVATIONS",
                "generated_at": generated.isoformat(),
                "frozen_at": generated.isoformat(),
                "input_cutoff_at": generated.isoformat(),
                "data_available_through": latest["nav_date"],
                "anchor_date": latest["nav_date"],
                "anchor_value": latest["unit_nav"],
                "anchor_revision_hash": latest["revision_hash"],
                "model_version_id": metadata["id"],
                "algorithm": model_algorithm(metadata),
                "calibration_scheme": metadata.get("calibration_scheme"),
                "probability_validation_status": ("HISTORICAL_ONLY" if short else None),
                "model_family": metadata["model_family"],
                "model_artifact_hash": record["artifact_hash"],
                "data_snapshot_id": snapshot,
                "training_cutoff": metadata["training_cutoff"],
                "fit_end_at": metadata["fit_end_at"],
                "validation_status": metadata["validation_status"],
                "adjustment_eligible": False,
                "reason_codes": reasons,
                "calendar_source": request.calendar_source,
                "daily_path": None,
                "news_analysis_id": None,
                "news_usage": "NOT_USED",
                "usage_mode": "MODEL_ONLY",
                "points": [
                    {
                        "horizon": horizon,
                        "target_date": str(target) if target else None,
                        "point_return": None if short else str(value),
                        "probability_up": str(value) if short else None,
                        "quantiles": None,
                        "actual_value": None,
                        "actual_return": None,
                        "evaluation_status": "NOT_DUE" if target else "CALENDAR_UNVERIFIED",
                    }
                ],
            }
        )
    return {"fund_code": request.fund_code, "forecasts": forecasts, "nature": "REAL"}


def fund_forecast_error(point, actual_return):
    """上涨概率按Brier评价，幅度按绝对误差评价，两类输出不互相冒充。"""
    actual_up = actual_return > 0
    if point.get("probability_up") is not None:
        probability = Decimal(str(point["probability_up"]))
        if not probability.is_finite() or not 0 <= probability <= 1:
            raise ValueError("INVALID_FROZEN_PROBABILITY")
        return {
            "actual_up": actual_up,
            "brier_score": str((probability - Decimal(int(actual_up))) ** 2),
        }
    return {"absolute_error": str(abs(actual_return - Decimal(point["point_return"])))}


def evaluate_fund(request: FundEvaluateRequest):
    """按冻结目标或后续实际净值观测验证，不回写或猜测未来目标日期。"""
    now = request.evaluated_at or datetime.now(UTC)
    forecast = request.forecast
    point = forecast["points"][0]
    target = point.get("target_date")
    result = {
        "forecast_id": forecast["id"],
        "evaluated_at": now.isoformat(),
        "actual_value": None,
        "actual_return": None,
        "actual_data_version": None,
        "evaluation_status": "CALENDAR_UNVERIFIED",
    }
    if not target:
        # 模型标签按有效净值观测数计算；交易所日历不能替代基金实际公布的净值。
        # 对旧冻结预测只追加评价，不回填当时无法预知的目标日期。
        if forecast.get("horizon_unit") != "FUND_NAV_OBSERVATIONS":
            return result
        horizon = point.get("horizon")
        if horizon not in (5, 20, 60) or not forecast.get("anchor_date"):
            return result
        anchor = date.fromisoformat(forecast["anchor_date"])
        available = {}
        for row in request.observations:
            if (
                row.fund_code != forecast["fund_code"]
                or row.nature != "REAL"
                or row.quality_status == "REJECTED"
                or row.first_observed_at > now
                or row.fetched_at > now
                or not anchor < row.nav_date <= now.astimezone(ZoneInfo("Asia/Shanghai")).date()
            ):
                continue
            previous = available.get(row.nav_date)
            if previous is None or (row.first_observed_at, row.fetched_at) > (
                previous.first_observed_at,
                previous.fetched_at,
            ):
                available[row.nav_date] = row
        days = sorted(available)
        if len(days) < horizon:
            return result | {
                "evaluation_status": "WAITING_OBSERVATIONS",
                "observations_after_anchor": len(days),
                "required_observations": horizon,
            }
        actual = available[days[horizon - 1]]
        actual_return = actual.unit_nav / Decimal(forecast["anchor_value"]) - 1
        return result | {
            "evaluation_status": "EVALUATED",
            "actual_target_date": actual.nav_date.isoformat(),
            "target_date_origin": "OBSERVED_FUND_NAV",
            "observations_after_anchor": horizon,
            "required_observations": horizon,
            "calendar_warning": "NAV_OBSERVATION_COMPLETENESS_UNVERIFIED",
            "actual_value": str(actual.unit_nav),
            "actual_return": str(actual_return),
            "actual_data_version": actual.revision_hash,
            **fund_forecast_error(point, actual_return),
        }
    if date.fromisoformat(target) > now.date():
        return result | {"evaluation_status": "NOT_DUE"}
    candidates = [
        row
        for row in request.observations
        if row.fund_code == forecast["fund_code"]
        and str(row.nav_date) == target
        and row.first_observed_at <= now
        and row.fetched_at <= now
        and row.nature == "REAL"
        and row.quality_status != "REJECTED"
    ]
    if not candidates:
        return result | {"evaluation_status": "WAITING_DATA"}
    actual = max(candidates, key=lambda row: row.first_observed_at)
    actual_return = actual.unit_nav / Decimal(forecast["anchor_value"]) - 1
    return result | {
        "evaluation_status": "EVALUATED",
        "actual_value": str(actual.unit_nav),
        "actual_return": str(actual_return),
        "actual_data_version": actual.revision_hash,
        **fund_forecast_error(point, actual_return),
    }
