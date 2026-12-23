"""Checks each connection separately: `python -m voice_gateway.doctor [--speak]`.

Prints one line per service and exits with 1 when a required one does not work. `--speak` makes one short
paid request to the speech provider; without it nothing is billed. Keys are never printed."""

import argparse
import asyncio
import time

import aiohttp

from . import speech
from .client import GatewayClient, GatewayError
from .config import ConfigError, load, provider_problem
from .media import LiveKitServer, sip_health


async def check(config, speak=False):
    rows = []

    def row(name, ok, detail):
        rows.append((name, ok, detail))

    async with aiohttp.ClientSession() as http:
        client = GatewayClient(config.django_url, config.key_id, config.key_secret)
        try:
            calls = await asyncio.to_thread(client.post, "/api/v1/voice/reconcile/", {"trunkId": config.trunk_id})
            row("Django, подпись ключа", True, f"открытых звонков на транке: {len(calls['calls'])}")
        except GatewayError as exc:
            row("Django, подпись ключа", False, f"HTTP {exc.status}: проверьте voice_service_key и VOICE_SERVICE_KEYS_JSON")
        except Exception as exc:
            row("Django, подпись ключа", False, f"нет связи ({type(exc).__name__}): {config.django_url}")
        server = LiveKitServer(config)
        try:
            await server.rooms()
            row("LiveKit", True, config.livekit_url)
            if config.sip_health_url:
                problem = await sip_health(http, config)
                row("LiveKit SIP", not problem, {
                    "": "принимает звонки", "overloaded": "перегружен по процессору, новые звонки отклоняет",
                }.get(problem, f"нет ответа: {config.sip_health_url}"))
            inbound, outbound = await server.trunks()
            row("SIP: входящий транк", bool(inbound), f"{inbound} шт." if inbound else "выполните python -m voice_gateway.provision")
            row("SIP: перевод на сотрудника", bool(outbound), "готов" if outbound else "задайте VOICE_OUTBOUND_ADDRESS и повторите provision")
        except Exception as exc:
            row("LiveKit", False, type(exc).__name__)
        finally:
            await server.close()
        for side, title in (("stt", "Распознавание (STT)"), ("tts", "Синтез (TTS)")):
            name = "openai" if config.engine == "openai_realtime" else getattr(config, side)
            if provider_problem(config, side):
                row(title, False, f"{name}: не заданы ключ, модель или голос")
            elif name == "test":
                row(title, True, "ТЕСТОВЫЙ РЕЖИМ, не для реальных звонков")
            elif name == "openai":
                from .realtime import openai_check

                state = await openai_check(http, config)
                row(title, state == "ok", f"OpenAI Realtime, модель {config.openai_model}: {state}")
            else:
                state = await speech.elevenlabs_check(http, config, side)
                row(title, state == "ok", f"ElevenLabs: {state}")
                if speak and state == "ok":
                    row(*await (_speak(http, config) if side == "tts" else _listen(http, config)))
    return rows


async def _speak(http, config):
    started, size, first = time.monotonic(), 0, None
    try:
        async for chunk in speech.ElevenLabsTts(http, config).synthesize("Проверка голоса.", "ru"):
            first = first or time.monotonic()
            size += len(chunk)
        return "  синтез фразы", True, f"первый звук {int((first - started) * 1000)} мс, {size // 32} мс речи"
    except speech.SpeechUnavailable as exc:
        return "  синтез фразы", False, exc.code


async def _listen(http, config):
    stt = speech.ElevenLabsStt(http, config, ["ru"])
    try:
        await stt.connect()
        pcm = b""
        async for chunk in speech.ElevenLabsTts(http, config).synthesize("Сколько стоит замена масла?", "ru"):
            pcm += chunk
        for start in range(0, len(pcm), 6400):
            await stt.push(pcm[start:start + 6400])
        started = time.monotonic()
        text = await stt.finish()
        return "  распознавание фразы", "масл" in text.lower(), f"«{text}» за {int((time.monotonic() - started) * 1000)} мс"
    except speech.SpeechUnavailable as exc:
        return "  распознавание фразы", False, exc.code
    finally:
        await stt.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--speak", action="store_true", help="один короткий платный запрос к STT и TTS")
    args = parser.parse_args()
    try:
        rows = asyncio.run(check(load(), args.speak))
    except ConfigError as exc:
        raise SystemExit(f"Конфигурация: {exc}")
    for name, ok, detail in rows:
        print(f"{'OK  ' if ok else 'FAIL'}  {name}: {detail}")
    raise SystemExit(0 if all(ok for _, ok, _ in rows) else 1)


if __name__ == "__main__":
    main()
