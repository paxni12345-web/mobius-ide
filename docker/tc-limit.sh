#!/usr/bin/env bash
# Apply 20 Mbit/s egress bandwidth cap to sandbox bridge/tap interface (spec 23).
set -euo pipefail

IFACE="${1:-mobius-box0}"
RATE="${2:-20mbit}"

tc qdisc replace dev "$IFACE" root tbf rate "$RATE" burst 64kbit latency 50ms
