"""User-space TCP shaping proxy.

Kernel netem was not available on the evaluation host, so link conditions are
emulated in user space.  Each proxy instance forwards one TCP port and applies,
per direction:

  * one-way delay      (rtt_ms / 2 per forwarded chunk, order preserved)
  * bandwidth limit    (serialisation delay = bytes / rate, FIFO per direction)
  * segment loss       (each 1448-byte segment is lost with probability p; each
                        consecutive loss costs a retransmission timeout that
                        doubles, starting at rto_ms, as TCP backoff does)
  * outages            (mode "down": new connections are reset; mode
                        "intermittent": fixed on/off schedule, data is held
                        while the link is off and new connects are refused)

The proxy counts application bytes in both directions.  It is controlled
through a line protocol on a separate control port:

  SET <json profile>   -> OK
  STATS                -> {"up": bytes, "down": bytes, "conns": n, "refused": n}
  RESET                -> OK   (zero the counters)

Usage: python netshape.py --listen 18851 --target 127.0.0.1:18101 --control 18951
"""
import argparse
import asyncio
import json
import random
import time

SEG = 1448


class Link:
    def __init__(self):
        self.profile = {"mode": "up", "rtt_ms": 0.0, "rate_kbps": 0.0,
                        "loss": 0.0, "rto_ms": 200.0, "on_s": 10.0, "off_s": 10.0}
        self.t0 = time.monotonic()
        self.stats = {"up": 0, "down": 0, "conns": 0, "refused": 0}
        self.rng = random.Random(1)

    def set(self, p):
        self.profile.update(p)
        self.t0 = time.monotonic()
        if "seed" in p:
            self.rng = random.Random(p["seed"])

    def is_on(self):
        p = self.profile
        if p["mode"] == "down":
            return False
        if p["mode"] == "intermittent":
            period = p["on_s"] + p["off_s"]
            return ((time.monotonic() - self.t0) % period) < p["on_s"]
        return True

    def wait_until_on(self):
        """Seconds until the link is next on (intermittent mode)."""
        p = self.profile
        if p["mode"] != "intermittent":
            return 0.0
        period = p["on_s"] + p["off_s"]
        phase = (time.monotonic() - self.t0) % period
        return 0.0 if phase < p["on_s"] else period - phase

    def chunk_delay(self, n):
        p = self.profile
        d = p["rtt_ms"] / 2000.0
        if p["rate_kbps"] > 0:
            d_ser = n * 8 / (p["rate_kbps"] * 1000.0)
        else:
            d_ser = 0.0
        stall = 0.0
        if p["loss"] > 0:
            for _ in range(max(1, (n + SEG - 1) // SEG)):
                k = 0  # consecutive losses of this segment; TCP doubles the RTO each time
                while k < 6 and self.rng.random() < p["loss"]:
                    k += 1
                stall += p["rto_ms"] / 1000.0 * (2 ** k - 1)
        return d, d_ser, stall


async def pump(reader, writer, link, key):
    """Copy one direction with shaping.  Serialisation is FIFO per direction."""
    next_free = time.monotonic()
    try:
        while True:
            data = await reader.read(16384)
            if not data:
                break
            w = link.wait_until_on()
            if w > 0:
                await asyncio.sleep(w)
            if link.profile["mode"] == "down":
                break
            prop, ser, rto = link.chunk_delay(len(data))
            now = time.monotonic()
            start = max(now, next_free)
            next_free = start + ser + rto
            release = next_free + prop
            if release > now:
                await asyncio.sleep(release - now)
            writer.write(data)
            await writer.drain()
            link.stats[key] += len(data)
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle(cr, cw, link, target):
    if not link.is_on():
        link.stats["refused"] += 1
        cw.transport.abort()
        return
    host, port = target
    try:
        sr, sw = await asyncio.open_connection(host, port)
    except OSError:
        link.stats["refused"] += 1
        cw.close()
        return
    link.stats["conns"] += 1
    await asyncio.gather(pump(cr, sw, link, "up"), pump(sr, cw, link, "down"))


async def control(cr, cw, link):
    try:
        while True:
            line = await cr.readline()
            if not line:
                break
            line = line.decode().strip()
            if line.startswith("SET "):
                link.set(json.loads(line[4:]))
                cw.write(b"OK\n")
            elif line == "STATS":
                cw.write((json.dumps(link.stats) + "\n").encode())
            elif line == "RESET":
                for k in link.stats:
                    link.stats[k] = 0
                cw.write(b"OK\n")
            else:
                cw.write(b"ERR\n")
            await cw.drain()
    finally:
        cw.close()


async def main(a):
    link = Link()
    host, port = a.target.rsplit(":", 1)
    target = (host, int(port))
    s1 = await asyncio.start_server(lambda r, w: handle(r, w, link, target), "127.0.0.1", a.listen)
    s2 = await asyncio.start_server(lambda r, w: control(r, w, link), "127.0.0.1", a.control)
    async with s1, s2:
        await asyncio.gather(s1.serve_forever(), s2.serve_forever())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--control", type=int, required=True)
    asyncio.run(main(ap.parse_args()))
