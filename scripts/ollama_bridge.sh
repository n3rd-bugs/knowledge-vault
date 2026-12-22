#!/usr/bin/env bash
# ollama_bridge.sh — let the KB's containers reach the Ollama on this host (PLAN.md §9).
#
# Ollama listens on 127.0.0.1 only, which a container cannot reach. Instead of
# opening Ollama itself (it has no authentication), this forwards the Docker
# bridge address (docker0, the one host.docker.internal names) to the loopback
# Ollama, and accepts connections only from container addresses. Without it the
# containers' searches fall back to keywords whenever the embedding host in
# KB_EMBED_URL is off. Run by kb-ollama-bridge.service; needs socat.
set -euo pipefail

TARGET="${KB_OLLAMA_BRIDGE_TARGET:-127.0.0.1:11434}"
# Docker's default pools for user networks; kbnet gets one of them.
ALLOW="${KB_OLLAMA_BRIDGE_ALLOW:-172.16.0.0/12}"
PORT="${TARGET##*:}"

addr=""
for _ in $(seq 1 60); do  # docker0 appears only once Docker runs
  addr="$(ip -4 -o addr show docker0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)"
  [[ -n "$addr" ]] && break
  sleep 5
done
if [[ -z "$addr" ]]; then
  echo "ollama_bridge: no docker0 address after 5 minutes" >&2
  exit 1
fi

echo "ollama_bridge: ${addr}:${PORT} -> ${TARGET}, clients from ${ALLOW} only"
exec socat "TCP-LISTEN:${PORT},bind=${addr},range=${ALLOW},reuseaddr,fork" "TCP:${TARGET}"
