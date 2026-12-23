#!/bin/sh
# Prints .env.docker with random secrets for a local or a new staging installation:
#   umask 077; scripts/generate-env.sh > .env.docker
# Provider keys, domains and operator details stay empty.
set -eu
cd "$(dirname "$0")/.."
rnd() { python3 -c 'import secrets; print(secrets.token_hex(24))'; }
GATEWAY=$(rnd)
while IFS= read -r line; do
  case "$line" in
    POSTGRES_PASSWORD=|DATABASE_*_PASSWORD=|DJANGO_SECRET_KEY=|S3_ACCESS_KEY_ID=|S3_SECRET_ACCESS_KEY=|LIVEKIT_API_SECRET=|VOICE_SIP_PASSWORD=) echo "$line$(rnd)" ;;
    LIVEKIT_API_KEY=) echo "${line}allmanager" ;;
    VOICE_SERVICE_KEYS_JSON=) echo "$line{\"gateway-1\":\"$GATEWAY\"}" ;;
    VOICE_TRUNK_ID=) echo "${line}operator-1" ;;
    *) echo "$line" ;;
  esac
done < .env.docker.example
