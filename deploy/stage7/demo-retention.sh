#!/bin/sh
# Synthetic demo records only; no provider credentials in this process.
set -eu
trap 'exit 0' TERM INT
python manage.py check_runtime_db >/dev/null
while :; do
  python manage.py cleanup_demonstration
  sleep 3600 &
  wait "$!"
done
