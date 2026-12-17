"""Runtime recovery verifier (predicate based) and the tool-exit ablation.

Recovery predicates for the telemetry endpoint: every managed service is
running, the expected topic shows a strictly increasing sequence of fresh
messages (received after the action) at >= 0.75 Hz across a full observation
window, and the actuator heartbeat is fresh.  The verifier never consults the
reasoner's account of what happened.
"""
import time

from testbed import bed
from raha.monitor import EXPECTED_TOPIC, HB_TOPIC

WINDOW_S = 8.0
SETTLE_S = 1.0


def predicates(mon, since, now):
    w0 = max(since, now - WINDOW_S)
    svc_ok = all(bed.svc_status(s)["state"] == "running" for s in bed.SERVICES)
    run = mon.increasing_run(EXPECTED_TOPIC, since=w0)
    hb_ok = mon.age(HB_TOPIC) < 3.0 and mon.records(HB_TOPIC, since=w0)
    return svc_ok, run, bool(hb_ok)


def verify(mon, t_action, deadline, max_wait=30.0):
    """Poll predicates until a full window holds, the wait budget ends, or the deadline passes."""
    since = t_action + SETTLE_S
    stop = min(deadline, t_action + max_wait)
    detail = {}
    while True:
        now = time.monotonic()
        svc_ok, run, hb_ok = predicates(mon, since, now)
        need = int(0.75 * min(WINDOW_S, now - since))
        detail = {"services_running": svc_ok, "fresh_increasing": run, "heartbeat_fresh": hb_ok}
        if now - since >= WINDOW_S and svc_ok and hb_ok and run >= need:
            return True, now, detail
        if now >= stop:
            return False, now, detail
        time.sleep(0.5)


def verify_tool_exit(receipt_status):
    """Ablation: trust the executor's exit status."""
    return receipt_status == "completed"
