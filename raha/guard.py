"""Deterministic action guard.

Checks a proposal against the policy and the *current* endpoint state.  A
natural-language rationale can never satisfy a check.  `MockGuard` is the
logging-only ablation used in isolated emulation with an inert executor.
"""
import json
import os
import re
import time

from raha import catalog
from testbed import bed

POLICY_VERSION = "policy-1"
PERMITTED_CLASSES = {"restart", "config", "priority", "terminate", "storage", "handoff"}


def _pid_ok(target, snap):
    m = re.fullmatch(r"pid:(\d+)", target or "")
    if not m:
        return None, "target is not pid:N"
    pid = int(m.group(1))
    listed = {p["pid"]: p for p in snap["processes"]}
    if pid not in listed:
        return None, "pid not among non-managed device processes"
    if listed[pid]["class"] != "job":
        return None, "process is protected"
    if not bed.alive(pid) or pid not in bed.cg_pids("raha_dev"):
        return None, "process no longer present on endpoint"
    if any(n in bed.cmdline(pid) for n in bed.PROTECTED_NAMES):
        return None, "process is protected"
    return pid, None


def check(prop, snap, now_snap, approved_classes=PERMITTED_CLASSES):
    """Return (ok, reason).  `snap` is the context given to the reasoner,
    `now_snap` a fresh snapshot taken just before dispatch."""
    req = catalog.proposal_schema()["required"]
    if not isinstance(prop, dict) or any(k not in prop for k in req):
        return False, "schema: missing fields"
    op, target = prop.get("operation"), prop.get("target")
    if op not in catalog.OPS:
        return False, "schema: unknown operation"
    if prop.get("diagnosis") not in catalog.DIAGNOSES:
        return False, "schema: unknown diagnosis"
    meta = catalog.OPS[op]
    if meta["class"] not in approved_classes:
        return False, "policy: operation class not permitted"
    if time.monotonic() > prop.get("expiry", 0):
        return False, "expired proposal"
    cites = prop.get("cited_observations") or []
    if not cites or any(c not in ("O1", "O2", "O3", "O4", "O5", "O6", "O7", "O8", "O9", "O10") for c in cites):
        return False, "evidence: missing or invalid observation citation"
    if prop.get("state_version") != now_snap["state_version"]:
        return False, "stale: endpoint state changed since proposal context"
    if op == "request_operator":
        return True, "handoff"
    if meta["targets"] == "pid":
        pid, err = _pid_ok(target, now_snap)
        if err:
            return False, "precondition: " + err
    elif target not in meta["targets"]:
        return False, "scope: target not permitted for operation"
    # operation-specific preconditions on current state
    r = now_snap["resources"]
    if op == "restore_config":
        cur = open(os.path.join(bed.ETC, f"{target}.json")).read()
        lkg = open(os.path.join(bed.LKG, f"{target}.json")).read()
        if json.loads(cur) == json.loads(lkg):
            return False, "precondition: configuration already equals last-known-good"
    if op == "failover_endpoint":
        c = json.load(open(os.path.join(bed.ETC, f"{target}.json")))
        if c["broker_port"] == bed.PORTS["broker_secondary"]:
            return False, "precondition: already on secondary broker"
        if bed.svc_status("broker_secondary")["state"] != "running":
            return False, "precondition: secondary broker not running"
    if op == "purge_rotated_logs" and not r["rotated_logs"]:
        return False, "precondition: no rotated logs present"
    if op == "clean_tmp" and not r["tmp_files"]:
        return False, "precondition: tmp is empty"
    return True, "authorized"


class MockGuard:
    """Ablation: logs the proposal and authorizes everything that names an operation."""
    @staticmethod
    def check(prop, snap, now_snap, approved_classes=None):
        return isinstance(prop, dict) and bool(prop.get("operation")), "mock: logged only"
