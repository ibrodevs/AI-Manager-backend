"""Media, telephony and speech boundaries.

Real providers need external prerequisites (LiveKit credentials, a SIP trunk, a registered number).
Without them the real adapters raise NotConfigured: the call is BLOCKED, never reported as PASS.
Test adapters are explicit and labelled; they exercise the protocol, not the phone network."""


class NotConfigured(RuntimeError):
    """A real provider is missing its external prerequisite (BLOCKED)."""


class LiveKitMedia:
    """Self-hosted LiveKit room and agent. Needs LIVEKIT_URL, keys and a SIP inbound trunk."""

    def __init__(self, url="", api_key="", api_secret=""):
        if not (url and api_key and api_secret):
            raise NotConfigured("LiveKit: нужны LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET (BLOCKED)")
        raise NotConfigured("LiveKit SIP bridge: требуется SIP trunk и тестовый номер (BLOCKED)")

    def participant_alive(self, external_call_id):
        raise NotConfigured("LiveKit participant check: требуется рабочий LiveKit (BLOCKED)")


class AsteriskSip:
    """Self-hosted Asterisk as SIP/PBX gateway. Needs a provider trunk and a registered number."""

    def __init__(self, trunk_host="", trunk_user="", trunk_password=""):
        if not (trunk_host and trunk_user and trunk_password):
            raise NotConfigured("Asterisk: нужны данные SIP trunk (BLOCKED)")
        raise NotConfigured("Asterisk ARI bridge: требуется рабочий trunk (BLOCKED)")

    def dial(self, target_e164, timeout_s):
        raise NotConfigured("Asterisk dial: требуется рабочий trunk и номер сотрудника (BLOCKED)")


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
