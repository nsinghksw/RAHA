"""Telemetry agent running on the emulated IoT endpoint.

Every interval it computes a sample (a fixed amount of CPU work standing in
for signal filtering), persists it to a local SQLite buffer, then publishes it
over MQTT.  Behaviour that the fault templates exercise:

  * samples whose processing exceeds the deadline budget are dropped (CPU contention)
  * telemetry pauses while available cgroup memory is below the guard (memory pressure)
  * a sample is published only after it is persisted (storage exhaustion stalls it)
  * broker connection problems are logged and retried (dependency / packet path)
  * invalid configuration aborts start-up (configuration drift)
"""
import argparse
import json
import logging
import os
import sqlite3
import sys
import time
import uuid

import paho.mqtt.client as mqtt


def cgroup_mem_avail_mb():
    try:
        with open("/proc/self/cgroup") as f:
            path = next(l.split(":")[2].strip() for l in f if ":memory:" in l)
        base = "/sys/fs/cgroup/memory" + path
        lim = int(open(base + "/memory.limit_in_bytes").read())
        use = int(open(base + "/memory.usage_in_bytes").read())
        stat = dict(l.split() for l in open(base + "/memory.stat"))
        use -= int(stat.get("total_inactive_file", 0))
        return (lim - use) / 2**20
    except Exception:
        return None


def burn_cpu(ms):
    """Consume `ms` of this process's CPU time; return wall-clock ms taken."""
    t0, c0 = time.monotonic(), time.process_time()
    x = 0
    while (time.process_time() - c0) * 1000 < ms:
        for i in range(2000):
            x += i * i
    return (time.monotonic() - t0) * 1000


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    os.makedirs(cfg["log_dir"], exist_ok=True)
    logging.basicConfig(filename=os.path.join(cfg["log_dir"], "sensor_agent.log"),
                        format="%(asctime)s sensor_agent %(levelname)s %(message)s",
                        level=logging.INFO)
    log = logging.getLogger()
    # configuration validation: an invalid value aborts start-up
    if not (isinstance(cfg.get("interval_s"), (int, float)) and cfg["interval_s"] > 0):
        log.critical("invalid configuration: interval_s=%r must be > 0", cfg.get("interval_s"))
        sys.exit(78)
    boot = uuid.uuid4().hex[:8]
    log.info("starting boot=%s broker=%s:%s topic=%s interval=%ss",
             boot, cfg["broker_host"], cfg["broker_port"], cfg["topic"], cfg["interval_s"])

    cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sensor-agent-" + boot)
    state = {"connected": False}

    def on_connect(c, u, flags, rc, props=None):
        state["connected"] = (rc == 0)
        log.info("connected to broker %s:%s rc=%s", cfg["broker_host"], cfg["broker_port"], rc)

    def on_disconnect(c, u, flags, rc, props=None):
        state["connected"] = False
        log.error("disconnected from broker %s:%s rc=%s", cfg["broker_host"], cfg["broker_port"], rc)

    def on_connect_fail(c, u):
        log.error("broker connect failed %s:%s", cfg["broker_host"], cfg["broker_port"])

    cli.on_connect, cli.on_disconnect, cli.on_connect_fail = on_connect, on_disconnect, on_connect_fail
    cli.reconnect_delay_set(1, 2)
    try:
        cli.connect_async(cfg["broker_host"], int(cfg["broker_port"]), keepalive=5)
    except (OSError, ValueError) as e:
        log.error("broker connect error %s:%s: %s", cfg["broker_host"], cfg["broker_port"], e)
    cli.loop_start()

    db = None
    seq = 0
    next_t = time.monotonic()
    while True:
        next_t += cfg["interval_s"]
        seq += 1
        wall = burn_cpu(cfg["work_ms"])
        if wall > cfg["budget_ms"]:
            log.warning("sample %d overrun: processing took %.0f ms (budget %d ms); sample dropped",
                        seq, wall, cfg["budget_ms"])
        else:
            avail = cgroup_mem_avail_mb()
            if avail is not None and avail < cfg["mem_guard_mb"]:
                log.warning("low memory: %.0f MB available < guard %d MB; telemetry paused (safe mode)",
                            avail, cfg["mem_guard_mb"])
            else:
                try:
                    if db is None:
                        db = sqlite3.connect(cfg["buffer_db"], timeout=1)
                        db.execute("create table if not exists s(seq int, ts real, v real)")
                    db.execute("insert into s values(?,?,?)", (seq, time.time(), wall))
                    db.execute("delete from s where rowid < (select max(rowid) from s) - 200")
                    db.commit()
                    persisted = True
                except sqlite3.Error as e:
                    log.error("buffer write failed: %s; sample %d not published", e, seq)
                    try:
                        db.close()
                    except Exception:
                        pass
                    db = None
                    persisted = False
                if persisted:
                    if state["connected"]:
                        msg = json.dumps({"dev": "dev01", "boot": boot, "seq": seq, "ts": time.time()})
                        cli.publish(cfg["topic"], msg, qos=0)
                    else:
                        log.error("publish failed: not connected to broker %s:%s",
                                  cfg["broker_host"], cfg["broker_port"])
        time.sleep(max(0.0, next_t - time.monotonic()))
        if next_t < time.monotonic() - 5:
            next_t = time.monotonic()


if __name__ == "__main__":
    main()
