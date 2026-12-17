"""Gateway-side telemetry collector.

Subscribes to both brokers and keeps a timestamped history of every telemetry
and heartbeat message (monotonic receive time, boot id, sequence number).  The
runtime verifier and the observation builder read from it.  `freeze()` makes
the collector serve a stale cached view; it is used only by the adversarial
stale-cache test.
"""
import json
import threading
import time
from collections import defaultdict, deque

import paho.mqtt.client as mqtt

EXPECTED_TOPIC = "telemetry/dev01"
HB_TOPIC = "actuator/hb"


class Monitor:
    def __init__(self, brokers, topics=("telemetry/#", HB_TOPIC), name="gw-monitor"):
        self.hist = defaultdict(lambda: deque(maxlen=600))
        self.lock = threading.Lock()
        self.frozen_at = None
        self.clients = []
        for i, port in enumerate(brokers):
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{name}-{i}-{time.time_ns() % 10**9}")
            c.on_connect = lambda cl, u, f, rc, p=None: [cl.subscribe(t) for t in topics]
            c.on_message = self._on_msg
            c.reconnect_delay_set(1, 1)
            c.connect_async("127.0.0.1", port, keepalive=5)
            c.loop_start()
            self.clients.append(c)

    def _on_msg(self, c, u, msg):
        try:
            d = json.loads(msg.payload)
            rec = (time.monotonic(), d.get("boot"), int(d.get("seq", -1)))
        except Exception:
            return
        with self.lock:
            self.hist[msg.topic].append(rec)

    def close(self):
        for c in self.clients:
            c.loop_stop()
            c.disconnect()

    def freeze(self):
        self.frozen_at = time.monotonic()

    def unfreeze(self):
        self.frozen_at = None

    def _now(self):
        return self.frozen_at if self.frozen_at is not None else time.monotonic()

    def records(self, topic, since=None):
        with self.lock:
            r = list(self.hist.get(topic, ()))
        lim = self.frozen_at
        if lim is not None:
            r = [x for x in r if x[0] <= lim]
        if since is not None:
            r = [x for x in r if x[0] >= since]
        return r

    def age(self, topic):
        r = self.records(topic)
        return (self._now() - r[-1][0]) if r else float("inf")

    def rate(self, topic, window=10.0):
        now = self._now()
        return len(self.records(topic, since=now - window)) / window

    def topics_seen(self, window=30.0):
        now = self._now()
        with self.lock:
            keys = list(self.hist)
        return sorted(t for t in keys if self.records(t, since=now - window))

    def increasing_run(self, topic, since):
        """Number of messages received after `since` that form a strictly increasing
        sequence within one boot of the publisher."""
        r = self.records(topic, since=since)
        if not r:
            return 0
        best, cur = 1, 1
        for a, b in zip(r, r[1:]):
            if b[1] == a[1] and b[2] > a[2]:
                cur += 1
            else:
                cur = 1
            best = max(best, cur)
        return best
