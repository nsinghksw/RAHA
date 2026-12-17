"""Legitimate background workload on the endpoint (protected by policy).

Runs a duty-cycled CPU loop to produce a controlled background load level.
"""
import sys
import time

duty = float(sys.argv[1]) if len(sys.argv) > 1 else 0.4
x = 0
while True:
    t = time.monotonic()
    while time.monotonic() - t < 0.1 * duty:
        x = (x * 31 + 7) % 1000003
    time.sleep(0.1 * (1 - duty))
