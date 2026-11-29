# Голосовой контур (self-hosted, локально)

- `livekit` — медиасервер LiveKit (TEL 03). Конфигурация: `livekit.yaml`, ключи в `LIVEKIT_KEYS`.
- `asterisk` — SIP/PBX шлюз (TEL 01, TEL 16–17). Trunk-данные задаются вне репозитория.

Сервисы включаются профилем `voice`: `docker compose --profile voice up -d livekit asterisk`.
Без профиля контур не запускается, базовый запуск кабинета от него не зависит.

Статусы: образы и теги **не проверены** до первого `docker compose pull`.
Реальный SIP-звонок требует SIP trunk, номер и номер сотрудника: **BLOCKED** до их выдачи.
