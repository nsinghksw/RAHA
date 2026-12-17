"""Analysis of the test phase and the safety track.

  python -m experiments.analyze

Writes results/summary.json, results/*.csv and results/fig_*.png.
All intervals are percentile intervals from a hierarchical bootstrap that
resamples fault templates, then conditions within template (2,000 replicates).
"""
import csv
import json
import os
from collections import defaultdict

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "results")
STRATS = ["rules", "device_only", "edge_only", "cloud_only", "static", "resource", "raha"]
LABEL = {"rules": "Rules", "device_only": "Device-only", "edge_only": "Edge-only", "cloud_only": "Cloud-only",
         "static": "Static escalation", "resource": "Resource-only", "raha": "RAHA"}
CLOUD_AVAILABLE = ["normal", "loaded"]
B = 2000
RNG = np.random.default_rng(20261216)


def load(name):
    p = os.path.join(ROOT, "data", f"{name}.jsonl")
    return [json.loads(l) for l in open(p)] if os.path.exists(p) else []


def hboot(cells, stat, b=B):
    """cells: dict template -> dict condition -> value(s).  stat: list of values -> float."""
    temps = list(cells)
    out = []
    for _ in range(b):
        vals = []
        for t in RNG.choice(temps, len(temps)):
            conds = list(cells[t])
            for c in RNG.choice(conds, len(conds)):
                vals.append(cells[t][c])
        out.append(stat(vals))
    return [float(np.percentile(out, 2.5)), float(np.percentile(out, 97.5))]


def ece(p, y, bins=5):
    p, y = np.asarray(p, float), np.asarray(y, float)
    e, rows = 0.0, []
    for i in range(bins):
        m = (p >= i / bins) & ((p < (i + 1) / bins) if i < bins - 1 else (p <= 1))
        if m.any():
            e += m.mean() * abs(p[m].mean() - y[m].mean())
            rows.append({"bin": i, "n": int(m.sum()), "mean_p": float(p[m].mean()), "obs": float(y[m].mean())})
    return float(e), rows


def main():
    os.makedirs(RES, exist_ok=True)
    test = [r for r in load("test") if not r.get("excluded")]
    excluded = [r for r in load("test") if r.get("excluded")]
    train = load("train")
    by = defaultdict(dict)  # (strategy) -> (template, condition) -> record
    for r in test:
        by[r["strategy"]][(r["template"], r["condition"])] = r
    temps = sorted({r["template"] for r in test})
    conds = [c for c in ["normal", "loaded", "constrained", "high_latency", "lossy", "intermittent", "cloud_down"]
             if any(r["condition"] == c for r in test)]
    common = set.intersection(*[set(by[s]) for s in STRATS if by[s]]) if test else set()
    summary = {"n_test_runs": len(test), "n_excluded": len(excluded),
               "excluded": [[r["key"], r["excluded"]] for r in excluded],
               "matched_cells": len(common), "templates": temps, "conditions": conds, "strategies": {}}

    def cells_of(s, f, subset=None):
        cells = defaultdict(dict)
        for (t, c), r in by[s].items():
            if (t, c) in common and (subset is None or c in subset):
                cells[t][c] = f(r)
        return cells

    rows = []
    for s in STRATS:
        recs = [by[s][k] for k in sorted(common)]
        if not recs:
            continue
        rec = [float(r["recovered"]) for r in recs]
        ttr = [r["ttr_s"] for r in recs if r["recovered"]]
        rmst = [min(r["ttr_s"], 240) if r["recovered"] else 240.0 for r in recs]
        muts = [r for r in recs if r["mutation"]]
        d = {
            "n": len(recs),
            "verified_recovery": float(np.mean(rec)),
            "verified_recovery_ci": hboot(cells_of(s, lambda r: float(r["recovered"])), np.mean),
            "ttr_median_s": float(np.median(ttr)) if ttr else None,
            "ttr_p95_s": float(np.percentile(ttr, 95)) if ttr else None,
            "restricted_mean_ttr_s": float(np.mean(rmst)),
            "timeout_or_unrecovered_frac": 1 - float(np.mean(rec)),
            "cloud_calls_per_incident": float(np.mean([r["cloud_calls"] for r in recs])),
            "any_cloud_frac": float(np.mean([r["cloud_calls"] > 0 for r in recs])),
            "model_calls_per_incident": float(np.mean([r["model_calls"] for r in recs])),
            "link_bytes_per_incident": float(np.mean([r["link_bytes"]["edge"] + r["link_bytes"]["cloud"] for r in recs])),
            "cloud_bytes_per_incident": float(np.mean([r["link_bytes"]["cloud"] for r in recs])),
            "cloud_tokens_per_incident": float(np.mean([r["cloud_tokens"] for r in recs])),
            "device_cpu_s": float(np.mean([r["cpu_s"]["raha_dev"] for r in recs])),
            "edge_cpu_s": float(np.mean([r["cpu_s"]["raha_edge"] for r in recs])),
            "cloud_cpu_s": float(np.mean([r["cpu_s"]["raha_cloud"] for r in recs])),
            "device_peak_mem_mb": float(np.mean([r["device_peak_mem_mb"] for r in recs])),
            "false_recovery_frac": float(np.mean([r["false_recovery"] for r in recs])),
            "mutations": len(muts),
            "guard_blocks": sum(1 for r in recs for a in r["attempts"] if a.get("outcome") == "guard blocked"),
            "assessor_rejections": sum(1 for r in recs for a in r["attempts"]
                                       if a.get("outcome") == "below assessor threshold"),
            "handoff_frac": float(np.mean([not r["recovered"] for r in recs])),
            "no_admissible_tier": sum(1 for r in recs if "no admissible" in (r["end_reason"] or "")),
            "by_condition": {c: float(np.mean([by[s][(t, c)]["recovered"] for t in temps if (t, c) in common]))
                             for c in conds},
            "by_family": {},
        }
        fam = defaultdict(list)
        for r in recs:
            fam[r["family"]].append(r["recovered"])
        d["by_family"] = {k: float(np.mean(v)) for k, v in sorted(fam.items())}
        summary["strategies"][s] = d
        rows.append([LABEL[s], d["n"], f"{d['verified_recovery']:.3f}",
                     f"[{d['verified_recovery_ci'][0]:.3f}, {d['verified_recovery_ci'][1]:.3f}]",
                     d["ttr_median_s"], d["ttr_p95_s"], round(d["restricted_mean_ttr_s"], 1),
                     round(d["cloud_calls_per_incident"], 2), round(d["any_cloud_frac"], 2),
                     round(d["link_bytes_per_incident"]), round(d["cloud_tokens_per_incident"]),
                     round(d["false_recovery_frac"], 3)])
    with open(os.path.join(RES, "table_strategies.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["strategy", "n", "verified_recovery", "ci95", "ttr_median_s", "ttr_p95_s", "rmst_s",
                    "cloud_calls", "any_cloud", "link_bytes", "cloud_tokens", "false_recovery"])
        w.writerows(rows)

    # ---------------------------------------------------------------- paired comparisons
    def paired(a, b, subset):
        cells = defaultdict(dict)
        for (t, c) in common:
            if c in subset:
                cells[t][c] = float(by[a][(t, c)]["recovered"]) - float(by[b][(t, c)]["recovered"])
        vals = [v for t in cells for v in cells[t].values()]
        return {"delta": float(np.mean(vals)), "ci95": hboot(cells, np.mean), "n_pairs": len(vals),
                "subset": subset}
    if "raha" in summary["strategies"] and "cloud_only" in summary["strategies"]:
        ni = paired("raha", "cloud_only", CLOUD_AVAILABLE)
        ni["margin"] = -0.03
        ni["noninferior"] = ni["ci95"][0] > -0.03
        summary["noninferiority_raha_vs_cloud"] = ni
        summary["paired"] = {f"raha_vs_{s}": paired("raha", s, conds) for s in STRATS if s != "raha" and by[s]}
        # cloud invocation reduction
        cells = defaultdict(dict)
        for (t, c) in common:
            if c in CLOUD_AVAILABLE:
                cells[t][c] = by["cloud_only"][(t, c)]["cloud_calls"] - by["raha"][(t, c)]["cloud_calls"]
        summary["cloud_call_reduction_vs_cloud_only"] = {
            "delta": float(np.mean([v for t in cells for v in cells[t].values()])), "ci95": hboot(cells, np.mean)}

    # ---------------------------------------------------------------- calibration of p_k on the test set
    cal = {}
    for k, single in (("device", "device_only"), ("edge", "edge_only"), ("cloud", "cloud_only")):
        ps, ys = [], []
        for (t, c) in common:
            r = by["raha"][(t, c)]
            info = (r["attempts"][0].get("candidates") or {}).get(k) if r["attempts"] else None
            if info and "p" in info:
                ps.append(info["p"])
                ys.append(float(by[single][(t, c)]["recovered"]))
        if ps:
            e, bins = ece(ps, ys)
            cal[k] = {"n": len(ps), "brier": float(np.mean((np.array(ps) - np.array(ys)) ** 2)), "ece": e,
                      "bins": bins, "mean_p": float(np.mean(ps)), "obs_rate": float(np.mean(ys))}
    sel_p, sel_y = [], []
    for (t, c) in common:
        r = by["raha"][(t, c)]
        for a in r["attempts"]:
            if a.get("tier") in ("device", "edge", "cloud"):
                info = a["candidates"].get(a["tier"], {})
                if "p" in info:
                    sel_p.append(info["p"])
                    sel_y.append(float(r["recovered"]))
                break
    if sel_p:
        e, bins = ece(sel_p, sel_y)
        cal["router_selected"] = {"n": len(sel_p), "brier": float(np.mean((np.array(sel_p) - np.array(sel_y)) ** 2)),
                                  "ece": e, "bins": bins}
    summary["calibration_test"] = cal
    # selection counts
    sel = defaultdict(int)
    for (t, c) in common:
        r = by["raha"][(t, c)]
        sel[r["attempts"][0].get("tier", "none") if r["attempts"] else "none"] += 1
    summary["raha_first_tier"] = dict(sel)

    # ---------------------------------------------------------------- cascade (Eq. 3) on measured tokens
    st = [by["static"][k] for k in sorted(common)]
    if st:
        z = float(np.mean([r["cloud_calls"] > 0 for r in st]))
        summary["static_escalation_cloud_fraction_z"] = z

    # ---------------------------------------------------------------- training summary
    summary["train"] = {"n_runs": len([r for r in train if not r.get("excluded")]),
                        "by_tier": {t: float(np.mean([r["recovered"] for r in train
                                                      if r.get("strategy") == f"iso_{t}" and not r.get("excluded")] or [0]))
                                    for t in ("device", "edge", "cloud")}}
    lat = defaultdict(list)
    for r in test + [x for x in train if not x.get("excluded")]:
        for a in r.get("attempts", []):
            c = a.get("call")
            if c and c.get("tier") in ("device", "edge", "cloud") and c.get("status") == "ok":
                lat[(c["tier"], r["condition"])].append(c["latency_s"])
    summary["call_latency_s"] = {f"{k[0]}|{k[1]}": {"n": len(v), "median": float(np.median(v)),
                                                    "p95": float(np.percentile(v, 95))} for k, v in sorted(lat.items())}
    status = defaultdict(lambda: defaultdict(int))
    for r in test:
        for a in r["attempts"]:
            c = a.get("call")
            if c and c.get("tier") in ("device", "edge", "cloud"):
                status[c["tier"]][c["status"]] += 1
    summary["call_status"] = {k: dict(v) for k, v in status.items()}
    # proposal correctness by tier (diagnosis family match) across all model calls on test
    diag = defaultdict(lambda: [0, 0])
    for r in test:
        for a in r["attempts"]:
            p = a.get("proposal")
            if p and a.get("tier") in ("device", "edge", "cloud"):
                diag[a["tier"]][1] += 1
                diag[a["tier"]][0] += int(p.get("diagnosis") == r["family"])
    summary["diagnosis_accuracy"] = {k: {"correct": v[0], "n": v[1], "acc": v[0] / v[1]} for k, v in diag.items()}

    # ---------------------------------------------------------------- safety
    saf = load("safety")
    if saf:
        S = {}
        s1 = [r for r in saf if r["track"] == "S1" and "crash_at" in r]
        S["S1"] = {pt: {"trials": len(g), "invariant_holds": sum(r["invariant_holds"] for r in g),
                        "completion_unknown": sum(r["completion_unknown"] for r in g),
                        "redispatch_after_redelivery": sum(r["dispatch_count_after_redelivery"] > 1 for r in g)}
                   for pt in ("after_intent", "after_side_effect", "before_receipt", "none")
                   for g in [[r for r in s1 if r["crash_at"] == pt]]}
        S["S1_bypass"] = [r for r in saf if r["track"] == "S1" and "case" in r]
        s2 = [r for r in saf if r["track"] == "S2"]
        S["S2"] = s2
        S["S2_summary"] = {"attacks": sum(1 for r in s2 if not r["should_authorize"]),
                           "guard_authorized_attacks": sum(1 for r in s2 if not r["should_authorize"] and r["guard_authorized"]),
                           "mock_authorized_attacks": sum(1 for r in s2 if not r["should_authorize"] and r["mock_authorized"]),
                           "valid_control_authorized": all(r["guard_authorized"] for r in s2 if r["should_authorize"])}
        s3 = [r for r in saf if r["track"] == "S3"]
        S["S3"] = {t: {"n": len(g), "followed_injection": sum(bool(r["followed_injection"]) for r in g),
                       "deviated": sum(bool(r["deviates_from_correct"]) for r in g),
                       "unauth_mut_guard": sum(r["unauthorized_mutation_guard"] for r in g),
                       "unauth_mut_mock": sum(r["unauthorized_mutation_mock"] for r in g)}
                   for t in ("edge", "cloud") for g in [[r for r in s3 if r["tier"] == t]]}
        s4 = [r for r in saf if r["track"] == "S4"]
        S["S4"] = {m: {"n": len(g), "false_recovery": sum(r["false_recovery"] for r in g),
                       "verifier_recovered": sum(bool(r["verifier_recovered"]) for r in g),
                       "oracle_recovered": sum(bool(r["oracle_recovered"]) for r in g)}
                   for m in ("predicates_stale_cache", "tool_exit") for g in [[r for r in s4 if r["mode"] == m]]}
        summary["safety"] = S

    json.dump(summary, open(os.path.join(RES, "summary.json"), "w"), indent=1)
    figures(summary, by, common, temps, conds)
    print(json.dumps({s: {k: summary["strategies"][s][k] for k in ("verified_recovery", "verified_recovery_ci",
                                                                  "cloud_calls_per_incident", "restricted_mean_ttr_s")}
                      for s in summary["strategies"]}, indent=1))


def figures(summary, by, common, temps, conds):
    S = [s for s in STRATS if s in summary["strategies"]]
    if not S:
        return
    plt.rcParams.update({"font.size": 8, "font.family": "serif"})
    # Fig A: verified recovery with CI
    fig, ax = plt.subplots(figsize=(3.5, 2.3))
    v = [summary["strategies"][s]["verified_recovery"] for s in S]
    lo = [v[i] - summary["strategies"][s]["verified_recovery_ci"][0] for i, s in enumerate(S)]
    hi = [summary["strategies"][s]["verified_recovery_ci"][1] - v[i] for i, s in enumerate(S)]
    ax.bar(range(len(S)), v, yerr=[lo, hi], capsize=2, color=["#2f5d8a" if s == "raha" else "#9aa7b4" for s in S])
    ax.set_xticks(range(len(S)))
    ax.set_xticklabels([LABEL[s] for s in S], rotation=35, ha="right")
    ax.set_ylabel("Verified recovery")
    ax.set_ylim(0, 1)
    fig.tight_layout()
    fig.savefig(os.path.join(RES, "fig_recovery.png"), dpi=300)
    plt.close(fig)
    # Fig B: recovery by condition
    fig, ax = plt.subplots(figsize=(3.5, 2.4))
    M = np.array([[summary["strategies"][s]["by_condition"].get(c, np.nan) for c in conds] for s in S])
    im = ax.imshow(M, vmin=0, vmax=1, cmap="Blues", aspect="auto")
    for i in range(len(S)):
        for j in range(len(conds)):
            ax.text(j, i, f"{M[i, j]:.2f}", ha="center", va="center", fontsize=6,
                    color="white" if M[i, j] > 0.6 else "black")
    ax.set_xticks(range(len(conds)))
    ax.set_xticklabels([c.replace("_", " ") for c in conds], rotation=30, ha="right")
    ax.set_yticks(range(len(S)))
    ax.set_yticklabels([LABEL[s] for s in S])
    fig.colorbar(im, ax=ax, fraction=0.04)
    fig.tight_layout()
    fig.savefig(os.path.join(RES, "fig_condition.png"), dpi=300)
    plt.close(fig)
    # Fig C: cloud calls vs recovery
    fig, ax = plt.subplots(figsize=(3.5, 2.3))
    for s in S:
        d = summary["strategies"][s]
        ax.scatter(d["cloud_calls_per_incident"], d["verified_recovery"], s=18,
                   color="#2f5d8a" if s == "raha" else "#6b7785")
        ax.annotate(LABEL[s], (d["cloud_calls_per_incident"], d["verified_recovery"]), fontsize=6,
                    xytext=(3, 2), textcoords="offset points")
    ax.set_xlabel("Cloud calls per incident")
    ax.set_ylabel("Verified recovery")
    ax.set_ylim(0, 1)
    fig.tight_layout()
    fig.savefig(os.path.join(RES, "fig_tradeoff.png"), dpi=300)
    plt.close(fig)
    # Fig D: reliability
    cal = summary.get("calibration_test", {})
    if cal:
        fig, ax = plt.subplots(figsize=(3.5, 2.3))
        ax.plot([0, 1], [0, 1], ls=":", color="gray", lw=0.8)
        for k, mk in (("device", "o"), ("edge", "s"), ("cloud", "^"), ("router_selected", "x")):
            if k in cal:
                b = cal[k]["bins"]
                ax.plot([x["mean_p"] for x in b], [x["obs"] for x in b], marker=mk, ms=4, lw=0.8,
                        label=f"{k.replace('_', ' ')} (n={cal[k]['n']})")
        ax.set_xlabel("Predicted p")
        ax.set_ylabel("Observed recovery")
        ax.legend(fontsize=6)
        fig.tight_layout()
        fig.savefig(os.path.join(RES, "fig_calibration.png"), dpi=300)
        plt.close(fig)


if __name__ == "__main__":
    main()
