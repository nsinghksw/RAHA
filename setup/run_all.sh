#!/usr/bin/env bash
# Full pipeline: training phase -> fit and freeze models -> test phase -> safety track -> analysis.
# Every phase is resumable; re-running skips completed runs.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${RAHA_PY:-/opt/raha/venv/bin/python}
$PY -m experiments.run --phase smoke        # optional: rule runbook on all 16 templates
$PY -m experiments.run --phase train
$PY -m experiments.fit_models
$PY -m experiments.run --phase test
$PY -m experiments.safety
$PY -m experiments.analyze
