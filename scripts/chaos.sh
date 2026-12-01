#!/usr/bin/env bash
# Inject production-style failures into the running Docker Compose stack.
# Run while load is applied (`make load`) and watch Grafana / Jaeger / the Locust report.
#
#   scripts/chaos.sh db-restart            # Postgres restarts (failover, crash-restart)
#   scripts/chaos.sh db-outage   [secs]    # Postgres down (connections refused)
#   scripts/chaos.sh db-freeze   [secs]    # Postgres frozen: connections hang (partition / stall)
#   scripts/chaos.sh kill-replica          # SIGKILL one API container (node loss)
#   scripts/chaos.sh kill-worker           # SIGKILL one worker process inside a replica (crash)
#   scripts/chaos.sh scenario              # all of the above, spaced out, ~4 minutes
set -euo pipefail

cd "$(dirname "$0")/.."
compose() { docker compose "$@"; }
log() { printf '%s chaos: %s\n' "$(date -u +%H:%M:%S)" "$*"; }

db_restart() {
    log "restarting postgres"
    compose restart db >/dev/null
    log "postgres restarted"
}

db_outage() {
    local secs="${1:-20}"
    log "stopping postgres for ${secs}s"
    compose stop db >/dev/null
    sleep "$secs"
    compose start db >/dev/null
    log "postgres started"
}

db_freeze() {
    local secs="${1:-15}"
    log "freezing postgres for ${secs}s (connections hang instead of failing)"
    compose pause db >/dev/null
    sleep "$secs"
    compose unpause db >/dev/null
    log "postgres unfrozen"
}

kill_replica() {
    local victim replicas
    replicas="$(compose ps -q api | wc -l | tr -d ' ')"
    victim="$(compose ps -q api | head -n 1)"
    log "SIGKILL api container ${victim:0:12} (node loss)"
    docker kill --signal KILL "$victim" >/dev/null
    # Docker treats `docker kill` as a manual stop and skips the restart policy, so play the
    # orchestrator (Kubernetes/ECS would reschedule the replica) after a detection delay.
    sleep 20
    compose up -d --no-recreate --no-build --no-deps --scale "api=${replicas}" api >/dev/null 2>&1
    log "api replica rescheduled (${replicas} replicas)"
}

kill_worker() {
    local victim
    victim="$(compose ps -q api | tail -n 1)"
    log "SIGKILL one gunicorn worker in ${victim:0:12} (master respawns it)"
    docker exec "$victim" python -c "
import os, signal
pids = sorted(int(p) for p in os.listdir('/proc') if p.isdigit() and p != '1'
              and b'gunicorn' in open(f'/proc/{p}/cmdline', 'rb').read())
os.kill(pids[0], signal.SIGKILL)
print(f'killed worker pid {pids[0]}')
"
}

scenario() {
    log "scenario start"
    sleep 30; db_freeze 15
    sleep 30; kill_worker
    sleep 30; kill_replica
    sleep 40; db_outage 20
    sleep 30; db_restart
    log "scenario done"
}

case "${1:-}" in
    db-restart) db_restart ;;
    db-outage) db_outage "${2:-20}" ;;
    db-freeze) db_freeze "${2:-15}" ;;
    kill-replica) kill_replica ;;
    kill-worker) kill_worker ;;
    scenario) scenario ;;
    *) sed -n '2,12p' "$0"; exit 1 ;;
esac
