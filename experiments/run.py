"""Run the training or test phase.  Resumable: completed runs are skipped.

  python -m experiments.run --phase train
  python -m experiments.run --phase test
  python -m experiments.run --phase smoke     # rules strategy on all 16 templates

Each run: reset endpoint -> apply condition -> wait for a healthy baseline ->
inject fault -> detect -> run strategy -> benchmark oracle -> record.
Records are appended to data/<phase>.jsonl.
"""
import argparse
import json
import os
import platform
import random
import sys
import time

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from testbed import bed, faults, oracle  # noqa: E402
from raha import controller, observe, reasoner  # noqa: E402
from raha.executor import Executor  # noqa: E402
from raha.monitor import Monitor, EXPECTED_TOPIC, HB_TOPIC  # noqa: E402
from raha.placement import Placement  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")


def wait_healthy(mon, timeout=40):
    t = time.monotonic()
    good_since = None
    while time.monotonic() - t < timeout:
        ok = (not observe.alarms(mon)) and mon.rate(EXPECTED_TOPIC, 4.0) >= 0.75 and mon.age(HB_TOPIC) < 2
        if ok:
            good_since = good_since or time.monotonic()
            if time.monotonic() - good_since >= 4:
                return True
        else:
            good_since = None
        time.sleep(0.5)
    return False


def detect(mon, timeout=50):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        al = observe.alarms(mon)
        if al:
            return time.monotonic(), al
        time.sleep(0.25)
    return None, []


def done_keys(path):
    keys = set()
    if os.path.exists(path):
        for line in open(path):
            try:
                keys.add(json.loads(line)["key"])
            except (ValueError, KeyError):
                pass
    return keys


def run_one(key, phase, strategy, tmpl, cond_name, cond, seed, mon, ex, pl, cfg):
    random.seed(hash(key) & 0xFFFF)
    bed.set_background(0)
    bed.link_set(bed.PORTS["cloud_ctl"], **{"mode": "up", "rtt_ms": 20, "rate_kbps": 20000, "loss": 0.0})
    bed.reset_endpoint()
    for attempt in range(2):
        bed.set_background(cond["background"])
        if wait_healthy(mon):
            break
        bed.reset_endpoint()
    else:
        return {"key": key, "excluded": "invalid reset: baseline not healthy"}
    bed.link_set(bed.PORTS["cloud_ctl"], **dict(cond["link"], seed=seed))
    for c in ("edge_ctl", "cloud_ctl"):
        bed.link_reset(bed.PORTS[c])
    open(bed.cg_path("memory", "raha_dev") + "/memory.max_usage_in_bytes", "w").write("0")
    cpu0 = {g: bed.cg_cpu_ns(g) for g in bed.CGROUPS}
    inj = tmpl.inject()
    t_inj = time.monotonic()
    t_detect, al = detect(mon)
    if t_detect is None:
        return {"key": key, "excluded": "fault did not manifest", "template": tmpl.id}
    rec = controller.run_incident(strategy, mon, ex, pl, cfg, t_detect, key)
    o_ok, o_det = oracle.judge(tmpl, inj)
    cpu1 = {g: bed.cg_cpu_ns(g) for g in bed.CGROUPS}
    links = {c: bed.link_stats(bed.PORTS[c + "_ctl"]) for c in ("edge", "cloud")}
    calls = [a.get("call", {}) for a in rec["attempts"] if a.get("call")]
    rec.update({
        "key": key, "phase": phase, "template": tmpl.id, "family": tmpl.family, "split": tmpl.split,
        "condition": cond_name, "seed": seed, "detect_s": t_detect - t_inj, "alarms": al,
        "oracle_ok": o_ok, "oracle": o_det,
        "recovered": bool(rec["verified"] and o_ok and rec["verify"]["t"] <= cfg["deadline_s"]),
        "false_recovery": bool(rec["verified"] and not o_ok),
        "ttr_s": rec["verify"]["t"] if rec["verified"] else None,
        "cloud_calls": sum(1 for c in calls if c.get("tier") == "cloud"),
        "model_calls": sum(1 for c in calls if c.get("tier") in ("device", "edge", "cloud")),
        "link_bytes": {k: v["up"] + v["down"] for k, v in links.items()},
        "cloud_tokens": sum(c.get("prompt_tokens", 0) + c.get("completion_tokens", 0)
                            for c in calls if c.get("tier") == "cloud"),
        "cpu_s": {g: (cpu1[g] - cpu0[g]) / 1e9 for g in bed.CGROUPS},
        "device_peak_mem_mb": bed.cg_mem("raha_dev")["peak_mb"],
        "wall_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["train", "test", "smoke"], required=True)
    ap.add_argument("--limit", type=int, default=0, help="stop after N new runs (0 = all)")
    ap.add_argument("--only", default="", help="comma-separated template ids")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(os.path.join(ROOT, "experiments", "config.yaml")))
    mpath = os.path.join(ROOT, "experiments", "models.json")
    models = json.load(open(mpath)) if os.path.exists(mpath) else {}
    if a.phase == "test":
        if not models:
            sys.exit("models.json missing: run experiments/fit_models.py after the training phase")
        cfg["tau_a"] = models["tau_a"]
    else:
        cfg["tau_a"] = 0.0
    os.makedirs(DATA, exist_ok=True)
    out = os.path.join(DATA, f"{a.phase}.jsonl")
    done = done_keys(out)

    if a.phase == "smoke":
        plan = [("rules", t, "normal", 0) for t in faults.TEMPLATES]
    else:
        P = cfg[a.phase]
        split = "train" if a.phase == "train" else "test"
        plan = []
        for t in [t for t in faults.TEMPLATES if t.split == split]:
            for c in P["conditions"]:
                for s in P["seeds"]:
                    strat = list(P["strategies"])
                    random.Random(f"{t.id}|{c}|{s}").shuffle(strat)  # randomized order within a matched cell
                    plan += [(st, t, c, s) for st in strat]
    if a.only:
        keep = set(a.only.split(","))
        plan = [p for p in plan if p[1].id in keep]

    bed.setup()
    mon = Monitor([bed.PORTS["broker_primary"], bed.PORTS["broker_secondary"]])
    ex = Executor(os.path.join(bed.HOME, "ledger.db"))
    pl = Placement(models, cfg)
    meta = {"host": platform.node(), "kernel": platform.release(), "python": platform.python_version(),
            "cpus": os.cpu_count(), "prompt_hash": reasoner.prompt_hash(),
            "models": {t: s["model"] for t, s in bed.TIERS.items()}, "cgroups": bed.CGROUPS}
    n = 0
    with open(out, "a") as f:
        for st, t, c, s in plan:
            key = f"{a.phase}|{t.id}|{c}|{s}|{st}"
            if key in done:
                continue
            t0 = time.time()
            rec = run_one(key, a.phase, st, t, c, cfg["conditions"][c], s, mon, ex, pl, cfg)
            rec["meta"] = meta
            f.write(json.dumps(rec, default=str) + "\n")
            f.flush()
            n += 1
            print(f"{key}: recovered={rec.get('recovered')} end={rec.get('end_reason') or rec.get('excluded')} "
                  f"({time.time() - t0:.0f}s)", flush=True)
            if a.limit and n >= a.limit:
                break
    bed.set_background(0)
    bed.reset_endpoint()
    mon.close()


if __name__ == "__main__":
    main()
