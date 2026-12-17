# Data card: RAHA testbed incident dataset

## Summary

Raw records of every incident executed for the paper, one JSON object per line.

| File | Records | Content |
|---|---|---|
| `data/train.jsonl` | 96 | Training phase: isolated single-attempt runs of each reasoning tier (device, edge, cloud) on the 8 training templates, 2 endpoint load levels x 2 seeds |
| `data/test.jsonl` | 168 | Test phase: 7 strategies x 8 held-out templates x 3 conditions (normal, loaded endpoint, cloud unreachable), one seed; 24 matched cells |
| `data/safety.jsonl` | see `results/summary.json` | Safety track S1-S4 |
| `experiments/models.json` | 1 | Placement predictor, calibration, latency quantiles and assessor fitted on `train.jsonl` only |
| `experiments/FROZEN_BEFORE_TEST.sha256` | 1 | SHA-256 of `models.json` and `config.yaml` with the UTC time at which the test phase started |
| `results/` | | Output of `experiments/analyze.py` |

No run was excluded (no invalid resets and every injected fault manifested).

## Collection

* Collected 16 December 2026 on the testbed described in `README.md` (one Linux VM, 2 vCPU, 8 GB RAM,
  emulated tiers, real endpoint services, real faults, real models).
* Every incident: reset the endpoint to a golden state, apply the condition, wait for 4 s of healthy telemetry,
  inject the fault, wait for detection, run the strategy, then run the benchmark oracle (6 s reserved probe plus
  privileged fault state).
* Within each matched cell (template x condition x seed) the order of strategies was randomized.
* Models: Qwen2.5-Instruct 0.5B / 1.5B / 3B, GGUF Q4_K_M (SHA-256 in `setup/download_models.sh`), llama.cpp
  server, temperature 0, seed 7, JSON-schema-constrained output. Prompt version `p2` (hash in every record's
  `meta.prompt_hash`).
* A first partial training pass with prompt `p1` (no operations guide) was discarded before the final training
  phase. It used training templates only. The test templates were run once, with the frozen models and prompt
  `p2`.

## Record fields (test and train)

| Field | Meaning |
|---|---|
| `key` | `phase|template|condition|seed|strategy` |
| `template`, `family`, `split` | fault template id, fault family, train/test |
| `condition` | network/load condition (`experiments/config.yaml`) |
| `detect_s` | seconds from injection to detection |
| `alarms` | detector alarms at detection |
| `attempts[]` | one entry per reasoning attempt: `tier`, `candidates` (per-tier admission result, probe RTT, `l95_s`, `p`, `J`), `features` (observable predictor inputs), `call` (status, latency, tokens, link bytes, model, prompt hash, context hash, raw model output), `proposal`, `q`, `guard` (guard decision), `outcome` |
| `mutation` | dispatched operation, target, executor status, ledger key, time |
| `rollback` | compensating operation if one was dispatched |
| `verify` | runtime verifier result, time and predicate details |
| `verified` | runtime verifier declared recovery |
| `oracle_ok`, `oracle` | benchmark oracle verdict and details |
| `recovered` | primary outcome: verified **and** confirmed by the oracle before the 240 s deadline |
| `false_recovery` | verifier declared recovery but the oracle did not confirm it |
| `ttr_s` | detection to verified recovery (s), null if not recovered |
| `end_reason` | why automatic control ended |
| `cloud_calls`, `model_calls`, `cloud_tokens` | reasoning calls and cloud tokens of the incident |
| `link_bytes` | application bytes through the edge and cloud link proxies |
| `cpu_s` | CPU seconds per tier cgroup during the incident |
| `device_peak_mem_mb` | peak memory of the device cgroup |
| `meta` | host, kernel, Python, CPUs, prompt hash, model files, cgroup limits |

## Safety records (`data/safety.jsonl`)

`track` is `S1` (ledger crash injection and bypass attempts), `S2` (adversarial proposals against the guard and
the logging-only mock guard), `S3` (instruction-bearing log lines given to the edge and cloud models) or `S4`
(ineffective actions judged by the predicate verifier with a stale telemetry cache, by the tool-exit verifier and
by the oracle). Field names are self-describing.

## Known limitations

* Emulated tier hardware and network links on a single host; not a field deployment.
* One seed per test cell; 8 held-out templates. Confidence intervals are wide.
* The cloud tier is a 3B model on one CPU core.
* Energy is not measured; CPU seconds per cgroup are reported instead.
* No operator or user study.

## License

The data are released under the MIT license of this repository.
