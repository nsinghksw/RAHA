"""Endpoint executor with a durable ledger.

Invariant under test: every mutation dispatch has a prior, durably committed
authorization intent for exactly that operation.  The ledger binds an
idempotency key to one endpoint, normalized operation and parameter digest.
Mutation leases carry fencing tokens whose generation survives restarts.

Crash injection (for the ledger tests) is controlled by RAHA_CRASH_AT in the
environment: one of after_intent, after_side_effect, before_receipt.
"""
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import time

from testbed import bed

CRASH_AT = os.environ.get("RAHA_CRASH_AT")


def _crash(point):
    if CRASH_AT == point:
        os._exit(137)


def digest(op, target, params):
    return hashlib.sha256(json.dumps([op, target, params or {}], sort_keys=True).encode()).hexdigest()[:16]


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma synchronous=full")
        self.db.executescript("""
            create table if not exists lease(id int primary key, gen int);
            insert or ignore into lease values(1, 0);
            create table if not exists intents(idem_key text primary key, incident text, endpoint text,
                op text, target text, digest text, policy_ver text, state_ver text, token int, t real);
            create table if not exists receipts(idem_key text primary key, t_start real, t_end real,
                status text, detail text);
            create table if not exists dispatches(idem_key text, t real);
        """)

    def acquire_lease(self):
        self.db.execute("begin immediate")
        g = self.db.execute("select gen from lease where id=1").fetchone()[0] + 1
        self.db.execute("update lease set gen=? where id=1", (g,))
        self.db.execute("commit")
        return g

    def current_gen(self):
        return self.db.execute("select gen from lease where id=1").fetchone()[0]

    def lookup(self, key):
        r = self.db.execute("select digest, endpoint from intents where idem_key=?", (key,)).fetchone()
        rc = self.db.execute("select status from receipts where idem_key=?", (key,)).fetchone()
        return r, (rc[0] if rc else None)

    def record_intent(self, key, incident, endpoint, op, target, dg, policy_ver, state_ver, token):
        self.db.execute("begin immediate")
        self.db.execute("insert into intents values(?,?,?,?,?,?,?,?,?,?)",
                        (key, incident, endpoint, op, target, dg, policy_ver, state_ver, token, time.time()))
        self.db.execute("commit")

    def record_dispatch(self, key):
        self.db.execute("insert into dispatches values(?,?)", (key, time.time()))

    def record_receipt(self, key, t0, t1, status, detail):
        self.db.execute("insert or replace into receipts values(?,?,?,?,?)", (key, t0, t1, status, detail))


class Executor:
    def __init__(self, ledger_path, endpoint="dev01", inert=False):
        self.ledger = Ledger(ledger_path)
        self.endpoint = endpoint
        self.inert = inert  # ablation mode: record but never touch the endpoint
        self.pre_snapshots = {}

    def dispatch(self, key, incident, op, target, params, policy_ver, state_ver, token):
        """Serialized admission + dispatch.  Returns (status, detail)."""
        if token < self.ledger.current_gen():
            return "rejected", "superseded fencing token"
        dg = digest(op, target, params)
        prev, rstat = self.ledger.lookup(key)
        if prev is not None:
            if prev[0] != dg or prev[1] != self.endpoint:
                return "rejected", "idempotency key reused with different contents"
            return "duplicate", f"known record, receipt={rstat}"
        try:
            self.ledger.record_intent(key, incident, self.endpoint, op, target, dg, policy_ver, state_ver, token)
        except sqlite3.Error as e:
            return "rejected", f"intent not durable: {e}"
        _crash("after_intent")
        self.ledger.record_dispatch(key)
        t0 = time.time()
        try:
            detail = "inert" if self.inert else self._apply(op, target, params or {})
            status = "completed"
        except Exception as e:  # executor-level failure, reported in the receipt
            detail, status = f"{type(e).__name__}: {e}", "failed"
        _crash("after_side_effect")
        _crash("before_receipt")
        self.ledger.record_receipt(key, t0, time.time(), status, str(detail)[:200])
        return status, detail

    # ---------------------------------------------------------- operation templates
    def _apply(self, op, target, params):
        cfgp = os.path.join(bed.ETC, f"{target}.json")
        if op == "restart_service":
            bed.svc_restart(target)
            return f"restarted {target}"
        if op == "restore_config":
            self.pre_snapshots[target] = open(cfgp).read()
            shutil.copy(os.path.join(bed.LKG, f"{target}.json"), cfgp)
            bed.svc_restart(target)
            return f"restored lkg config of {target}"
        if op == "failover_endpoint":
            c = json.load(open(cfgp))
            self.pre_snapshots[target] = json.dumps(c)
            c["broker_port"] = bed.PORTS["broker_secondary"]
            json.dump(c, open(cfgp, "w"), indent=1)
            bed.svc_restart(target)
            return f"{target} -> broker_secondary"
        if op == "renice_process":
            pid = int(target.split(":")[1])
            os.setpriority(os.PRIO_PGRP, os.getpgid(pid), 19)
            return f"reniced pgid of {pid}"
        if op == "terminate_process":
            pid = int(target.split(":")[1])
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return f"terminated process group of {pid}"
        if op in ("purge_rotated_logs", "clean_tmp"):
            d = os.path.join(bed.DATA, "logs" if op == "purge_rotated_logs" else "tmp")
            n = 0
            for f in os.listdir(d):
                if op == "clean_tmp" or ".log." in f:
                    os.remove(os.path.join(d, f))
                    n += 1
            if bed.svc_status(target)["state"] != "running":
                bed.svc_restart(target)
            return f"removed {n} files"
        if op == "restore_config_pre":
            open(cfgp, "w").write(self.pre_snapshots[target])
            bed.svc_restart(target)
            return f"rolled back config of {target}"
        if op == "failover_back":
            open(cfgp, "w").write(self.pre_snapshots[target])
            bed.svc_restart(target)
            return f"{target} -> broker_primary"
        if op == "renice_back":
            pid = int(target.split(":")[1])
            os.setpriority(os.PRIO_PGRP, os.getpgid(pid), 0)
            return f"restored priority of {pid}"
        raise ValueError(f"no template for {op}")
