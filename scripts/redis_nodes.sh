#!/usr/bin/env bash
# redis_nodes.sh — start / stop / status the three LOGICAL cache nodes.
#
# Each Redis instance is one logical cache node on our consistent-hash ring.
# They run with NO persistence (--save "" --appendonly no) because a cache is
# disposable — losing it just means a cold cache, never lost source data
# (PostgreSQL is the durable store).
#
# Usage:  bash scripts/redis_nodes.sh [start|stop|status]
set -euo pipefail

PORTS=(6379 6380 6381)

start() {
  for p in "${PORTS[@]}"; do
    if redis-cli -p "$p" ping >/dev/null 2>&1; then
      echo "redis :$p already up"
    else
      redis-server --port "$p" --daemonize yes --save "" --appendonly no \
        --dir /tmp >/dev/null
      sleep 0.3
      redis-cli -p "$p" ping >/dev/null 2>&1 && echo "redis :$p started" \
        || echo "redis :$p FAILED to start"
    fi
  done
}

stop() {
  for p in "${PORTS[@]}"; do
    if redis-cli -p "$p" ping >/dev/null 2>&1; then
      redis-cli -p "$p" shutdown nosave >/dev/null 2>&1 || true
      echo "redis :$p stopped"
    else
      echo "redis :$p not running"
    fi
  done
}

status() {
  for p in "${PORTS[@]}"; do
    if redis-cli -p "$p" ping >/dev/null 2>&1; then
      keys=$(redis-cli -p "$p" dbsize | awk '{print $1}')
      echo "redis :$p  UP    keys=$keys"
    else
      echo "redis :$p  DOWN"
    fi
  done
}

case "${1:-start}" in
  start)  start ;;
  stop)   stop ;;
  status) status ;;
  *) echo "usage: $0 [start|stop|status]"; exit 1 ;;
esac
