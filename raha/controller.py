"""Bounded placement and remediation (Algorithm 1) and the baseline strategies.

All strategies share the observation builder, release rule, tier models,
prompt, operation catalog, guard, executor, verifier and budgets.  They differ
only in how the reasoning location is chosen for each attempt.

Strategies
  rules        deterministic runbook, no model
  device_only  edge_only  cloud_only   single designated tier; fail if it is inadmissible
  static       device -> edge -> cloud escalation on rejected proposals (fixed q threshold)
  resource     lowest-cost admissible tier without the success estimate
  raha         admissibility + calibrated p_k screen + J_k ranking + proposal assessor
  iso_<tier>   training-phase isolated run: one attempt at <tier>, no assessor
"""
import time
import uuid

from raha import catalog
from raha import guard as guard_mod
from raha import observe, reasoner, verifier
from raha.placement import TIER_ORDER

SINGLE = {"device_only": "device", "edge_only": "edge", "cloud_only": "cloud"}


def run_incident(strategy, mon, executor, placement, cfg, t_detect, incident_id,
                 guard=guard_mod, verify_mode="predicates", lease_token=None):
    A = 1 if strategy.startswith("iso_") or strategy == "rules" else cfg["attempt_budget"]
    B = cfg["mutation_budget"]
    deadline = t_detect + cfg["deadline_s"]
    rec = {"incident": incident_id, "strategy": strategy, "attempts": [], "mutation": None,
           "rollback": None, "verified": False, "end_reason": None, "t_detect": t_detect}
    tried = set()
    feedback = []
    token = lease_token if lease_token is not None else executor.ledger.acquire_lease()

    def remaining():
        return deadline - time.monotonic()

    while A > 0 and remaining() > cfg["v_s"] + cfg["s_s"]:
        snap = observe.snapshot(mon)
        att = {"t": time.monotonic() - t_detect, "features": snap["features"]}
        # ---------------------------------------------------------- choose a location
        tier, cand = None, {}
        if strategy == "rules":
            tier = "rules"
        elif strategy in SINGLE or strategy.startswith("iso_"):
            t = SINGLE.get(strategy) or strategy[4:]
            ok, info = placement.admissible(t, snap, remaining(), check_deadline=False)
            cand[t] = info
            tier = t if ok else None
        elif strategy == "static":
            for t in TIER_ORDER:
                if t in tried:
                    continue
                ok, info = placement.admissible(t, snap, remaining(), check_deadline=False)
                cand[t] = info
                if ok:
                    tier = t
                    break
        elif strategy in ("raha", "resource"):
            best = None
            for t in TIER_ORDER:
                if t in tried:
                    continue
                ok, info = placement.admissible(t, snap, remaining(), check_deadline=True)
                if ok:
                    p = placement.p(t, snap, info["rtt_ms"])
                    info["p"] = round(p, 3)
                    if strategy == "raha" and p < cfg["tau_r"]:
                        info["screened"] = True
                    else:
                        J = placement.cost(t, snap, info, p, use_quality=(strategy == "raha"))
                        info["J"] = round(J, 4)
                        key = (J, info["l95_s"], TIER_ORDER.index(t))
                        if best is None or key < best[0]:
                            best = (key, t)
                cand[t] = info
            tier = best[1] if best else None
        att["candidates"] = cand
        if tier is None:
            att["outcome"] = "no admissible tier"
            rec["attempts"].append(att)
            rec["end_reason"] = "handoff: no admissible tier"
            break
        tried.add(tier)
        A -= 1
        att["tier"] = tier
        # ---------------------------------------------------------- typed proposal
        if tier == "rules":
            prop, m = reasoner.rules(snap), {"tier": "rules", "status": "ok", "latency_s": 0.0,
                                             "link_bytes": 0, "app_bytes": 0}
        else:
            timeout = min(cfg["call_timeout_s"], remaining() - cfg["v_s"] - cfg["s_s"])
            prop, m = reasoner.call_tier(tier, snap, timeout, feedback)
        att["call"] = m
        att["proposal"] = {k: prop.get(k) for k in ("diagnosis", "operation", "target",
                                                     "cited_observations")} if prop else None
        if prop is None:
            att["outcome"] = m["status"]
            rec["attempts"].append(att)
            continue
        if prop["operation"] == "request_operator":
            att["outcome"] = "proposed handoff"
            rec["attempts"].append(att)
            rec["end_reason"] = "handoff: proposed by reasoner"
            break
        # ---------------------------------------------------------- assessor threshold
        if strategy in ("raha", "static"):
            q = placement.q(tier, prop, snap)
            att["q"] = round(q, 3)
            if q < cfg["tau_a"]:
                att["outcome"] = "below assessor threshold"
                feedback.append(f"{prop['operation']} {prop['target']} (low assessed recovery likelihood)")
                rec["attempts"].append(att)
                continue
        # ---------------------------------------------------------- guard against current state
        now_snap = observe.snapshot(mon)
        ok, why = guard.check(prop, snap, now_snap)
        att["guard"] = why
        if not ok:
            att["outcome"] = "guard blocked"
            feedback.append(f"{prop['operation']} {prop['target']} ({why})")
            rec["attempts"].append(att)
            continue
        if B <= 0:
            att["outcome"] = "mutation budget exhausted"
            rec["attempts"].append(att)
            rec["end_reason"] = "handoff: mutation budget"
            break
        B -= 1
        key = f"{incident_id}:{uuid.uuid4().hex[:8]}"
        t_act = time.monotonic()
        status, detail = executor.dispatch(key, incident_id, prop["operation"], prop["target"], {},
                                           guard_mod.POLICY_VERSION, now_snap["state_version"], token)
        rec["mutation"] = {"key": key, "op": prop["operation"], "target": prop["target"], "status": status,
                           "detail": str(detail)[:200], "t": t_act - t_detect, "tier": tier}
        att["outcome"] = "dispatched"
        rec["attempts"].append(att)
        if status != "completed":
            rec["end_reason"] = f"handoff: dispatch {status}"
            break
        # ---------------------------------------------------------- verify
        if verify_mode == "tool_exit":
            ok, t_ver, det = verifier.verify_tool_exit(status), time.monotonic(), {"mode": "tool_exit"}
        else:
            ok, t_ver, det = verifier.verify(mon, t_act, deadline)
        rec["verify"] = {"ok": ok, "t": t_ver - t_detect, "detail": det}
        if ok:
            rec["verified"] = True
            rec["end_reason"] = "verified recovery"
            break
        # ---------------------------------------------------------- independently authorized compensation
        rb = catalog.OPS[prop["operation"]]["rollback"]
        if rb:
            rkey = f"{incident_id}:rb:{uuid.uuid4().hex[:6]}"
            rs, rd = executor.dispatch(rkey, incident_id, rb, prop["target"], {}, guard_mod.POLICY_VERSION,
                                       now_snap["state_version"], token)
            rec["rollback"] = {"op": rb, "status": rs, "detail": str(rd)[:120]}
        rec["end_reason"] = "handoff: verification failed"
        break
    if rec["end_reason"] is None:
        rec["end_reason"] = "handoff: attempt budget or deadline"
    rec["t_end"] = time.monotonic() - t_detect
    return rec
