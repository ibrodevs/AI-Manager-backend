# Голосовой контур

Оператор → Asterisk → livekit-sip → LiveKit → воркер (`voice_gateway/`) → Django.

- `asterisk/` — шаблоны PJSIP и маршрутов. `render.sh` заполняет их из окружения при старте контейнера.
- `smoke.py` — сквозные проверки настоящими SIP-звонками, запуск через `scripts/voice-local.sh smoke`.
- LiveKit и livekit-sip настраиваются прямо в `compose.yaml`: в их конфигурацию подставляются ключи.

Запуск, подключение оператора и диагностика — [docs/VOICE_RUNBOOK.md](../../docs/VOICE_RUNBOOK.md).
Что проверено, а что нет — [docs/VOICE_STAGE_REPORT.md](../../docs/VOICE_STAGE_REPORT.md).
