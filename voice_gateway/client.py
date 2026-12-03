"""Signed HTTP client for the Django voice API (TEL 10)."""

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request


class GatewayError(Exception):
    def __init__(self, status, body):
        super().__init__(f"gateway request failed with status {status}")
        self.status = status
        self.body = body


def sign(secret, timestamp, method, path, raw):
    # Same canonical string as core.telephony.sign_service_request.
    message = f"{timestamp}.{method}.{path}.".encode() + raw
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


class GatewayClient:
    def __init__(self, base_url, key_id, secret, transport=None, timeout_s=5.0):
        self.base_url = base_url.rstrip("/")
        self.key_id = key_id
        self.secret = secret
        self.timeout_s = timeout_s
        self.transport = transport or self._http

    def _http(self, method, path, headers, raw):
        request = urllib.request.Request(self.base_url + path, data=raw, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except json.JSONDecodeError:
                return exc.code, {}

    def send_raw(self, path, raw, call_session=None):
        """One signed attempt. Every attempt gets a fresh timestamp and signature (TEL 11)."""
        stamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Service-Key-Id": self.key_id,
            "X-Service-Timestamp": stamp,
            "X-Service-Signature": sign(self.secret, stamp, "POST", path, raw),
        }
        if call_session:
            headers["X-Call-Session"] = call_session
        return self.transport("POST", path, headers, raw)

    def post(self, path, payload, call_session=None):
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        status, body = self.send_raw(path, raw, call_session)
        if status >= 400:
            raise GatewayError(status, body)
        return body

    @staticmethod
    def canonical(payload):
        """The exact bytes that the outbox stores and resends (same body, new signature each time)."""
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def route(self, trunk_id, dialed, caller, external_call_id):
        return self.post("/api/v1/voice/route/", {
            "trunkId": trunk_id, "dialed": dialed, "caller": caller, "externalCallId": external_call_id,
        })

    def turn(self, call_id, session_token, message, turn_id):
        return self.post(f"/api/v1/voice/calls/{call_id}/turns/", {"message": message, "turnId": turn_id}, call_session=session_token)

    def event(self, company_id, external_call_id, event_id, sequence, kind, occurred_at, payload=None, trace_id=""):
        return self.post("/api/v1/voice/events/", event_payload(company_id, external_call_id, event_id, sequence, kind, occurred_at, payload, trace_id))


def event_payload(company_id, external_call_id, event_id, sequence, kind, occurred_at, payload=None, trace_id=""):
    return {
        "schemaVersion": 2,
        "eventId": event_id,
        "companyId": company_id,
        "externalCallId": external_call_id,
        "kind": kind,
        "sequence": sequence,
        "occurredAt": occurred_at,
        "payload": payload or {},
        "traceId": trace_id,
    }
