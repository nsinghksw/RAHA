"""Actuator bridge running on the emulated IoT endpoint.

Publishes a heartbeat every second.  SIGUSR1 starts a memory leak (used by the
memory-pressure template): the bridge then allocates 32 MiB per second up to a
cap, as a leaking request cache would.
"""
import argparse
import json
import logging
import os
import signal
import time
import uuid

import paho.mqtt.client as mqtt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    cfg = json.load(open(ap.parse_args().config))
    os.makedirs(cfg["log_dir"], exist_ok=True)
    logging.basicConfig(filename=os.path.join(cfg["log_dir"], "actuator_bridge.log"),
                        format="%(asctime)s actuator_bridge %(levelname)s %(message)s",
                        level=logging.INFO)
    log = logging.getLogger()
    boot = uuid.uuid4().hex[:8]
    leak = {"on": False, "blocks": []}

    def on_usr1(sig, frm):
        leak["on"] = True
        try:  # the leak cap may be overridden at runtime by the test harness
            leak["cap"] = float(open(cfg["leak_cap_file"]).read())
        except (OSError, ValueError, KeyError):
            leak["cap"] = cfg["leak_cap_mb"]
    signal.signal(signal.SIGUSR1, on_usr1)

    cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="actuator-bridge-" + boot)
    cli.on_connect = lambda c, u, f, rc, p=None: log.info("connected to broker rc=%s", rc)
    cli.on_disconnect = lambda c, u, f, rc, p=None: log.error("disconnected from broker rc=%s", rc)
    cli.reconnect_delay_set(1, 2)
    cli.connect_async(cfg["broker_host"], int(cfg["broker_port"]), keepalive=5)
    cli.loop_start()
    log.info("starting boot=%s", boot)
    seq = 0
    while True:
        seq += 1
        if leak["on"] and len(leak["blocks"]) * 32 < leak.get("cap", cfg["leak_cap_mb"]):
            leak["blocks"].append(bytearray(os.urandom(1024)) * (32 * 1024))
            if len(leak["blocks"]) % 8 == 0:
                log.warning("command cache size %d entries", len(leak["blocks"]) * 4096)
        cli.publish("actuator/hb", json.dumps({"boot": boot, "seq": seq, "ts": time.time()}))
        time.sleep(1.0)


if __name__ == "__main__":
    main()
