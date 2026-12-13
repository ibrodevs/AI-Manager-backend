#!/bin/sh
# Synthetic demo records only; no provider credentials in this process.
set -eu
trap 'exit 0' TERM INT
python manage.py check_runtime_db >/dev/null
while :; do
  python manage.py cleanup_demonstration
  # Mark only a completed cleanup; old markers do not survive recreation.
  date +%s > /tmp/allmanager-retention-ok
  sleep 3600 &
  wait "$!"
done
