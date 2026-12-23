"""Configuration of the voice worker. Everything comes from the environment; nothing is guessed.

A missing optional provider is a visible `not_configured` state. Test providers must be named explicitly."""

import json
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path

STT_PROVIDERS = {"elevenlabs", "test", "none"}
TTS_PROVIDERS = {"elevenlabs", "test", "none"}
ENGINES = {"cascade", "openai_realtime"}


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    django_url: str
    key_id: str
    key_secret: str = field(repr=False)
    livekit_url: str
    livekit_key: str
    livekit_secret: str = field(repr=False)
    trunk_id: str
    country_code: str
    instance_id: str
    data_dir: Path
    http_host: str
    http_port: int
    sip_health_url: str
    outbound_trunk_name: str
    outbound_address: str
    outbound_number: str
    engine: str
    stt: str
    stt_fallback: str
    tts: str
    tts_fallback: str
    elevenlabs_key: str = field(repr=False)
    elevenlabs_url: str
    elevenlabs_stt_model: str
    elevenlabs_tts_model: str
    elevenlabs_voice_id: str
    elevenlabs_voice_id_ky: str
    openai_key: str = field(repr=False)
    openai_url: str
    openai_model: str
    openai_voice: str
    openai_transcribe_model: str
    vad: str
    endpoint_silence_ms: int
    endpoint_unsure_ms: int
    endpoint_silence_max_ms: int
    barge_in_ms: int
    silence_prompt_s: float
    stt_timeout_s: float
    tts_timeout_s: float
    turn_timeout_s: float
    max_calls: int
    drain_s: float

    @property
    def test_mode(self):
        return "test" in {self.stt, self.tts, self.stt_fallback, self.tts_fallback}

    @property
    def outbox_path(self):
        return self.data_dir / "outbox.sqlite3"

    @property
    def recordings_dir(self):
        return self.data_dir / "recordings"


def _choice(env, name, default, allowed):
    value = (env.get(name) or default).strip().lower()
    if value not in allowed:
        raise ConfigError(f"{name}: допустимо {', '.join(sorted(allowed))}")
    return value


def _number(env, name, default, kind=float):
    try:
        value = kind(env.get(name) or default)
    except ValueError:
        raise ConfigError(f"{name}: ожидается число") from None
    if value < 0:
        raise ConfigError(f"{name}: ожидается неотрицательное число")
    return value


def load(env=None):
    env = os.environ if env is None else env

    def get(name, default=""):
        return (env.get(name) or default).strip()

    key_id = get("VOICE_SERVICE_KEY_ID", "gateway-1")
    secret = get("VOICE_SERVICE_KEY_SECRET")
    if not secret:
        try:
            secret = json.loads(get("VOICE_SERVICE_KEYS_JSON", "{}")).get(key_id, "")
        except (json.JSONDecodeError, AttributeError):
            raise ConfigError("VOICE_SERVICE_KEYS_JSON: ожидается JSON-объект") from None
    config = Config(
        django_url=get("VOICE_DJANGO_URL", "http://127.0.0.1:8000"),
        key_id=key_id,
        key_secret=secret,
        livekit_url=get("LIVEKIT_URL"),
        livekit_key=get("LIVEKIT_API_KEY"),
        livekit_secret=get("LIVEKIT_API_SECRET"),
        trunk_id=get("VOICE_TRUNK_ID"),
        country_code=get("VOICE_COUNTRY_CODE", "996").lstrip("+"),
        instance_id=get("VOICE_INSTANCE_ID", socket.gethostname())[:60],
        data_dir=Path(get("VOICE_DATA_DIR", "./voice-data")),
        http_host=get("VOICE_HTTP_HOST", "127.0.0.1"),
        http_port=_number(env, "VOICE_HTTP_PORT", 8090, int),
        sip_health_url=get("VOICE_SIP_HEALTH_URL"),
        outbound_trunk_name=get("VOICE_OUTBOUND_TRUNK_NAME", "allmanager-outbound"),
        outbound_address=get("VOICE_OUTBOUND_ADDRESS"),
        outbound_number=get("VOICE_OUTBOUND_NUMBER"),
        engine=_choice(env, "VOICE_ENGINE", "cascade", ENGINES),
        stt=_choice(env, "VOICE_STT_PROVIDER", "none", STT_PROVIDERS),
        stt_fallback=_choice(env, "VOICE_STT_FALLBACK", "none", STT_PROVIDERS),
        tts=_choice(env, "VOICE_TTS_PROVIDER", "none", TTS_PROVIDERS),
        tts_fallback=_choice(env, "VOICE_TTS_FALLBACK", "none", TTS_PROVIDERS),
        elevenlabs_key=get("ELEVENLABS_API_KEY"),
        elevenlabs_url=get("ELEVENLABS_URL", "https://api.elevenlabs.io").rstrip("/"),
        elevenlabs_stt_model=get("ELEVENLABS_STT_MODEL", "scribe_v2_realtime"),
        elevenlabs_tts_model=get("ELEVENLABS_TTS_MODEL", "eleven_v4_turbo"),
        elevenlabs_voice_id=get("ELEVENLABS_VOICE_ID"),
        elevenlabs_voice_id_ky=get("ELEVENLABS_VOICE_ID_KY"),
        openai_key=get("OPENAI_API_KEY"),
        openai_url=get("OPENAI_REALTIME_URL", "wss://api.openai.com/v1/realtime"),
        openai_model=get("OPENAI_REALTIME_MODEL"),
        openai_voice=get("OPENAI_REALTIME_VOICE", "marin"),
        openai_transcribe_model=get("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-mini-transcribe"),
        vad=_choice(env, "VOICE_VAD", "webrtc", {"webrtc", "energy"}),
        endpoint_silence_ms=_number(env, "VOICE_ENDPOINT_SILENCE_MS", 500, int),
        endpoint_unsure_ms=_number(env, "VOICE_ENDPOINT_UNSURE_MS", 700, int),
        endpoint_silence_max_ms=_number(env, "VOICE_ENDPOINT_SILENCE_MAX_MS", 1300, int),
        barge_in_ms=_number(env, "VOICE_BARGE_IN_MS", 140, int),
        silence_prompt_s=_number(env, "VOICE_SILENCE_PROMPT_S", 10),
        stt_timeout_s=_number(env, "VOICE_STT_TIMEOUT_S", 4),
        tts_timeout_s=_number(env, "VOICE_TTS_TIMEOUT_S", 4),
        turn_timeout_s=_number(env, "VOICE_TURN_TIMEOUT_S", 30),
        max_calls=_number(env, "VOICE_MAX_CALLS", 20, int),
        drain_s=_number(env, "VOICE_DRAIN_S", 30),
    )
    missing = [name for name, value in {
        "VOICE_SERVICE_KEY_SECRET": config.key_secret,
        "LIVEKIT_URL": config.livekit_url,
        "LIVEKIT_API_KEY": config.livekit_key,
        "LIVEKIT_API_SECRET": config.livekit_secret,
        "VOICE_TRUNK_ID": config.trunk_id,
    }.items() if not value]
    if missing:
        raise ConfigError("Не заданы: " + ", ".join(missing))
    if config.outbound_number and not config.outbound_address:
        raise ConfigError("VOICE_OUTBOUND_ADDRESS нужен вместе с VOICE_OUTBOUND_NUMBER")
    return config


def provider_problem(config, side):
    """Why speech cannot work with this configuration. An empty string means that nothing is missing."""
    if config.engine == "openai_realtime":
        return "" if config.openai_key and config.openai_model else "not_configured"
    name = config.stt if side == "stt" else config.tts
    if name == "none":
        return "not_configured"
    if name == "elevenlabs" and (not config.elevenlabs_key or (side == "tts" and not config.elevenlabs_voice_id)):
        return "not_configured"
    return ""
