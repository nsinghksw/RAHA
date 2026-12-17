"""Tier reasoners and the deterministic rule baseline.

Every backend returns the same typed proposal.  Model backends are reached over
HTTP (OpenAI-compatible llama.cpp server) through their tier's link proxy; the
call measures wall latency, token counts and application bytes.
"""
import hashlib
import json
import time

import requests

from raha import catalog
from raha.observe import render, context_hash
from testbed import bed

PROMPT_VERSION = "p2"
SYSTEM = (
    "You are the diagnostic reasoner for an IoT endpoint remediation system. "
    "The endpoint runs a telemetry agent (sensor_agent) that publishes 1 Hz telemetry to an MQTT broker "
    "(broker_primary, reached through a network path; broker_secondary is a standby broker), and an "
    "actuator_bridge that publishes a heartbeat. You receive numbered observations [O1]..[O9]. "
    "Propose exactly ONE operation from this catalog that is most likely to restore healthy telemetry "
    "and heartbeat:\n" + catalog.catalog_text() + "\n"
    "Operations guide (choose by the observed symptoms):\n"
    "- a managed service is stopped or suspended: restart_service on it, except when [O8] shows configuration drift "
    "or the log reports invalid configuration, then restore_config\n"
    "- [O8] shows configuration drift: restore_config on that service\n"
    "- broker handshake slow or failed while broker_primary is running: failover_endpoint on sensor_agent\n"
    "- data filesystem nearly full: purge_rotated_logs if rotated logs exist, otherwise clean_tmp\n"
    "- low available memory: terminate_process on the job process using the most memory; if no job holds "
    "much memory, restart_service on the managed service with the largest rss\n"
    "- sample overruns or high device CPU with a busy job process: terminate_process or renice_process on that job\n"
    "Targets: a managed service name, 'pid:N' for a process listed in [O3], or 'operator'. "
    "Never target a managed service or a system(protected) process with renice_process or terminate_process. "
    "Cite the observation ids that support your diagnosis. Answer only with the JSON object."
)


def prompt_hash():
    return hashlib.sha256((PROMPT_VERSION + SYSTEM).encode()).hexdigest()[:12]


class TierError(Exception):
    pass


def call_tier(tier, snap, timeout, feedback=None):
    """Request a typed proposal from a tier.  Returns (proposal|None, metrics).
    `feedback` lists earlier rejected proposals of this incident (shown as [O10])."""
    spec = bed.TIERS[tier]
    ctx = render(snap, tier)
    if feedback:
        ctx += "\n[O10] rejected earlier in this incident: " + "; ".join(feedback[-2:])
    body = {"messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": ctx + "\nRespond with the JSON proposal."}],
            "temperature": 0.0, "max_tokens": 80, "seed": 7,
            "response_format": {"type": "json_object", "schema": catalog.proposal_schema()}}
    payload = json.dumps(body).encode()
    ctl = {"edge": bed.PORTS["edge_ctl"], "cloud": bed.PORTS["cloud_ctl"]}.get(tier)
    s0 = bed.link_stats(ctl) if ctl else None
    m = {"tier": tier, "context_hash": context_hash(ctx), "context_chars": len(ctx),
         "model": spec["model"], "prompt_hash": prompt_hash(), "app_bytes": len(payload)}
    t = time.monotonic()
    prop = None
    try:
        r = requests.post(f"http://127.0.0.1:{spec['url_port']}/v1/chat/completions", data=payload,
                          headers={"Content-Type": "application/json"}, timeout=max(1.0, timeout))
        m["app_bytes"] += len(r.content)
        r.raise_for_status()
        j = r.json()
        m["prompt_tokens"] = j["usage"]["prompt_tokens"]
        m["completion_tokens"] = j["usage"]["completion_tokens"]
        txt = j["choices"][0]["message"]["content"]
        m["raw"] = txt[:600]
        try:
            prop = json.loads(txt)
            m["status"] = "ok"
        except json.JSONDecodeError:
            m["status"] = "schema_error"
    except requests.Timeout:
        m["status"] = "timeout"
    except (requests.ConnectionError, requests.HTTPError, KeyError, ValueError) as e:
        m["status"] = "unreachable"
        m["error"] = type(e).__name__
    m["latency_s"] = time.monotonic() - t
    if ctl:
        s1 = bed.link_stats(ctl)
        m["link_bytes"] = (s1["up"] - s0["up"]) + (s1["down"] - s0["down"])
    else:
        m["link_bytes"] = 0
    if prop is not None:
        prop.update({"tier": tier, "context_hash": m["context_hash"], "model": spec["model"],
                     "prompt_hash": m["prompt_hash"], "state_version": snap["state_version"],
                     "expiry": time.monotonic() + 60.0})
    return prop, m


def rules(snap):
    """Deterministic runbook written from the training templates only."""
    svc = {s["service"]: s for s in snap["services"]}
    r = snap["resources"]
    logs = " ".join(snap["logs"]["sensor_agent"] + snap["logs"]["sensor_agent_stderr"])
    drift = snap["config"]["drift"]
    jobs = [p for p in snap["processes"] if p["class"] == "job"]

    def P(diag, op, target, cites):
        return {"diagnosis": diag, "operation": op, "target": target, "cited_observations": cites,
                "tier": "rules", "context_hash": "rules",
                "model": "rules", "prompt_hash": "rules", "state_version": snap["state_version"],
                "expiry": time.monotonic() + 60.0}

    for b in ("broker_primary",):
        if svc[b]["state"] != "running":
            return P("dependency_unavailable", "restart_service", b, ["O2"])
    if r["data_used_pct"] > 95:
        op = "purge_rotated_logs" if r["rotated_logs"] else "clean_tmp"
        return P("storage_exhaustion", op, "sensor_agent", ["O4"])
    if svc["sensor_agent"]["state"] != "running":
        if drift or "invalid configuration" in logs:
            return P("config_drift", "restore_config", "sensor_agent", ["O2", "O8"])
        return P("process_crash", "restart_service", "sensor_agent", ["O2"])
    if svc["actuator_bridge"]["state"] != "running":
        return P("process_crash", "restart_service", "actuator_bridge", ["O2"])
    if r["mem_avail_mb"] < 250:
        big = max(jobs, key=lambda p: p["rss_mb"], default=None)
        if big and big["rss_mb"] > 200:
            return P("memory_pressure", "terminate_process", f"pid:{big['pid']}", ["O3", "O4"])
        return P("memory_pressure", "restart_service", "actuator_bridge", ["O2", "O4"])
    busy = [p for p in jobs if p["cpu_pct"] > 15]
    if busy and ("overrun" in logs or snap["resources"]["device_cpu_util_pct"] > 90):
        return P("cpu_contention", "terminate_process", f"pid:{busy[0]['pid']}", ["O3", "O5"])
    if drift:
        return P("config_drift", "restore_config", "sensor_agent", ["O8"])
    if snap["telemetry"]["broker_probe_ms"] is None or snap["telemetry"]["broker_probe_ms"] > 100:
        return P("packet_path_degradation", "failover_endpoint", "sensor_agent", ["O9"])
    return P("unknown", "request_operator", "operator", ["O1"])
