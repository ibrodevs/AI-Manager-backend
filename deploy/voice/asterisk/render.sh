#!/bin/sh
# Fills the templates from the environment into $1 (default /etc/asterisk). Prints no secrets.
# Usage in the container: render.sh && exec asterisk -f
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:-/etc/asterisk}
: "${VOICE_SIP_USERNAME:?Set VOICE_SIP_USERNAME}" "${VOICE_SIP_PASSWORD:?Set VOICE_SIP_PASSWORD}"
: "${LIVEKIT_SIP_ADDRESS:?host:port of livekit-sip}" "${VOICE_TRUNK_ID:?Set VOICE_TRUNK_ID}"
: "${SIP_OPERATOR_ADDRESS:?host:port of the operator}"
PBX_BIND=${PBX_BIND:-0.0.0.0:5060}
LIVEKIT_SIP_MATCH=${LIVEKIT_SIP_MATCH:-${LIVEKIT_SIP_ADDRESS%:*}}
SIP_OPERATOR_MATCH=${SIP_OPERATOR_MATCH:-${SIP_OPERATOR_ADDRESS%:*}}
SIP_OPERATOR_DOMAIN=${SIP_OPERATOR_DOMAIN:-${SIP_OPERATOR_ADDRESS%:*}}
PBX_RTP_START=${PBX_RTP_START:-10000} PBX_RTP_END=${PBX_RTP_END:-10100}
PBX_FALLBACK_NUMBER=${PBX_FALLBACK_NUMBER:-} VOICE_OUTBOUND_NUMBER=${VOICE_OUTBOUND_NUMBER:-}
SIP_OPERATOR_QUALIFY=${SIP_OPERATOR_QUALIFY:-0}
PBX_NAT= SIP_OPERATOR_AUTH_LINE= SIP_OPERATOR_AUTH_SECTIONS=
if [ -n "${PUBLIC_IP:-}" ]; then
  PBX_NAT="external_media_address=$PUBLIC_IP
external_signaling_address=$PUBLIC_IP
local_net=${PBX_LOCAL_NET:-172.16.0.0/12}"
fi
# Two ways in which operators authenticate: by address (nothing to add) or by login with registration.
if [ -n "${SIP_OPERATOR_USERNAME:-}" ]; then
  : "${SIP_OPERATOR_PASSWORD:?Set SIP_OPERATOR_PASSWORD}"
  SIP_OPERATOR_AUTH_LINE="outbound_auth=operator-auth
from_user=$SIP_OPERATOR_USERNAME"
  SIP_OPERATOR_AUTH_SECTIONS="[operator-auth]
type=auth
auth_type=userpass
username=$SIP_OPERATOR_USERNAME
password=$SIP_OPERATOR_PASSWORD

[operator-registration]
type=registration
transport=transport-udp
outbound_auth=operator-auth
server_uri=sip:$SIP_OPERATOR_ADDRESS
client_uri=sip:$SIP_OPERATOR_USERNAME@$SIP_OPERATOR_DOMAIN
contact_user=${SIP_OPERATOR_CONTACT_USER:-$SIP_OPERATOR_USERNAME}
retry_interval=30
forbidden_retry_interval=300
expiration=300"
fi
export VOICE_SIP_USERNAME VOICE_SIP_PASSWORD LIVEKIT_SIP_ADDRESS LIVEKIT_SIP_MATCH VOICE_TRUNK_ID SIP_OPERATOR_ADDRESS
export SIP_OPERATOR_QUALIFY SIP_OPERATOR_MATCH SIP_OPERATOR_DOMAIN SIP_OPERATOR_AUTH_LINE SIP_OPERATOR_AUTH_SECTIONS PBX_BIND PBX_NAT
export PBX_RTP_START PBX_RTP_END PBX_FALLBACK_NUMBER VOICE_OUTBOUND_NUMBER
umask 077
mkdir -p "$OUT"
for template in "$HERE"/*.tmpl; do
  # awk instead of envsubst: only names from the environment are replaced, ${EXTEN} and other PBX variables stay.
  awk '{
    line = $0; out = ""
    while (match(line, /\$\{[A-Z_][A-Z0-9_]*\}/)) {
      name = substr(line, RSTART + 2, RLENGTH - 3)
      out = out substr(line, 1, RSTART - 1) ((name in ENVIRON) ? ENVIRON[name] : substr(line, RSTART, RLENGTH))
      line = substr(line, RSTART + RLENGTH)
    }
    print out line
  }' "$template" > "$OUT/$(basename "$template" .tmpl)"
done
cp "$HERE/modules.conf" "$OUT/modules.conf"
# Asterisk reads these files after it has dropped root, and they are readable by their owner only.
if [ "$(id -u)" = 0 ] && id asterisk > /dev/null 2>&1; then
  chown -R asterisk:asterisk "$OUT"
fi
