#!/bin/sh
# Container entry point (P3, Group 2): one scheduler process plus N Uvicorn workers.
#
#   RUN_SCHEDULER    true (default) starts `python -m app.scheduler` next to the web workers;
#                    false when the jobs run elsewhere (the "scheduler" service of docker-compose.yml).
#   WEB_CONCURRENCY  number of Uvicorn workers. When unset it follows the memory limit of the
#                    container: a web worker needs about 200 MB, the scheduler about 65 MB, so a
#                    512 MB instance (Render free) gets 1 worker, 1 GB gets 3, at most 4.
#   PORT             listening port (default 8000).
set -e

if [ -z "$WEB_CONCURRENCY" ]; then
    limit=""
    if [ -r /sys/fs/cgroup/memory.max ]; then
        limit=$(cat /sys/fs/cgroup/memory.max)
    elif [ -r /sys/fs/cgroup/memory/memory.limit_in_bytes ]; then
        limit=$(cat /sys/fs/cgroup/memory/memory.limit_in_bytes)
    fi
    case "$limit" in
        ''|max|*[!0-9]*) WEB_CONCURRENCY=2 ;;
        *)
            mb=$((limit / 1048576))
            if [ "$mb" -gt 65536 ]; then
                WEB_CONCURRENCY=2  # no real limit (cgroup v1 reports a huge number)
            else
                WEB_CONCURRENCY=$(( (mb - 100) / 250 ))
                if [ "$WEB_CONCURRENCY" -lt 1 ]; then WEB_CONCURRENCY=1; fi
                if [ "$WEB_CONCURRENCY" -gt 4 ]; then WEB_CONCURRENCY=4; fi
            fi
            ;;
    esac
fi

if [ "${RUN_SCHEDULER:-true}" = "true" ]; then
    # Restarted if it ever exits; stopped with the container.
    ( while true; do python -m app.scheduler; echo "scheduler exited, restarting in 5 s" >&2; sleep 5; done ) &
fi

echo "Starting Uvicorn with $WEB_CONCURRENCY worker(s)"
# The web workers never run the cron jobs themselves.
export SCHEDULER_MODE=off
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --workers "$WEB_CONCURRENCY"
