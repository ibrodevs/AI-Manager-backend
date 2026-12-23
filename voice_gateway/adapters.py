"""Scripted doubles for protocol tests. They are never used by the worker.

The real boundaries are voice_gateway.media (LiveKit room and SIP legs) and voice_gateway.speech."""


class TestMedia:
    """Test double for the media service. Reports which calls are still alive."""

    def __init__(self, alive=()):
        self.alive = set(alive)

    def participant_alive(self, external_call_id):
        return external_call_id in self.alive


class TestTelephony:
    """Test double for the SIP leg. Scripted outcomes; it never dials a real number."""

    def __init__(self, outcomes=("answered",), end_by="staff"):
        self.outcomes = list(outcomes)
        self.end_by = end_by
        self.dialed = []
        self.cancelled = []

    def dial(self, target_e164, timeout_s):
        self.dialed.append(target_e164)
        outcome = self.outcomes.pop(0) if self.outcomes else "no_answer"
        if outcome != "answered":
            self.cancelled.append(target_e164)  # the outgoing leg is cancelled before the AI resumes
        return {"result": outcome, "waitMs": 0 if outcome == "busy" else timeout_s * 1000}

    def wait_for_end(self):
        return self.end_by


class TestSpeech:
    """Scripted caller lines. The AI reply is recorded. This is HTTP protocol testing, not a phone call."""

    def __init__(self, caller_lines):
        self.caller_lines = list(caller_lines)
        self.spoken = []

    def next_caller_line(self):
        return self.caller_lines.pop(0) if self.caller_lines else None

    def say(self, text):
        self.spoken.append(text)
