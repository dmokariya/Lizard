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

while true; do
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
  say "lizard exited (code $code); restarting in ${RESTART}s"
  sleep "$RESTART"
done
