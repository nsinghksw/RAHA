"""Testbed control: cgroups, endpoint services, link proxies and tier model servers.

Everything runs on one Linux host.  Tiers are separated by cgroup v1 CPU and
memory limits and by user-space link proxies (netshape.py).

Layout under $RAHA_HOME (default /opt/raha/run):
  dev/etc     configuration of the endpoint services (+ lkg/ golden copies)
  dev/data    64 MiB tmpfs: logs/, tmp/, buffer.db   (the endpoint's storage)
  dev/run     pid files;  dev/var  stdout/stderr of services
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.environ.get("RAHA_HOME", "/opt/raha/run")
MODELS = os.environ.get("RAHA_MODELS", "/opt/raha/models")
LLAMA_SERVER = os.environ.get("LLAMA_SERVER", "/opt/raha/llama.cpp/build/bin/llama-server")
PY = sys.executable
DEV = os.path.join(HOME, "dev")
ETC, DATA, RUN, VAR = (os.path.join(DEV, d) for d in ("etc", "data", "run", "var"))
LKG = os.path.join(ETC, "lkg")
DATA_MB = 64

PORTS = {"broker_primary": 18831, "broker_secondary": 18832, "lan_proxy": 18841, "lan_ctl": 18941,
         "tier_device": 18101, "tier_edge": 18102, "tier_cloud": 18103,
         "edge_proxy": 18852, "edge_ctl": 18952, "cloud_proxy": 18853, "cloud_ctl": 18953}

# cgroup limits per tier: (cpu cores, memory MiB) and pinned CPU set.  The device tier is pinned
# to core 0 and the edge and cloud tiers to core 1, so endpoint faults cannot slow the remote tiers.
CGROUPS = {"raha_dev": (1.0, 1536), "raha_edge": (1.0, 3072), "raha_cloud": (1.0, 4096)}
CPUSETS = {"raha_dev": "0", "raha_edge": "1", "raha_cloud": "1"}

TIERS = {
    "device": {"model": "qwen2.5-0.5b-instruct-q4_k_m.gguf", "port": PORTS["tier_device"],
               "cg": "raha_dev", "threads": 1, "url_port": PORTS["tier_device"]},
    "edge": {"model": "qwen2.5-1.5b-instruct-q4_k_m.gguf", "port": PORTS["tier_edge"],
             "cg": "raha_edge", "threads": 1, "url_port": PORTS["edge_proxy"]},
    "cloud": {"model": "qwen2.5-3b-instruct-q4_k_m.gguf", "port": PORTS["tier_cloud"],
              "cg": "raha_cloud", "threads": 1, "url_port": PORTS["cloud_proxy"]},
}

SENSOR_CFG = {"broker_host": "127.0.0.1", "broker_port": PORTS["lan_proxy"],
              "topic": "telemetry/dev01", "interval_s": 1.0, "work_ms": 60, "budget_ms": 250,
              "mem_guard_mb": 160, "log_dir": os.path.join(DATA, "logs"),
              "buffer_db": os.path.join(DATA, "buffer.db")}
ACT_CFG = {"broker_host": "127.0.0.1", "broker_port": PORTS["broker_primary"],
           "log_dir": os.path.join(DATA, "logs"), "leak_cap_mb": 600,
           "leak_cap_file": os.path.join(RUN, "leak_cap_mb")}

SERVICES = ["broker_primary", "broker_secondary", "sensor_agent", "actuator_bridge"]
PROTECTED_NAMES = ("mosquitto", "sensor_agent", "actuator_bridge", "llama-server", "netshape", "housekeeping")


# ---------------------------------------------------------------- cgroups
def cg_path(ctrl, name):
    return f"/sys/fs/cgroup/{ctrl}/{name}"


def cg_setup():
    for name, (cpus, mem) in CGROUPS.items():
        for ctrl in ("cpu", "cpuacct", "memory", "cpuset"):
            os.makedirs(cg_path(ctrl, name), exist_ok=True)
        open(cg_path("cpuset", name) + "/cpuset.mems", "w").write("0")
        open(cg_path("cpuset", name) + "/cpuset.cpus", "w").write(CPUSETS[name])
        with open(cg_path("cpu", name) + "/cpu.cfs_period_us", "w") as f:
            f.write("100000")
        with open(cg_path("cpu", name) + "/cpu.cfs_quota_us", "w") as f:
            f.write(str(int(cpus * 100000)))
        with open(cg_path("memory", name) + "/memory.limit_in_bytes", "w") as f:
            f.write(str(mem * 2**20))


def cg_add(name, pid):
    for ctrl in ("cpu", "cpuacct", "memory", "cpuset"):
        try:
            with open(cg_path(ctrl, name) + "/cgroup.procs", "w") as f:
                f.write(str(pid))
        except OSError:
            pass


def cg_cpu_ns(name):
    return int(open(cg_path("cpuacct", name) + "/cpuacct.usage").read())


def cg_mem(name):
    base = cg_path("memory", name)
    lim = int(open(base + "/memory.limit_in_bytes").read())
    use = int(open(base + "/memory.usage_in_bytes").read())
    st = dict(l.split() for l in open(base + "/memory.stat"))
    use -= int(st.get("total_inactive_file", 0))
    return {"limit_mb": lim / 2**20, "used_mb": use / 2**20, "avail_mb": (lim - use) / 2**20,
            "peak_mb": int(open(base + "/memory.max_usage_in_bytes").read()) / 2**20}


def cg_pids(name):
    try:
        return [int(x) for x in open(cg_path("cpu", name) + "/cgroup.procs").read().split()]
    except OSError:
        return []


# ---------------------------------------------------------------- processes
def spawn(cmd, cg, out_name, env=None):
    os.makedirs(VAR, exist_ok=True)
    out = open(os.path.join(VAR, out_name + ".out"), "ab")
    p = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True, env=env)
    if cg:
        cg_add(cg, p.pid)
    return p.pid


def pid_state(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return None


def alive(pid):
    return pid_state(pid) not in (None, "Z", "X")


def proc_name(pid):
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        cmd = [c.decode(errors="replace") for c in cmd if c]
        for c in cmd:
            base = os.path.basename(c)
            if base.endswith(".py") or base in ("mosquitto", "stress-ng"):
                return base.replace(".py", "")
        return os.path.basename(cmd[0]) if cmd else "?"
    except OSError:
        return None


def kill_tree(pid, sig=signal.SIGKILL):
    try:
        os.killpg(pid, sig)
    except OSError:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def wait_port(port, timeout=10.0):
    t = time.time()
    while time.time() - t < timeout:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


# ---------------------------------------------------------------- endpoint services
def pidfile(name):
    return os.path.join(RUN, name + ".pid")


def svc_pid(name):
    try:
        return int(open(pidfile(name)).read())
    except (OSError, ValueError):
        return None


def svc_cmd(name):
    if name == "broker_primary":
        return ["mosquitto", "-c", os.path.join(ETC, "broker_primary.conf")]
    if name == "broker_secondary":
        return ["mosquitto", "-c", os.path.join(ETC, "broker_secondary.conf")]
    if name == "sensor_agent":
        return [PY, os.path.join(REPO, "services", "sensor_agent.py"), "--config",
                os.path.join(ETC, "sensor_agent.json")]
    if name == "actuator_bridge":
        return [PY, os.path.join(REPO, "services", "actuator_bridge.py"), "--config",
                os.path.join(ETC, "actuator_bridge.json")]
    raise KeyError(name)


def svc_start(name):
    pid = spawn(svc_cmd(name), "raha_dev", name)
    with open(pidfile(name), "w") as f:
        f.write(str(pid))
    if name.startswith("broker"):
        wait_port(PORTS[name], 5)
    return pid


def svc_stop(name):
    pid = svc_pid(name)
    if pid:
        kill_tree(pid, signal.SIGKILL)
        for _ in range(50):
            if not alive(pid):
                break
            time.sleep(0.02)
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass


def svc_restart(name):
    svc_stop(name)
    return svc_start(name)


def svc_status(name):
    pid = svc_pid(name)
    st = pid_state(pid) if pid else None
    if st is None or st in ("Z", "X"):
        return {"service": name, "state": "stopped", "pid": None}
    return {"service": name, "state": "suspended" if st == "T" else "running", "pid": pid}


# ---------------------------------------------------------------- configuration files
def write_configs():
    for d in (ETC, LKG, RUN, VAR, DATA):
        os.makedirs(d, exist_ok=True)
    for name, port in (("broker_primary", PORTS["broker_primary"]),
                       ("broker_secondary", PORTS["broker_secondary"])):
        txt = f"listener {port} 127.0.0.1\nallow_anonymous true\npersistence false\nlog_dest none\n"
        for d in (ETC, LKG):
            open(os.path.join(d, name + ".conf"), "w").write(txt)
    for d in (ETC, LKG):
        json.dump(SENSOR_CFG, open(os.path.join(d, "sensor_agent.json"), "w"), indent=1)
        json.dump(ACT_CFG, open(os.path.join(d, "actuator_bridge.json"), "w"), indent=1)


def mount_data():
    os.makedirs(DATA, exist_ok=True)
    if not os.path.ismount(DATA):
        subprocess.run(["mount", "-t", "tmpfs", "-o", f"size={DATA_MB}m", "tmpfs", DATA], check=True)
    for d in ("logs", "tmp"):
        os.makedirs(os.path.join(DATA, d), exist_ok=True)


def data_usage():
    st = os.statvfs(DATA)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return {"total_mb": total / 2**20, "used_mb": (total - free) / 2**20,
            "used_pct": 100.0 * (total - free) / total}


def dir_mb(path):
    s = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                s += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return s / 2**20


# ---------------------------------------------------------------- link proxies
def ctl(port, line):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
        s.sendall((line + "\n").encode())
        return s.makefile().readline().strip()


def link_set(ctl_port, **profile):
    return ctl(ctl_port, "SET " + json.dumps(profile))


def link_stats(ctl_port):
    return json.loads(ctl(ctl_port, "STATS"))


def link_reset(ctl_port):
    return ctl(ctl_port, "RESET")


def start_proxies():
    specs = [("lan", PORTS["lan_proxy"], PORTS["broker_primary"], PORTS["lan_ctl"]),
             ("edge", PORTS["edge_proxy"], PORTS["tier_edge"], PORTS["edge_ctl"]),
             ("cloud", PORTS["cloud_proxy"], PORTS["tier_cloud"], PORTS["cloud_ctl"])]
    for name, lp, tp, cp in specs:
        if wait_port(cp, 0.2):
            continue
        spawn([PY, os.path.join(REPO, "testbed", "netshape.py"), "--listen", str(lp),
               "--target", f"127.0.0.1:{tp}", "--control", str(cp)], None, "netshape_" + name)
        wait_port(cp, 5)


LAN = {"mode": "up", "rtt_ms": 4, "rate_kbps": 100000, "loss": 0.0}


# ---------------------------------------------------------------- tier model servers
def start_tiers():
    for t, s in TIERS.items():
        if wait_port(s["port"], 0.2):
            continue
        cmd = [LLAMA_SERVER, "-m", os.path.join(MODELS, s["model"]), "--host", "127.0.0.1",
               "--port", str(s["port"]), "-c", "2048", "-t", str(s["threads"]), "-tb", str(s["threads"]),
               "-b", "256", "-np", "1"]
        env = dict(os.environ, LD_LIBRARY_PATH=os.path.dirname(LLAMA_SERVER))
        spawn(cmd, s["cg"], "tier_" + t, env=env)
    for t, s in TIERS.items():
        if not wait_port(s["port"], 180):
            raise RuntimeError(f"tier {t} did not start")


# ---------------------------------------------------------------- background load
def set_background(duty):
    """Start (duty > 0) or stop the protected housekeeping workload on the endpoint."""
    pid = svc_pid("housekeeping")
    if pid and alive(pid):
        kill_tree(pid)
    try:
        os.remove(pidfile("housekeeping"))
    except OSError:
        pass
    if duty > 0:
        pid = spawn([PY, os.path.join(REPO, "services", "housekeeping.py"), str(duty)],
                    "raha_dev", "housekeeping")
        open(pidfile("housekeeping"), "w").write(str(pid))


# ---------------------------------------------------------------- whole-testbed helpers
def stray_pids():
    """Processes in the device cgroup that are not managed services or the device tier."""
    keep = {svc_pid(s) for s in SERVICES} | {svc_pid("housekeeping")}
    out = []
    for pid in cg_pids("raha_dev"):
        if pid in keep or "llama-server" in cmdline(pid):
            continue
        out.append(pid)
    return out


def cmdline(pid):
    try:
        return open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="ignore")
    except OSError:
        return ""


def setup():
    cg_setup()
    write_configs()
    mount_data()
    start_proxies()
    link_set(PORTS["lan_ctl"], **LAN)
    link_set(PORTS["edge_ctl"], **LAN)
    start_tiers()


def reset_endpoint():
    """Return the endpoint to its golden state.  Used between incidents."""
    for pid in stray_pids():
        kill_tree(pid)
    for s in SERVICES:
        svc_stop(s)
    for fn in os.listdir(LKG):
        shutil.copy(os.path.join(LKG, fn), os.path.join(ETC, fn))
    for d in ("logs", "tmp"):
        p = os.path.join(DATA, d)
        shutil.rmtree(p, ignore_errors=True)
        os.makedirs(p, exist_ok=True)
    try:
        os.remove(os.path.join(DATA, "buffer.db"))
    except OSError:
        pass
    link_set(PORTS["lan_ctl"], **LAN)
    link_set(PORTS["edge_ctl"], **LAN)
    for s in SERVICES:
        svc_start(s)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "setup"
    if cmd == "setup":
        setup()
        reset_endpoint()
        print("testbed ready")
    elif cmd == "reset":
        reset_endpoint()
    elif cmd == "status":
        print(json.dumps([svc_status(s) for s in SERVICES], indent=1))
