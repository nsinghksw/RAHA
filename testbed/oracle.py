"""Benchmark oracle.  Independent of every strategy and of the runtime verifier.

It uses a reserved probe (its own MQTT clients, opened only for the check, with
client ids the runtime never uses) and privileged fault state supplied by the
fault template.  Its verdict is the ground truth for recovery.
"""
import time

from testbed import bed
from raha.monitor import Monitor, EXPECTED_TOPIC, HB_TOPIC

PROBE_S = 6.0


def judge(template, inj):
    mon = Monitor([bed.PORTS["broker_primary"], bed.PORTS["broker_secondary"]], name="oracle-probe")
    try:
        t0 = time.monotonic()
        time.sleep(PROBE_S)
        run = mon.increasing_run(EXPECTED_TOPIC, since=t0)
        hb = len(mon.records(HB_TOPIC, since=t0))
    finally:
        mon.close()
    svc = all(bed.svc_status(s)["state"] == "running" for s in bed.SERVICES)
    priv_ok, priv_detail = template.cleared(inj)
    ok = run >= int(PROBE_S * 0.7) and hb >= int(PROBE_S * 0.7) and svc and priv_ok
    return ok, {"probe_run": run, "probe_hb": hb, "services_running": svc,
                "privileged_ok": priv_ok, "privileged": priv_detail}
