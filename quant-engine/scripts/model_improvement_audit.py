"""在隔离目录对照真实历史快照；不访问网络、业务数据库或付费模型。"""

import argparse
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

from threadpoolctl import threadpool_limits

from etf_quant.close_models import CloseTrainRequest, train_close_model
from etf_quant.forward_models import ForwardTrainRequest, train_forward_model
from etf_quant.fund_models import FundTrainRequest, train_funds


def main():
    """同一输入训练36个隔离工件，分别保留历史成绩、生产截止与来源摘要。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--code-version", required=True)
    parser.add_argument("--cutoff", required=True)
    args = parser.parse_args()
    source, output = Path(args.input).resolve(), Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.environ["ETF_MODEL_DIR"] = str(output / "models")
    sources, records = {}, []

    def read(name):
        """校验快照来源字节，原始获取时间保持不变，不补造点时可用证据。"""
        path = source / name
        content = path.read_bytes()
        sources[name] = {"path": str(path), "sha256": hashlib.sha256(content).hexdigest()}
        return json.loads(content)

    def save(asset, record):
        """每个工件完成即保存阶段结果，失败不能被成功列表掩盖。"""
        row = {"asset": asset, **record}
        records.append(row)
        (output / "records.json").write_text(json.dumps(records, ensure_ascii=False, indent=2))
        print(asset, record["algorithm"], record["horizon"], record["id"], flush=True)

    with threadpool_limits(limits=1):
        for code in ("460300", "007169", "008701"):
            nav = read(f"nav-{code}.json")
            if nav["nature"] != "REAL" or not nav["complete"]:
                raise ValueError("COMPLETE_REAL_NAV_REQUIRED")
            trained = train_funds(
                FundTrainRequest(
                    fund_code=code,
                    observations=nav["observations"],
                    horizons=[5, 20, 60],
                    code_version=args.code_version,
                )
            )
            for record in trained["models"]:
                if record.get("status") != "TRAINED":
                    raise ValueError(f"FUND_MODEL_FAILED:{code}:{record}")
                save(code, record)
        calendar = read("calendar.json")["dates"]
        bars = {code: read(f"bars-{code}.json")["bars"] for code in ("510300", "510500", "159915")}
        for code, values in bars.items():
            if any(row["nature"] != "REAL" for row in values):
                raise ValueError("REAL_BARS_REQUIRED")
            for algorithm in ("lightgbm", "xgboost"):
                shared = {
                    "symbol": code,
                    "algorithm": algorithm,
                    "bars": values,
                    "benchmark": bars["510300"],
                    "trading_dates": calendar,
                    "training_cutoff_at": datetime.fromisoformat(args.cutoff),
                    "code_version": args.code_version,
                }
                save(code, train_forward_model(ForwardTrainRequest(**shared)))
                for horizon in (20, 60):
                    save(code, train_close_model(CloseTrainRequest(**shared, horizon=horizon)))
    summary = {
        "source_files": sources,
        "code_version": args.code_version,
        "cutoff": args.cutoff,
        "model_count": len(records),
        "paid_calls": 0,
        "business_database_writes": 0,
        "evidence_type": "EXPLORATORY_HISTORICAL_COMPARISON_NOT_FORWARD_PROOF",
        "limitations": [
            "HISTORICAL_FETCH_IS_NOT_STRICT_POINT_IN_TIME",
            "TEST_PERIOD_PREVIOUSLY_INSPECTED",
        ],
        "models": [
            {
                key: record[key]
                for key in (
                    "asset",
                    "id",
                    "algorithm",
                    "horizon",
                    "metrics",
                    "training_version",
                    "training_cutoff",
                    "evaluation_training_cutoff",
                    "fit_data_cutoff",
                    "evaluation_fit_data_cutoff",
                    "data_available_through",
                    "data_cutoff",
                    "production_training_range",
                    "selected_training_window",
                    "calibration_scheme",
                    "evaluation_calibration_scheme",
                    "production_calibration_reason",
                    "validation_status",
                )
                if key in record
            }
            for record in records
        ],
    }
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print("COMPLETED", output / "summary.json", flush=True)


if __name__ == "__main__":
    main()
