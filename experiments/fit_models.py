"""Fit the placement predictor p_k, Platt calibration, latency quantiles and the
proposal assessor from the training phase only.  Writes experiments/models.json,
which is frozen before the test phase.

  python -m experiments.fit_models
"""
import json
import math
import os
import sys

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold, cross_val_predict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from raha.placement import FEATURES, TIER_ORDER, assessor_features  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(phase):
    out = []
    for line in open(os.path.join(ROOT, "data", f"{phase}.jsonl")):
        r = json.loads(line)
        if not r.get("excluded"):
            out.append(r)
    return out


def ece(p, y, bins=5):
    p, y = np.asarray(p), np.asarray(y)
    e = 0.0
    for i in range(bins):
        m = (p >= i / bins) & (p < (i + 1) / bins if i < bins - 1 else p <= 1)
        if m.any():
            e += m.mean() * abs(p[m].mean() - y[m].mean())
    return float(e)


def fit_logit(X, y, C=0.5):
    X, y = np.asarray(X, float), np.asarray(y, int)
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1.0
    Z = (X - mu) / sd
    if len(set(y)) < 2:  # degenerate tier: constant smoothed rate
        rate = (y.sum() + 1) / (len(y) + 2)
        return {"coef": [0.0] * X.shape[1], "intercept": math.log(rate / (1 - rate)),
                "mu": mu.tolist(), "sd": sd.tolist(), "platt_a": 1.0, "platt_b": 0.0,
                "n": int(len(y)), "pos": int(y.sum()), "cv_brier": None, "cv_ece": None}
    lr = LogisticRegression(C=C, max_iter=2000).fit(Z, y)
    k = min(4, int(min(np.bincount(y))))
    if k >= 2:
        z = cross_val_predict(LogisticRegression(C=C, max_iter=2000), Z, y,
                              cv=StratifiedKFold(k, shuffle=True, random_state=0), method="decision_function")
        pl = LogisticRegression(C=1e6, max_iter=2000).fit(z.reshape(-1, 1), y)
        a, b = float(pl.coef_[0][0]), float(pl.intercept_[0])
        pcv = 1 / (1 + np.exp(-(a * z + b)))
        brier, e = float(np.mean((pcv - y) ** 2)), ece(pcv, y)
    else:
        a, b, brier, e = 1.0, 0.0, None, None
    return {"coef": lr.coef_[0].tolist(), "intercept": float(lr.intercept_[0]), "mu": mu.tolist(),
            "sd": sd.tolist(), "platt_a": a, "platt_b": b, "n": int(len(y)), "pos": int(y.sum()),
            "cv_brier": brier, "cv_ece": e}


def main():
    recs = load("train")
    models = {"predictor": {}, "latency_q95": {}, "fit_on": "data/train.jsonl", "n_train_runs": len(recs)}
    for t in TIER_ORDER:
        X, y, lat = [], [], []
        for r in recs:
            if r["strategy"] != f"iso_{t}" or not r["attempts"]:
                continue
            a = r["attempts"][0]
            rtt = (a.get("candidates", {}).get(t) or {}).get("rtt_ms", 0.0) or 0.0
            X.append([a["features"][f] for f in FEATURES] + [min(rtt, 2000) / 1000.0])
            y.append(int(r["recovered"]))
            c = a.get("call")
            if c and c.get("status") in ("ok", "timeout", "schema_error"):
                lat.append(c["latency_s"])
        models["predictor"][t] = fit_logit(X, y)
        models["latency_q95"][t] = float(np.percentile(lat, 95)) if lat else None
    # proposal assessor: executed proposals in the training phase
    XA, yA = [], []
    for r in recs:
        for a in r["attempts"]:
            if a.get("proposal") and a.get("outcome") == "dispatched":
                snap = {"features": a["features"]}
                XA.append(assessor_features(a["tier"], a["proposal"], snap))
                yA.append(int(r["recovered"]))
    XA, yA = np.asarray(XA, float), np.asarray(yA, int)
    am = LogisticRegression(C=0.5, max_iter=2000).fit(XA, yA)
    models["assessor"] = {"coef": am.coef_[0].tolist(), "intercept": float(am.intercept_[0]),
                          "n": int(len(yA)), "pos": int(yA.sum())}
    # tau_a: threshold maximizing Youden's J on cross-validated assessor probabilities (training only)
    k = min(4, int(min(np.bincount(yA)))) if len(set(yA)) == 2 else 0
    if k >= 2:
        pa = cross_val_predict(LogisticRegression(C=0.5, max_iter=2000), XA, yA,
                               cv=StratifiedKFold(k, shuffle=True, random_state=0), method="predict_proba")[:, 1]
        best = max(np.arange(0.05, 0.61, 0.05),
                   key=lambda th: ((pa >= th) & (yA == 1)).sum() / max(1, (yA == 1).sum())
                   - ((pa >= th) & (yA == 0)).sum() / max(1, (yA == 0).sum()))
        models["tau_a"] = round(float(best), 2)
        models["assessor"]["cv_brier"] = float(np.mean((pa - yA) ** 2))
    else:
        models["tau_a"] = 0.05
    json.dump(models, open(os.path.join(ROOT, "experiments", "models.json"), "w"), indent=1)
    print(json.dumps({t: {k: v for k, v in m.items() if k in ("n", "pos", "cv_brier", "cv_ece")}
                      for t, m in models["predictor"].items()}, indent=1))
    print("latency_q95", models["latency_q95"], "tau_a", models["tau_a"], "assessor n", models["assessor"]["n"])


if __name__ == "__main__":
    main()
