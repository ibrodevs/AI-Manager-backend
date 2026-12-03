"""One inbound call from the gateway's point of view (TEL 04, TEL 15–18, TEL 20).

Order: route → greeting → caller turns → (optional) staff transfer → end.
Every lifecycle event and every transfer outcome goes through the durable outbox (TEL 12): it is written to
disk first and resent with backoff until Django acknowledges it. Only the Django reply decides what the caller
hears about a saved callback (TEL 18)."""

import uuid
from datetime import datetime, timezone as dt_timezone

from .client import GatewayError, event_payload
from .outbox import flush

TRANSFER_PATH = "/api/v1/voice/calls/{call_id}/transfer-result/"
NO_PROMISE_MESSAGE = "Сейчас все заняты. Я передам ваш запрос."


def _now():
    return datetime.now(dt_timezone.utc).isoformat()


class CallRun:
    def __init__(self, client, outbox, speech, trunk_id, dialed, caller, external_call_id, telephony=None):
        self.client = client
        self.outbox = outbox
        self.speech = speech
        self.telephony = telephony
        self.trunk_id = trunk_id
        self.dialed = dialed
        self.caller = caller
        self.external_call_id = external_call_id
        self.sequence = 0
        self.route = None
        self.company_id = None
        self.handled_transfers = set()
        self.result = None

    # --- durable messages ------------------------------------------------------

    def _next_sequence(self):
        self.sequence += 1
        return self.sequence

    def _queue(self, path, seq, body_dict, label, session=""):
        message_id = f"{self.external_call_id}:{seq}:{label}"
        self.outbox.put(message_id, self.external_call_id, seq, path, self.client.canonical(body_dict), session)
        return message_id

    def _event(self, kind, payload=None):
        seq = self._next_sequence()
        body = event_payload(self.company_id, self.external_call_id, f"{self.external_call_id}:{seq}",
                             seq, kind, _now(), payload, trace_id=self.external_call_id[:40])
        message_id = self._queue("/api/v1/voice/events/", seq, body, "event")
        return flush(self.outbox, self.client)["replies"].get(message_id)

    # --- call flow -----------------------------------------------------------

    def run(self):
        self.route = self.client.route(self.trunk_id, self.dialed, self.caller, self.external_call_id)
        if not self.route.get("allowed"):
            # The caller hears a short, honest refusal; no AI and no knowledge (T03, T04).
            self.result = {"status": "refused", "reason": self.route.get("reason")}
            return self.result
        self.company_id = self.route["companyId"]
        self._event("call.connecting")
        self._event("call.active")
        self.speech.say(self.route.get("greeting") or "Здравствуйте.")
        lead_created = False
        turns = 0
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
            turns += 1
            lead_created = lead_created or bool(reply.get("lead"))  # set by Django only after a saved lead
            self.speech.say(reply.get("text", ""))
            transfer = reply.get("transfer")
            if transfer and transfer.get("transferId") not in self.handled_transfers:
                ended = self._transfer(transfer)
                if ended:
                    self.result = {"status": "transferred", "turns": turns}
                    return self.result
        self._event("call.ended", {"reason": "client", "outcome": "lead_created" if lead_created else "no_result"})
        self.result = {"status": "ended", "turns": turns}
        return self.result

    def _transfer(self, transfer):
        """Returns True when the staff member answered and the call ended on that leg."""
        transfer_id = transfer["transferId"]
        self.handled_transfers.add(transfer_id)
        self._event("call.transferring", {"transferId": transfer_id})
        outcome = self.telephony.dial(transfer["targetE164"], int(transfer.get("timeoutS", 20)))
        result, wait_ms = outcome["result"], outcome.get("waitMs", 0)
        seq = self._next_sequence()
        message_id = self._queue(
            TRANSFER_PATH.format(call_id=self.route["callId"]), seq,
            {"transferId": transfer_id, "result": result, "waitMs": wait_ms}, "transfer",
            session=self.route["sessionToken"],
        )
        reply = flush(self.outbox, self.client)["replies"].get(message_id)
        if result == "answered":
            # The AI stays silent while the staff member talks; the call ends on the staff leg (TEL 16).
            self._event("call.ended", {"reason": self.telephony.wait_for_end(), "outcome": "transferred"})
            return True
        # Not answered: the caller hears only what Django has saved (TEL 18).
        self.speech.say(reply.get("message") if reply and reply.get("message") else NO_PROMISE_MESSAGE)
        self._event("call.active")  # back to the AI, transferring -> active
        return False


def reconcile(client, outbox, media, trunk_id):
    """After a gateway restart: compare open calls with the media service (TEL 20).

    A call whose participant is gone is closed with a signed event. A call still alive is NOT closed here:
    it waits for the media re-attachment, and the lease sweeper closes it only if nobody re-attaches in time.
    Returns a decision per call so the operator can see what happened."""
    decisions = {}
    open_calls = client.post("/api/v1/voice/reconcile/", {"trunkId": trunk_id}).get("calls", [])
    for row in open_calls:
        external = row["externalCallId"]
        if media.participant_alive(external):
            decisions[external] = "reattach_required"
            continue
        seq = int(row["lastSequence"]) + 1
        body = event_payload(row["companyId"], external, f"{external}:{seq}", seq, "call.failed",
                             _now(), {"reason": "gateway_restart_media_gone"}, trace_id="reconcile")
        outbox.put(f"{external}:{seq}:event", external, seq, "/api/v1/voice/events/", client.canonical(body))
        decisions[external] = "closed"
    flush(outbox, client)
    return decisions
