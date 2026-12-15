"""Fit the live layer on predict_calls.sql's flagged p_cancel (`wch`, 2026-12-01).

p' = sigmoid(C + D * logit(p)), served on Vy situation rows whose summary is not «Ta neste/andre tog».
Fit on prd's decision log: Vy SX calls whose served p_cancel is the model's own (no declared
cancellation), one row per (situation, call, 15-min slot), labelled with the boarding call's
cancellation from varsel_decision_outcomes, weighted so each (situation, call) counts once.

Two traps, both silent:
  * Once the layer is live the log stores the CORRECTED p. --layer-since <first deploy instant> maps
    those rows back through the C and D read from predict_calls.sql; fitting them as stored shrinks
    twice.
  * A cancel_platt* refit or a cancel_clf retrain changes the p the layer corrects. Start the window
    after it, and expect it thin: the 2026-12-01 fit had 8 calls above a served 0.8.
Before 2026-11-16 13:50 UTC (PR 414) Vy «Innstilt A–B» trains are dropped whole: their in-stretch
calls are declared cancelled now and the log cannot tell them from the rest.

FIT 2026-12-01 (2026-10-21..11-30): C = -2.284, D = 0.524; the first two thirds alone replay on the
last third at log-loss 0.073 against 0.088 served. ~1.1 GB billed (~$0.01).

--layer-since is the start of the 15-min slot in which prd's first rebuild with the layer finished: each
slot keeps its latest row and is compared by its start. A subject last decided earlier inside that slot
is mapped back wrongly, which is rare at a 2-3 min cycle.

    uv run --with pandas --with db-dtypes --with google-cloud-bigquery \
        python data/queries/fit_sx_cancel_live_layer.py --start 2026-10-21 --end 2026-11-30 --layer-since never
    # a window reaching past the deploy:
    #   ... --start 2026-11-16 --end <date> --layer-since <slot start>
"""

import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd
from google.cloud import bigquery

SQL_FILE = Path(__file__).resolve().parents[2] / "disruptions" / "api" / "predict_calls.sql"
PR414 = pd.Timestamp("2026-11-16 13:50", tz="UTC")

QUERY = r"""
WITH d AS (
  SELECT situation_number, jkey, call_date, stop_order, decided_at, cancel_probability, summary,
         IFNULL(et_cancelled, FALSE) OR IFNULL(destination_cancelled, FALSE) AS declared
  FROM `disruptions.varsel_decisions`
  WHERE DATE(decided_at) BETWEEN @start AND @end
    AND operator = 'VYG' AND trip_legs IS NULL AND NOT STARTS_WITH(situation_number, 'KIX:')
),
innstilt AS (
  SELECT DISTINCT jkey, call_date FROM d WHERE REGEXP_CONTAINS(IFNULL(summary, ''), r'^Innstilt [^–]+–[^–]+$')
),
lab AS (
  SELECT situation_number, jkey, call_date, stop_order, LOGICAL_OR(actual_cancelled) AS cancelled
  FROM `disruptions.varsel_decision_outcomes`
  WHERE call_date BETWEEN DATE_SUB(@start, INTERVAL 1 DAY) AND DATE_ADD(@end, INTERVAL 1 DAY)
    AND operator = 'VYG' AND actual_cancelled IS NOT NULL
  GROUP BY 1, 2, 3, 4
),
slots AS (
  SELECT situation_number, jkey, call_date, stop_order, TIMESTAMP_BUCKET(decided_at, INTERVAL 15 MINUTE) AS slot,
         ARRAY_AGG(STRUCT(cancel_probability AS pc, summary) ORDER BY decided_at DESC LIMIT 1)[OFFSET(0)] AS r
  FROM d WHERE NOT declared AND cancel_probability IS NOT NULL
  GROUP BY 1, 2, 3, 4, 5
)
SELECT s.situation_number, s.jkey, s.stop_order, s.slot, s.r.pc, s.r.summary,
       i.jkey IS NOT NULL AS innstilt_train, l.cancelled
FROM slots AS s
JOIN lab AS l USING (situation_number, jkey, call_date, stop_order)
LEFT JOIN innstilt AS i USING (jkey, call_date)
"""


def served_constants() -> tuple[float, float]:
    m = re.search(r"SELECT lead_bucket, (-?\d+\.\d+) \+ (\d+\.\d+) \* b, (\d+\.\d+) \* a", SQL_FILE.read_text())
    c, d, d_again = map(float, m.groups())
    assert d == d_again, "the intercept and slope must carry the same D"
    return c, d


def logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def fit(z, y, w):
    """Weighted logistic regression of y on (1, z) by Newton's method."""
    x = np.c_[np.ones_like(z), z]
    b = np.zeros(2)
    for _ in range(100):
        p = 1 / (1 + np.exp(-x @ b))
        step = np.linalg.solve(x.T @ (x * (w * p * (1 - p))[:, None]), x.T @ (w * (y - p)))
        b += step
        if np.abs(step).max() < 1e-10:
            return b
    raise RuntimeError("Newton did not converge")


def logloss(p, y, w):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return -np.sum(w * (y * np.log(p) + (1 - y) * np.log(1 - p))) / np.sum(w)


def selfcheck():
    rng = np.random.default_rng(1)
    z = rng.normal(-3, 2, 200_000)
    y = (rng.random(z.size) < 1 / (1 + np.exp(-(-2.0 + 0.6 * z)))).astype(float)
    c, d = fit(z, y, np.ones_like(z))
    assert abs(c + 2.0) < 0.05 and abs(d - 0.6) < 0.02, (c, d)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default="ent-smartavvik-prd")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--layer-since", required=True, help="first deploy instant of the layer (UTC), or 'never'")
    args = ap.parse_args()
    selfcheck()

    job = bigquery.QueryJobConfig(
        default_dataset=f"{args.project}.disruptions",
        query_parameters=[bigquery.ScalarQueryParameter("start", "DATE", args.start),
                          bigquery.ScalarQueryParameter("end", "DATE", args.end)])
    df = bigquery.Client(project=args.project).query(QUERY, job_config=job).to_dataframe()
    df = df[((df.slot >= PR414) | ~df.innstilt_train)
            & ~df.summary.fillna("").str.contains(r"^Ta (?:neste|andre) tog")].copy()
    z = logit(df.pc.to_numpy(float))
    if args.layer_since != "never":
        c0, d0 = served_constants()
        post = (df.slot >= pd.Timestamp(args.layer_since, tz="UTC")).to_numpy()
        z[post] = (z[post] - c0) / d0
    df["z"], df["y"] = z, df.cancelled.astype(float)
    df["w"] = 1.0 / df.groupby(["situation_number", "jkey", "stop_order"]).jkey.transform("size")

    days = np.sort(df.slot.dt.date.unique())
    early = df.slot.dt.date <= days[len(days) * 2 // 3 - 1]
    b = fit(df.z[early].to_numpy(), df.y[early].to_numpy(), df.w[early].to_numpy())
    late = df[~early]
    p_served = 1 / (1 + np.exp(-late.z))
    p_fit = 1 / (1 + np.exp(-(b[0] + b[1] * late.z)))
    print(f"out of time: log-loss on the last third {logloss(p_served, late.y, late.w):.4f} served "
          f"-> {logloss(p_fit, late.y, late.w):.4f} with the first two thirds' layer")

    c, d = fit(df.z.to_numpy(), df.y.to_numpy(), df.w.to_numpy())
    df["p_before"] = 1 / (1 + np.exp(-df.z))
    df["p_after"] = 1 / (1 + np.exp(-(c + d * df.z)))
    df["bucket"] = pd.cut(df.p_before, [0, 0.1, 0.3, 0.5, 0.65, 0.8, 1])
    print(df.groupby("bucket", observed=True).agg(slots=("y", "size"), calls=("jkey", "nunique"),
          before=("p_before", "mean"), after=("p_after", "mean"), cancelled=("y", "mean")).round(3).to_string())
    print(f"\nC = {c:.3f}, D = {d:.3f}  ->  wch: SELECT lead_bucket, {c:.3f} + {d:.3f} * b, {d:.3f} * a, ...")


if __name__ == "__main__":
    main()
