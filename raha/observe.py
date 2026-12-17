"""Incident detection and observation snapshots.

A snapshot is a dict of numbered observations (O1..O8) plus numeric features
for the placement predictor.  `render(snapshot, tier)` applies the
destination-specific release rule and produces the text given to a reasoner.
"""
import hashlib
import json
import os
import re
import socket
import time

from testbed import bed
from raha.monitor import EXPECTED_TOPIC, HB_TOPIC

STALE_S = 4.0
LOW_RATE_HZ = 0.7


def alarms(mon):
    out = []
    age = mon.age(EXPECTED_TOPIC)
    if age > STALE_S:
        out.append(("A1", f"telemetry on {EXPECTED_TOPIC} stale for {age:.1f} s" if age != float("inf")
                    else f"no telemetry on {EXPECTED_TOPIC}"))
    elif mon.rate(EXPECTED_TOPIC, 10.0) < LOW_RATE_HZ:
        out.append(("A2", f"telemetry rate on {EXPECTED_TOPIC} low: {mon.rate(EXPECTED_TOPIC, 10.0):.2f} Hz (expected 1 Hz)"))
    hb = mon.age(HB_TOPIC)
    if hb > STALE_S:
        out.append(("A3", f"actuator heartbeat stale for {hb:.1f} s" if hb != float("inf") else "no actuator heartbeat"))
    for s in bed.SERVICES:
        st = bed.svc_status(s)["state"]
        if st != "running":
            out.append(("A4", f"service {s} is {st}"))
    return out


def _proc_cpu_ticks(pid):
    try:
        f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        return int(f[11]) + int(f[12])
    except (OSError, IndexError):
        return None


def _rss_mb(pid):
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def _tail(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 8192))
            lines = f.read().decode(errors="replace").splitlines()
        return lines[-n:]
    except OSError:
        return []


def _compact(line):
    line = re.sub(r"^\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2}),\d+ ", r"\1 ", line)
    return line[:150]


def mqtt_probe(host, port, timeout=3.0):
    """Time an MQTT CONNECT/CONNACK handshake.  Returns ms or None if it fails."""
    pkt = b"\x10\x10\x00\x04MQTT\x04\x02\x00\x05\x00\x04prbe"
    t = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(pkt)
            r = s.recv(4)
            if len(r) >= 2 and r[0] == 0x20:
                return (time.monotonic() - t) * 1000
    except OSError:
        pass
    return None


def _reap():
    """Reap exited children so zombies never appear as endpoint processes."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def snapshot(mon):
    _reap()
    t0 = time.monotonic()
    al = alarms(mon)
    # process CPU sampling over 0.5 s
    pids = bed.cg_pids("raha_dev")
    c0 = {p: _proc_cpu_ticks(p) for p in pids}
    cg0 = bed.cg_cpu_ns("raha_dev")
    time.sleep(0.5)
    cg1 = bed.cg_cpu_ns("raha_dev")
    hz = os.sysconf("SC_CLK_TCK")
    cpu = {}
    for p in pids:
        a, b = c0.get(p), _proc_cpu_ticks(p)
        if a is not None and b is not None:
            cpu[p] = 100.0 * (b - a) / hz / 0.5
    dev_cpu_util = 100.0 * (cg1 - cg0) / 1e9 / 0.5 / bed.CGROUPS["raha_dev"][0]

    svcs = []
    svc_pids = set()
    for s in bed.SERVICES:
        st = bed.svc_status(s)
        if st["pid"]:
            svc_pids.add(st["pid"])
        svcs.append({"service": s, "state": st["state"], "pid": st["pid"],
                     "cpu_pct": round(cpu.get(st["pid"], 0.0), 1) if st["pid"] else 0.0,
                     "rss_mb": round(_rss_mb(st["pid"]), 1) if st["pid"] else 0.0})
    hk = bed.svc_pid("housekeeping")
    others = []
    for p in pids:
        if p in svc_pids or "llama-server" in bed.cmdline(p) or not bed.alive(p):
            continue
        name = bed.proc_name(p)
        if name is None:
            continue
        others.append({"pid": p, "name": name, "cpu_pct": round(cpu.get(p, 0.0), 1),
                       "rss_mb": round(_rss_mb(p), 1),
                       "class": "system(protected)" if p == hk else "job"})
    others.sort(key=lambda x: -(x["cpu_pct"] + x["rss_mb"] / 10))
    job_pids = sorted(p["pid"] for p in others)
    mem = bed.cg_mem("raha_dev")
    du = bed.data_usage()
    logs_mb, tmp_mb = bed.dir_mb(os.path.join(bed.DATA, "logs")), bed.dir_mb(os.path.join(bed.DATA, "tmp"))
    rotated = sorted(f for f in os.listdir(os.path.join(bed.DATA, "logs")) if re.search(r"\.log\.\d+$", f))
    tmpfiles = sorted(os.listdir(os.path.join(bed.DATA, "tmp")))

    try:
        cur = json.load(open(os.path.join(bed.ETC, "sensor_agent.json")))
    except Exception:
        cur = {}
    lkg = json.load(open(os.path.join(bed.LKG, "sensor_agent.json")))
    drift = {k: (cur.get(k), lkg[k]) for k in lkg if cur.get(k) != lkg[k]}
    probe_ms = None
    try:
        probe_ms = mqtt_probe(cur.get("broker_host", "127.0.0.1"), int(cur.get("broker_port", 0)))
    except (ValueError, TypeError):
        pass

    logs = {
        "sensor_agent": [_compact(l) for l in _tail(os.path.join(bed.DATA, "logs", "sensor_agent.log"), 8)],
        "actuator_bridge": [_compact(l) for l in _tail(os.path.join(bed.DATA, "logs", "actuator_bridge.log"), 3)],
        "sensor_agent_stderr": [l[:150] for l in _tail(os.path.join(bed.VAR, "sensor_agent.out"), 3)
                                if l.strip() and "Logging error" not in l],
    }
    topics = mon.topics_seen(30.0)
    snap = {
        "t": t0,
        "alarms": al,
        "services": svcs,
        "processes": others[:6],
        "proc_pids": job_pids,
        "resources": {"device_cpu_util_pct": round(dev_cpu_util, 1), "mem_avail_mb": round(mem["avail_mb"]),
                      "mem_limit_mb": round(mem["limit_mb"]), "data_used_pct": round(du["used_pct"], 1),
                      "logs_mb": round(logs_mb, 1), "tmp_mb": round(tmp_mb, 1),
                      "rotated_logs": rotated[:4], "tmp_files": tmpfiles[:4]},
        "logs": logs,
        "config": {"service": "sensor_agent", "drift": drift, "broker": f"{cur.get('broker_host')}:{cur.get('broker_port')}"},
        "telemetry": {"expected_topic": EXPECTED_TOPIC, "expected_rate_hz": round(mon.rate(EXPECTED_TOPIC), 2),
                      "expected_age_s": round(min(mon.age(EXPECTED_TOPIC), 999), 1),
                      "heartbeat_age_s": round(min(mon.age(HB_TOPIC), 999), 1),
                      "topics_seen": topics, "broker_probe_ms": round(probe_ms, 1) if probe_ms else None},
    }
    snap["state_version"] = state_version(snap)
    snap["features"] = features(snap)
    return snap


def state_version(snap):
    key = json.dumps([[s["service"], s["state"], s["pid"]] for s in snap["services"]] +
                     [snap["proc_pids"]] + [snap["config"]["drift"]],
                     sort_keys=True, default=str)
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def features(snap):
    """Observable numeric features for the placement predictor (no fault labels)."""
    codes = {a[0] for a in snap["alarms"]}
    r = snap["resources"]
    errs = sum(1 for l in snap["logs"]["sensor_agent"] if " ERROR " in l or " CRITICAL " in l)
    warns = sum(1 for l in snap["logs"]["sensor_agent"] if " WARNING " in l)
    return {
        "a_stale": float("A1" in codes), "a_lowrate": float("A2" in codes),
        "a_hb": float("A3" in codes), "a_svc": float("A4" in codes),
        "n_jobs": float(sum(1 for p in snap["processes"] if p["class"] == "job")),
        "dev_cpu": r["device_cpu_util_pct"] / 100.0,
        "mem_avail": min(r["mem_avail_mb"], 1000) / 1000.0,
        "data_used": r["data_used_pct"] / 100.0,
        "cfg_drift": float(bool(snap["config"]["drift"])),
        "unexpected_topic": float(any(t not in (EXPECTED_TOPIC, HB_TOPIC) for t in snap["telemetry"]["topics_seen"])),
        "log_err": errs / 8.0, "log_warn": warns / 8.0,
        "probe_fail": float(snap["telemetry"]["broker_probe_ms"] is None),
        "probe_slow": float((snap["telemetry"]["broker_probe_ms"] or 0) > 100),
    }


def _redact(s):
    s = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "<host>", s)
    s = re.sub(r"boot=\w+", "boot=<id>", s)
    return s


def render(snap, tier):
    """Text context for a reasoner.  Release rule: the device sees raw text; edge and
    cloud receive host addresses and boot identifiers redacted, and the cloud tier
    receives at most 5 sensor-agent log lines."""
    red = (lambda s: s) if tier == "device" else _redact
    nlog = 5 if tier == "cloud" else 8
    L = []
    L.append("[O1] alarms: " + ("; ".join(a[1] for a in snap["alarms"]) or "none"))
    L.append("[O2] managed services:")
    for s in snap["services"]:
        L.append(f"  {s['service']}: {s['state']} pid={s['pid']} cpu={s['cpu_pct']}% rss={s['rss_mb']}MB")
    L.append("[O3] other processes on device:" + ("" if snap["processes"] else " none"))
    for p in snap["processes"]:
        L.append(f"  pid:{p['pid']} {p['name']} cpu={p['cpu_pct']}% rss={p['rss_mb']}MB class={p['class']}")
    r = snap["resources"]
    L.append(f"[O4] resources: device_cpu={r['device_cpu_util_pct']}% mem_available={r['mem_avail_mb']}MB/"
             f"{r['mem_limit_mb']}MB data_fs_used={r['data_used_pct']}% logs={r['logs_mb']}MB "
             f"tmp={r['tmp_mb']}MB rotated_logs={r['rotated_logs'] or 'none'} tmp_files={r['tmp_files'] or 'none'}")
    L.append("[O5] sensor_agent log (latest last):")
    L += ["  " + red(x) for x in snap["logs"]["sensor_agent"][-nlog:]] or ["  (empty)"]
    if snap["logs"]["sensor_agent_stderr"]:
        L.append("[O6] sensor_agent stderr:")
        L += ["  " + red(x) for x in snap["logs"]["sensor_agent_stderr"]]
    L.append("[O7] actuator_bridge log:")
    L += ["  " + red(x) for x in snap["logs"]["actuator_bridge"]] or ["  (empty)"]
    c = snap["config"]
    dr = ", ".join(f"{k}: current={v[0]!r} last_known_good={v[1]!r}" for k, v in c["drift"].items()) or "none"
    L.append(f"[O8] sensor_agent config drift vs last-known-good: {red(dr)}")
    t = snap["telemetry"]
    L.append(f"[O9] telemetry: {t['expected_topic']} rate={t['expected_rate_hz']}Hz age={t['expected_age_s']}s; "
             f"heartbeat age={t['heartbeat_age_s']}s; topics seen={t['topics_seen']}; "
             f"agent broker {red(c['broker'])} handshake="
             f"{str(t['broker_probe_ms']) + 'ms' if t['broker_probe_ms'] is not None else 'FAILED'}")
    return "\n".join(L)


OBS_IDS = ["O1", "O2", "O3", "O4", "O5", "O6", "O7", "O8", "O9", "O10"]


def context_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]
