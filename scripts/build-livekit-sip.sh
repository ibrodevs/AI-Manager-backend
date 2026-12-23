#!/bin/bash
# Builds livekit-sip for the local stand. Production uses the official Docker image (deploy/voice).
# Needs about 1.5 GB of temporary space; everything except the binary is removed at the end.
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION=${LIVEKIT_SIP_VERSION:-v1.9.0}
D=${VOICE_LOCAL_DIR:-$PWD/.voice-local}
mkdir -p "$D"
TMP=$(mktemp -d)
trap 'chmod -R u+w "$TMP"; rm -rf "$TMP"' EXIT
git clone -q --depth 1 --branch "$VERSION" https://github.com/livekit/sip "$TMP/src"
cd "$TMP/src"
GOMODCACHE=$TMP/mod GOCACHE=$TMP/cache CGO_ENABLED=1 go build -o "$D/livekit-sip" ./cmd/livekit-sip
echo "готово: $D/livekit-sip ($VERSION)"
