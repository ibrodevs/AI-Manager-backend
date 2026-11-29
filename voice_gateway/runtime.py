"""One inbound call from the gateway's point of view (TEL 04, TEL 20).

Order: route → greeting → caller turns → end. Every state change is reported to Django as a signed
event with a sequence number. The gateway keeps the session token only in memory for this call."""

import uuid
from datetime import datetime, timezone as dt_timezone

from .client import GatewayError


def _now():
    return datetime.now(dt_timezone.utc).isoformat()


class CallRun:
    def __init__(self, client, speech, trunk_id, dialed, caller, external_call_id):
        self.client = client
        self.speech = speech
        self.trunk_id = trunk_id
        self.dialed = dialed
        self.caller = caller
        self.external_call_id = external_call_id
        self.sequence = 0
        self.route = None
        self.company_id = None
        self.result = None

    def _event(self, kind, payload=None):
        self.sequence += 1
        return self.client.event(
            self.company_id, self.external_call_id, f"{self.external_call_id}:{self.sequence}",
            self.sequence, kind, _now(), payload, trace_id=self.external_call_id[:40],
        )

    def run(self):
        self.route = self.client.route(self.trunk_id, self.dialed, self.caller, self.external_call_id)
        if not self.route.get("allowed"):
            # The caller hears a short, honest refusal; no AI, no knowledge (T03, T04).
            self.result = {"status": "refused", "reason": self.route.get("reason")}
            return self.result
        self.company_id = self.route["companyId"]
        self._event("call.connecting")
        self._event("call.active")
        self.speech.say(self.route.get("greeting") or "Здравствуйте.")
        transcript = []
        lead_created = False
        while True:
            line = self.speech.next_caller_line()
            if line is None:
                break
            try:
                reply = self.client.turn(self.route["callId"], self.route["sessionToken"], line, str(uuid.uuid4()))
            except GatewayError as exc:
                self._event("call.failed", {"reason": "ai_unavailable" if exc.status == 503 else "provider"})
                self.result = {"status": "failed", "reason": exc.body.get("reason", "error")}
                return self.result
            transcript.append((line, reply.get("text", "")))
            lead_created = lead_created or bool(reply.get("lead"))  # set by Django only after a saved lead
            self.speech.say(reply.get("text", ""))
            if "transfer_to_human" in reply.get("tools", []):
                self._event("call.transferring")
                self._event("call.active")  # transfer itself is TEL 15–18, not in this block
        self._event("call.ended", {"reason": "client", "outcome": "lead_created" if lead_created else "no_result"})
        self.result = {"status": "ended", "turns": len(transcript)}
        return self.result
