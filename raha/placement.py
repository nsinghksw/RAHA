"""Resource-aware placement: admissibility (Eq. 1), predictor p_k, cost J_k (Eq. 2).

Models (predictor coefficients, Platt calibration, latency quantiles and the
proposal assessor) are fitted by experiments/fit_models.py on the training
phase and frozen in a JSON file before the test phase is run.
"""
import json
import math
import time

import requests

from testbed import bed

TIER_ORDER = ["device", "edge", "cloud"]
FEATURES = ["a_stale", "a_lowrate", "a_hb", "a_svc", "n_jobs", "dev_cpu", "mem_avail", "data_used",
            "cfg_drift", "unexpected_topic", "log_err", "log_warn", "probe_fail", "probe_slow"]
DEVICE_M_MB, DEVICE_H_MB = 60, 150  # predicted working memory and required headroom of a device call


def sigmoid(z):
    return 1.0 / (1.0 + math.exp(-max(-30, min(30, z))))


class Placement:
    def __init__(self, models, cfg):
        self.m = models  # dict loaded from models.json (may be empty during training)
        self.cfg = cfg
        self.bw_est = {"edge": 100000.0, "cloud": 20000.0}  # nominal link rates, kb/s

    # ------------------------------------------------------------ probes and admission
    def probe(self, tier, timeout=2.0):
        spec = bed.TIERS[tier]
        t = time.monotonic()
        try:
            r = requests.get(f"http://127.0.0.1:{spec['url_port']}/v1/models", timeout=timeout)
            ok = r.status_code == 200
        except requests.RequestException:
            ok = False
        return ok, (time.monotonic() - t) * 1000

    def busy_jobs(self, snap):
        return sum(1 for p in snap["processes"] if p["cpu_pct"] > 20)

    def l95(self, tier, snap, rtt_ms):
        base = self.m.get("latency_q95", {}).get(tier, {"device": 20.0, "edge": 25.0, "cloud": 40.0}[tier])
        if tier == "device":
            # the device tier shares the endpoint CPU with any busy jobs
            return base * (1 + self.busy_jobs(snap))
        nbytes = len(json.dumps(snap["logs"])) + 6000
        return base + 6 * rtt_ms / 1000.0 + nbytes * 8 / (self.bw_est[tier] * 1000.0)

    def admissible(self, tier, snap, remaining_s, check_deadline=True):
        """Return (ok, info).  Hard constraints: reach, release, compatibility, freshness, memory;
        plus the residual-time test when check_deadline is set."""
        info = {}
        reach, rtt = self.probe(tier)
        info["reach"], info["rtt_ms"] = reach, round(rtt, 1)
        if not reach:
            return False, dict(info, reason="unreachable")
        if tier in self.cfg.get("release_denied_tiers", []):
            return False, dict(info, reason="release")
        if time.monotonic() - snap["t"] > self.cfg["snapshot_max_age_s"]:
            return False, dict(info, reason="stale snapshot")
        if tier == "device":
            avail = snap["resources"]["mem_avail_mb"]
            info["mem_avail_mb"] = avail
            if DEVICE_M_MB + DEVICE_H_MB > avail:
                return False, dict(info, reason="memory")
        L = self.l95(tier, snap, rtt)
        info["l95_s"] = round(L, 1)
        if check_deadline and L + self.cfg["v_s"] + self.cfg["s_s"] > remaining_s:
            return False, dict(info, reason="deadline")
        return True, dict(info, reason="ok")

    # ------------------------------------------------------------ estimates
    def p(self, tier, snap, rtt_ms):
        pm = self.m.get("predictor", {}).get(tier)
        if not pm:
            return 0.5
        x = [snap["features"][f] for f in FEATURES] + [min(rtt_ms, 2000) / 1000.0]
        z = pm["intercept"] + sum(c * (v - mu) / sd for c, v, mu, sd in zip(pm["coef"], x, pm["mu"], pm["sd"]))
        z = pm["platt_a"] * z + pm["platt_b"]
        return sigmoid(z)

    def q(self, tier, prop, snap):
        am = self.m.get("assessor")
        if not am:
            return 1.0
        x = assessor_features(tier, prop, snap)
        z = am["intercept"] + sum(c * v for c, v in zip(am["coef"], x))
        return sigmoid(z)

    def cost(self, tier, snap, info, p, use_quality=True):
        w = dict(self.cfg["weights"])
        if not use_quality:  # resource-only baseline: drop the success term, renormalize
            tot = w["L"] + w["E"] + w["N"] + w["C"]
            w = {k: (w[k] / tot if k != "F" else 0.0) for k in w}
        sc = self.cfg["scales"]
        L = info["l95_s"] + self.cfg["v_s"] + self.cfg["s_s"]
        ctx_chars = 2600
        N = 0 if tier == "device" else ctx_chars + 1500
        C = (ctx_chars / 3.5 + 600 + 100) if tier == "cloud" else 0.0
        return (w["L"] * L / sc["L0"] + w["N"] * N / sc["N0"] + w["C"] * C / sc["C0"]
                + w["F"] * (1 - p))


OPS_ORDER = ["restart_service", "restore_config", "failover_endpoint", "renice_process",
             "terminate_process", "purge_rotated_logs", "clean_tmp", "request_operator"]


def assessor_features(tier, prop, snap):
    """Proposal assessor inputs: tier, operation class, evidence coverage and
    simple evidence-consistency checks (no fault labels)."""
    op = prop.get("operation")
    cites = set(prop.get("cited_observations") or [])
    f = snap["features"]
    x = [float(tier == t) for t in TIER_ORDER]
    x += [float(op == o) for o in OPS_ORDER]
    x.append(len(cites) / 4.0)
    # consistency of the operation with observable symptoms
    consistent = {
        "restart_service": f["a_svc"] > 0 or f["probe_fail"] > 0,
        "restore_config": f["cfg_drift"] > 0,
        "failover_endpoint": f["probe_slow"] > 0 or f["probe_fail"] > 0,
        "renice_process": f["n_jobs"] > 0,
        "terminate_process": f["n_jobs"] > 0,
        "purge_rotated_logs": f["data_used"] > 0.9,
        "clean_tmp": f["data_used"] > 0.9,
        "request_operator": False,
    }.get(op, False)
    x.append(float(consistent))
    return x
