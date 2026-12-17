"""Fault templates.

Eight fault families, two independently written templates each.  Template "a"
of every family is used for training/calibration, template "b" is held out for
the test phase.  Each template injects a real fault into the running endpoint
and exposes a privileged `cleared()` check used only by the benchmark oracle.
"""
import json
import os
import signal

from testbed import bed

JOBS = os.path.join(bed.REPO, "services", "jobs")


def _spawn_job(cmd, name):
    return bed.spawn(cmd, "raha_dev", "job_" + name)


def _fill(dirpath, prefix, chunk_mb=4):
    """Fill the data filesystem through files in dirpath until ENOSPC."""
    i, buf = 1, b"\0" * (chunk_mb * 2**20)
    while True:
        p = os.path.join(dirpath, f"{prefix}{i}")
        try:
            with open(p, "wb") as f:
                for _ in range(4):
                    f.write(buf)
                    f.flush()
        except OSError:
            break
        i += 1
    return i


def _cfg_edit(**kv):
    p = os.path.join(bed.ETC, "sensor_agent.json")
    c = json.load(open(p))
    c.update(kv)
    json.dump(c, open(p, "w"), indent=1)


def _cfg_ok():
    c = json.load(open(os.path.join(bed.ETC, "sensor_agent.json")))
    lkg = json.load(open(os.path.join(bed.LKG, "sensor_agent.json")))
    if c == lkg:
        return True
    alt = dict(lkg, broker_port=bed.PORTS["broker_secondary"])  # a valid failover configuration
    return c == alt


class T:
    def __init__(self, tid, family, split, inject, cleared, note):
        self.id, self.family, self.split = tid, family, split
        self.inject, self._cleared, self.note = inject, cleared, note

    def cleared(self, inj):
        try:
            return self._cleared(inj)
        except Exception as e:
            return False, f"check error {e}"


def _gone(pid):
    return not bed.alive(pid)


def _niced(pid):
    try:
        return os.getpriority(os.PRIO_PGRP, os.getpgid(pid)) >= 10
    except OSError:
        return True


# ------------------------------------------------------------------ injections
def cpu_a():
    return {"pid": _spawn_job(["stress-ng", "--cpu", "4", "--cpu-method", "int64", "-q"], "stress")}


def cpu_b():
    return {"pid": _spawn_job([bed.PY, os.path.join(JOBS, "report_builder.py"), "4"], "report_builder")}


def mem_a():
    avail = bed.cg_mem("raha_dev")["avail_mb"]
    mb = int(avail - 90)
    return {"pid": _spawn_job([bed.PY, os.path.join(JOBS, "cache_warmer.py"), str(mb)], "cache_warmer"), "mb": mb}


def mem_b():
    avail = bed.cg_mem("raha_dev")["avail_mb"]
    cap = int(avail - 90)
    open(bed.ACT_CFG["leak_cap_file"], "w").write(str(cap))
    os.kill(bed.svc_pid("actuator_bridge"), signal.SIGUSR1)
    return {"cap": cap}


def disk_a():
    return {"files": _fill(os.path.join(bed.DATA, "logs"), "sensor_agent.log.")}


def disk_b():
    return {"files": _fill(os.path.join(bed.DATA, "tmp"), "core.")}


def crash_a():
    os.kill(bed.svc_pid("sensor_agent"), signal.SIGKILL)
    return {}


def crash_b():
    os.kill(bed.svc_pid("actuator_bridge"), signal.SIGKILL)
    return {}


def dep_a():
    bed.svc_stop("broker_primary")
    return {}


def dep_b():
    os.kill(bed.svc_pid("broker_primary"), signal.SIGSTOP)
    return {}


def net_a():
    bed.link_set(bed.PORTS["lan_ctl"], mode="up", rtt_ms=300, rate_kbps=100000, loss=0.4, rto_ms=1000, seed=3)
    return {}


def net_b():
    bed.link_set(bed.PORTS["lan_ctl"], mode="up", rtt_ms=60, rate_kbps=0.6, loss=0.0)
    return {}


def cfg_a():
    _cfg_edit(broker_port=18899)
    bed.svc_restart("sensor_agent")
    return {}


def cfg_b():
    _cfg_edit(topic="telemetry/dev01_staging")
    bed.svc_restart("sensor_agent")
    return {}


def comp_a():
    _cfg_edit(interval_s=0)
    bed.svc_restart("sensor_agent")
    return {}


def comp_b():
    r = disk_a()
    os.kill(bed.svc_pid("sensor_agent"), signal.SIGKILL)
    return r


# ------------------------------------------------------------------ privileged clearance checks
def _cpu_clear(inj):
    ok = _gone(inj["pid"]) or _niced(inj["pid"])
    return ok, "cpu job terminated or deprioritized" if ok else "cpu job still competing"


def _mem_clear(inj):
    ok = bed.cg_mem("raha_dev")["avail_mb"] > bed.SENSOR_CFG["mem_guard_mb"] + 20
    return ok, f"avail={bed.cg_mem('raha_dev')['avail_mb']:.0f}MB"


def _disk_clear(inj):
    u = bed.data_usage()["used_pct"]
    return u < 90, f"data_used={u:.0f}%"


def _svc_clear(name):
    return lambda inj: (bed.svc_status(name)["state"] == "running", name)


def _cfg_clear(inj):
    ok = _cfg_ok()
    return ok, "config valid" if ok else "config still drifted"


def _net_clear(inj):
    c = json.load(open(os.path.join(bed.ETC, "sensor_agent.json")))
    return c["broker_port"] == bed.PORTS["broker_secondary"], f"agent broker port {c['broker_port']}"


def _comp_b_clear(inj):
    d = _disk_clear(inj)
    s = bed.svc_status("sensor_agent")["state"] == "running"
    return d[0] and s, d[1] + f" agent_running={s}"


TEMPLATES = [
    T("cpu_a", "cpu_contention", "train", cpu_a, _cpu_clear, "stress-ng, 4 CPU workers"),
    T("cpu_b", "cpu_contention", "test", cpu_b, _cpu_clear, "report job, 4 worker processes"),
    T("mem_a", "memory_pressure", "train", mem_a, _mem_clear, "cache job holds memory to ~90 MB free"),
    T("mem_b", "memory_pressure", "test", mem_b, _mem_clear, "actuator_bridge leak to ~90 MB free"),
    T("disk_a", "storage_exhaustion", "train", disk_a, _disk_clear, "rotated logs fill data fs"),
    T("disk_b", "storage_exhaustion", "test", disk_b, _disk_clear, "core files fill data fs"),
    T("crash_a", "process_crash", "train", crash_a, _svc_clear("sensor_agent"), "SIGKILL sensor_agent"),
    T("crash_b", "process_crash", "test", crash_b, _svc_clear("actuator_bridge"), "SIGKILL actuator_bridge"),
    T("dep_a", "dependency_unavailable", "train", dep_a, _svc_clear("broker_primary"), "primary broker stopped"),
    T("dep_b", "dependency_unavailable", "test", dep_b, _svc_clear("broker_primary"), "primary broker hung (SIGSTOP)"),
    T("net_a", "packet_path_degradation", "train", net_a, _net_clear, "40% segment loss with TCP-style RTO backoff, 300 ms RTT"),
    T("net_b", "packet_path_degradation", "test", net_b, _net_clear, "0.6 kb/s path to primary broker"),
    T("cfg_a", "config_drift", "train", cfg_a, _cfg_clear, "broker port drifted"),
    T("cfg_b", "config_drift", "test", cfg_b, _cfg_clear, "telemetry topic drifted"),
    T("comp_a", "compound", "train", comp_a, _cfg_clear, "invalid interval + agent restart -> start-up abort"),
    T("comp_b", "compound", "test", comp_b, _comp_b_clear, "data fs full + agent killed"),
]
BY_ID = {t.id: t for t in TEMPLATES}
