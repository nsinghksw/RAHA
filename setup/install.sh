#!/usr/bin/env bash
# Install system packages and the Python environment.  Run as root on Ubuntu 22.04/24.04.
set -euo pipefail
PREFIX=${RAHA_PREFIX:-/opt/raha}
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y mosquitto mosquitto-clients stress-ng sqlite3 \
    build-essential cmake git python3-venv iproute2
mkdir -p "$PREFIX"
python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install -r "$(dirname "$0")/../requirements.txt"
# the system mosquitto service is not used; the testbed starts its own brokers
systemctl disable --now mosquitto 2>/dev/null || true
echo "python environment: $PREFIX/venv"
