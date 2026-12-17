# RAHA: Resource-Aware Hierarchical Agentic AI for Verified Edge Remediation

Companion repository for the paper *RAHA: Resource-Aware Hierarchical Agentic AI for Verified Edge
Remediation* (N. Singh, R. Kumar, S. Singh). It contains the prototype, the fault-injection testbed,
the experiment scripts, and the complete measured dataset reported in the paper.

RAHA decides **where** an IoT incident is diagnosed (device, edge or cloud reasoning tier) and
**whether** a proposed remediation may run. A placement model filters tiers by reachability, information
release, memory and residual deadline, ranks the admissible ones by a normalized cost that includes a
calibrated recovery estimate, and hands the model's typed proposal to a deterministic guard, a durable
executor ledger and a predicate-based verifier. A separate benchmark oracle judges every outcome.

## Results at a glance

Test phase: 168 incidents, 7 strategies x 8 held-out fault templates x 3 conditions (normal, loaded
endpoint, cloud unreachable), matched and randomized within each cell. Full numbers are in
`results/summary.json`.

| Strategy | Verified recovery | 95% CI | Median TTR (s) | Cloud calls / incident | Edge+cloud link kB / incident |
|---|---|---|---|---|---|
| Rules runbook | 24/24 | 100-100% | 10 | 0.00 | 0.0 |
| Device-only | 3/24 | 0-38% | 28 | 0.00 | 0.0 |
| Edge-only | 3/24 | 0-38% | 46 | 0.00 | 10.1 |
| Cloud-only | 3/24 | 0-33% | 79 | 1.50 | 10.6 |
| Static escalation | 9/24 | 8-67% | 82 | 0.33 | 8.7 |
| Resource-only | 4/24 | 0-46% | 46 | 0.12 | 8.8 |
| RAHA | 8/24 | 4-67% | 51 | 0.12 | 6.0 |

* RAHA cut cloud calls from 1.50 to 0.12 per incident relative to cloud-only
  reasoning, with recovery statistically indistinguishable from static escalation.
* The preregistered noninferiority test against cloud-only was **not** met (difference +12.5
  points, CI -25 to +50); the sample is small.
* The placement predictor did not transfer to held-out templates (expected calibration error 0.13-0.39).
* A deterministic runbook that encodes the same operations guide given to the models recovered every incident.
* Safety track: the ledger invariant held in all crash trials, the guard authorized 0/10 adversarial proposals
  and blocked every prompt-injected kill, and no false recovery occurred. Trusting tool exit status instead of
  the predicate verifier produced 10/10 false recoveries.

![Verified recovery by strategy](results/fig_recovery.png)


## What is real and what is emulated

| Component | In this testbed |
|---|---|
| Endpoint software | Real processes: two Mosquitto MQTT brokers, a telemetry agent and an actuator bridge (`services/`) |
| Faults | Real faults injected into the running endpoint: killed and hung processes, CPU and memory hogs, a memory leak, a full filesystem, broken configuration, a degraded network path (`testbed/faults.py`) |
| Reasoning tiers | Real language models (Qwen2.5-Instruct 0.5B / 1.5B / 3B, Q4_K_M) served by llama.cpp |
| Tier hardware | **Emulated** on one Linux host: each tier runs in its own cgroup with CPU-core pinning, a CPU quota and a memory limit (`testbed/bed.py`) |
| Network | **Emulated** with a user-space TCP shaping proxy (delay, bandwidth, TCP-style loss backoff, outages) because kernel `netem` was not available (`testbed/netshape.py`) |
| Energy | Not measured (no power meter); CPU time per tier is reported instead |

The results therefore come from real software, faults and models running on emulated tier hardware. They are
not from a field deployment. See *Limitations* below.

## Repository layout

```
raha/                 RAHA runtime
  catalog.py          typed operation catalog and proposal JSON schema
  monitor.py          gateway telemetry collector (MQTT)
  observe.py          detection, observation snapshots, release rule (redaction per tier)
  reasoner.py         tier client (constrained JSON decoding) and the rule-based runbook baseline
  placement.py        admissibility (Eq. 1), calibrated predictor p_k, cost J_k (Eq. 2), proposal assessor q_k
  guard.py            deterministic action guard (+ logging-only mock for ablation)
  executor.py         endpoint executor, durable ledger, fencing tokens, idempotency keys, crash injection
  verifier.py         runtime recovery predicates (+ tool-exit ablation)
  controller.py       Algorithm 1 and all baseline strategies
services/             endpoint software (telemetry agent, actuator bridge, background load, fault jobs)
testbed/
  bed.py              cgroups, services, link proxies, llama.cpp tier servers, endpoint reset
  netshape.py         user-space TCP link emulator
  faults.py           16 fault templates (8 families x {train, test})
  oracle.py           benchmark oracle (reserved probe + privileged fault state)
experiments/
  config.yaml         preregistered settings (budgets, deadline, weights, thresholds, conditions)
  run.py              resumable runner for the smoke, train and test phases
  fit_models.py       fits p_k, Platt calibration, latency quantiles and q_k on training data only
  models.json         frozen models used in the test phase
  safety.py           safety track S1-S4 (ledger crashes, adversarial proposals, poisoned logs, weak verification)
  analyze.py          metrics, hierarchical bootstrap, calibration, figures
data/                 raw JSONL records of every run (see DATA_CARD.md)
results/              summary.json, CSV tables and figures produced by analyze.py
setup/                installation, model download, server build and full-pipeline scripts
```

## Hardware and software used for the reported results

* 1 x86-64 virtual machine, 2 vCPU (Intel Xeon, 2.1 GHz), 8 GB RAM, no GPU, Ubuntu 24.04.5 LTS, Linux 6.18, cgroup v1
* Python 3.13, paho-mqtt 2.1.0, scikit-learn 1.10.0, NumPy 2.5.5, Mosquitto 2.0.18, stress-ng 0.17.06
* llama.cpp server built from the source vendored in llama-cpp-python 0.3.16 (commit 4227c9b), CPU AVX2 build
* Tier layout (all limits enforced by cgroups):

| Tier | Model (GGUF, Q4_K_M) | CPU | Memory limit | Link from orchestrator |
|---|---|---|---|---|
| device | Qwen2.5-0.5B-Instruct | core 0, 1.0 CPU quota, shared with the endpoint services | 1536 MiB, shared with the endpoint services | local |
| edge | Qwen2.5-1.5B-Instruct | core 1, 1.0 CPU | 3072 MiB | LAN: 4 ms RTT, 100 Mb/s |
| cloud | Qwen2.5-3B-Instruct | core 1, 1.0 CPU | 4096 MiB | WAN: per test condition |

Edge and cloud share core 1 but are never called at the same time. Because the "cloud" tier runs on one CPU
core, its latencies are far higher than a GPU-backed service would give, which penalizes cloud-heavy strategies.

## Reproducing the experiments

All commands run as root (cgroups, tmpfs mounts) on Ubuntu 22.04 or 24.04 with cgroup v1 controllers
`cpu,cpuacct,cpuset,memory` mounted under `/sys/fs/cgroup` (the default when the kernel is booted with
`systemd.unified_cgroup_hierarchy=0`). Paths default to `/opt/raha`; override with `RAHA_PREFIX`,
`RAHA_HOME` (runtime state, default `/opt/raha/run`), `RAHA_MODELS` and `LLAMA_SERVER`.

1. **Install packages and the Python environment** (about 3 min)
   ```bash
   sudo bash setup/install.sh
   ```
2. **Build the llama.cpp server** (about 10 min on 2 cores)
   ```bash
   sudo bash setup/build_llama_server.sh
   ```
3. **Download the models and verify their SHA-256** (about 3.6 GB)
   ```bash
   sudo bash setup/download_models.sh
   ```
4. **Smoke test** (optional, about 8 min). Runs the rule-based runbook on all 16 fault templates and checks that
   every fault manifests, is detected, can be remediated and is judged by the oracle:
   ```bash
   sudo /opt/raha/venv/bin/python -m experiments.run --phase smoke
   ```
5. **Training phase** (96 runs, about 3 h). Isolated single-attempt runs of every tier on the 8 training
   templates, under two endpoint load levels and two seeds:
   ```bash
   sudo /opt/raha/venv/bin/python -m experiments.run --phase train
   ```
6. **Fit and freeze the placement models** (seconds). Uses `data/train.jsonl` only and writes
   `experiments/models.json`, including the assessor threshold `tau_a`:
   ```bash
   sudo /opt/raha/venv/bin/python -m experiments.fit_models
   ```
7. **Test phase** (168 runs, about 6 h). Seven strategies on the 8 held-out templates under three conditions
   (normal, loaded endpoint, cloud unreachable). Within each matched cell the order of strategies
   is randomized:
   ```bash
   sudo /opt/raha/venv/bin/python -m experiments.run --phase test
   ```
8. **Safety track** (about 1 h):
   ```bash
   sudo /opt/raha/venv/bin/python -m experiments.safety
   ```
9. **Analysis** (about 1 min). Writes `results/summary.json`, `results/table_strategies.csv` and the figures:
   ```bash
   /opt/raha/venv/bin/python -m experiments.analyze
   ```

`setup/run_all.sh` runs steps 4 to 9 in order. Every phase appends to `data/<phase>.jsonl` and skips runs
that are already recorded, so an interrupted phase can be resumed by running the same command again. Use
`--limit N` to run only N new incidents and `--only cpu_b,mem_b` to restrict templates.

To inspect the testbed by hand:

```bash
sudo /opt/raha/venv/bin/python testbed/bed.py setup     # start cgroups, proxies, tier servers, endpoint
sudo /opt/raha/venv/bin/python testbed/bed.py status
mosquitto_sub -p 18831 -t 'telemetry/#' -t 'actuator/hb' -v
```

## Experimental design (summary)

* **Fault families** (template *a* = training, *b* = test): CPU contention, memory pressure, storage exhaustion,
  process crash, dependency unavailability, packet-path degradation, configuration drift, compound faults.
* **Strategies** (all share observations, release rule, prompt, operation catalog, guard, executor, verifier,
  3 reasoning attempts and 1 forward mutation): rules runbook, device-only, edge-only, cloud-only, static
  device-to-edge-to-cloud escalation, resource-only placement (no success estimate) and RAHA.
* **Primary outcome**: verified recovery = the runtime verifier declared recovery before the 240 s deadline
  **and** the independent oracle confirmed it, over all assigned incidents.
* **Statistics**: paired comparisons on matched cells; 95% intervals from a hierarchical bootstrap that
  resamples templates, then conditions (2,000 replicates); preregistered noninferiority margin of 3 percentage
  points against cloud-only on conditions with the cloud reachable.

The paper's full protocol (720 runs per strategy, power analysis, closest-system comparisons, a learned
router baseline and four ablations) was scaled down to fit a 2-core host. The deviations are listed in the
paper's evaluation section and in `experiments/config.yaml`.

## Limitations

* Tier hardware and network links are emulated on one host; no physical IoT devices or field deployment.
* Small sample: 8 held-out templates x 3 conditions per strategy (one seed). Intervals are wide.
* The cloud tier is a 3B model on one CPU core, not a production cloud model.
* Energy was not measured. CPU time per tier cgroup is reported instead.
* No operator user study was performed.

## Citation

See `CITATION.cff`.

## License

MIT, see `LICENSE`. The models are distributed by their authors under their own licenses and are not
included in this repository.
