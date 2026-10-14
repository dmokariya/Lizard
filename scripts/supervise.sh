#!/usr/bin/env bash
# Keep Lizard running unattended: restart it if the process exits, and restart
# it if the dashboard health endpoint stops responding or reports a breach.
#
# Usage:  scripts/supervise.sh
# Env:    LIZARD_RESTART_SECONDS (default 5)
#         LIZARD_HEALTH_URL      (default http://127.0.0.1:4002/api/health)
#         LIZARD_HEALTH_GRACE    seconds of no response before kill (default 240)
#
# Run it under launchd/systemd (or a persistent terminal) so it survives the
# session; see the launchd example in this directory.
set -u
cd "$(dirname "$0")/.."

RESTART="${LIZARD_RESTART_SECONDS:-5}"
HEALTH_URL="${LIZARD_HEALTH_URL:-http://127.0.0.1:4002/api/health}"
GRACE="${LIZARD_HEALTH_GRACE:-240}"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"

SUP_LOG="lizard.supervisor.log"
say() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >> "$SUP_LOG"; }

fast=0
while true; do
  started_at=$(date +%s)
  "$PY" -m lizard &
  pid=$!
  say "lizard started (pid $pid)"
  fail_since=""
  while kill -0 "$pid" 2>/dev/null; do
    sleep 20
    if curl -fsS -m 10 "$HEALTH_URL" >/dev/null 2>&1; then
      fail_since=""
    else
      [ -z "$fail_since" ] && fail_since=$(date +%s)
      now=$(date +%s)
      if [ $((now - fail_since)) -ge "$GRACE" ]; then
        say "health endpoint unresponsive for ${GRACE}s; restarting pid $pid"
        kill "$pid" 2>/dev/null
        break
      fi
    fi
  done
  wait "$pid" 2>/dev/null
  code=$?
  uptime=$(( $(date +%s) - started_at ))
  # A process that dies immediately is usually a config/lock error, not a crash
  # worth hammering: back off exponentially instead of restarting every cycle.
  if [ "$uptime" -lt 30 ]; then
    fast=$((fast + 1))
  else
    fast=0
  fi
  delay="$RESTART"
  [ "$fast" -gt 1 ] && delay=$((RESTART * fast))
  [ "$delay" -gt 300 ] && delay=300
  say "lizard exited (code $code after ${uptime}s); restarting in ${delay}s"
  sleep "$delay"
done
