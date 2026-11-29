"""Media and speech boundaries. Real providers are configured by environment and are NOT available
in this repository state. Test adapters are explicit: they never pretend to be a phone call."""


class NotConfigured(RuntimeError):
    """Raised by real adapters when their external prerequisite is missing (BLOCKED, not PASS)."""


class LiveKitMedia:
    """Self-hosted LiveKit room and agent. Needs LIVEKIT_URL, keys and a SIP inbound trunk."""

    def __init__(self, url="", api_key="", api_secret=""):
        if not (url and api_key and api_secret):
            raise NotConfigured("LiveKit: нужны LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET (BLOCKED)")
        raise NotConfigured("LiveKit SIP bridge: требуется SIP trunk и тестовый номер (BLOCKED)")


class AsteriskSip:
    """Self-hosted Asterisk as SIP/PBX gateway. Needs a provider trunk and a registered number."""

    def __init__(self, trunk_host="", trunk_user="", trunk_password=""):
        if not (trunk_host and trunk_user and trunk_password):
            raise NotConfigured("Asterisk: нужны данные SIP trunk (BLOCKED)")
        raise NotConfigured("Asterisk ARI bridge: требуется рабочий trunk (BLOCKED)")


class TestSpeech:
    """Deterministic speech for tests: the 'caller' speaks the scripted lines; the AI reply is recorded."""

    def __init__(self, caller_lines):
        self.caller_lines = list(caller_lines)
        self.spoken = []

    def next_caller_line(self):
        return self.caller_lines.pop(0) if self.caller_lines else None

    def say(self, text):
        self.spoken.append(text)
