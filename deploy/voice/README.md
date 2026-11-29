# Голосовой контур (self-hosted, локально)

- `livekit` — медиасервер LiveKit (TEL 03). Конфигурация: `livekit.yaml`, ключи в `LIVEKIT_KEYS`.
- `asterisk` — SIP/PBX шлюз (TEL 01, TEL 16–17). Trunk-данные задаются вне репозитория.

Сервисы включаются профилем `voice`: `docker compose --profile voice up -d livekit asterisk`.
Без профиля контур не запускается, базовый запуск кабинета от него не зависит.

Проверено локально (Docker Desktop 29.8.0):
- `livekit/livekit-server:v1.8.4` — контейнер запущен, HTTP-порт 7880 отвечает.
- `andrius/asterisk:20` — контейнер запущен, `Asterisk Ready`. Ошибки загрузки `cdr_*`/`cel_*` в логе
  необязательны: эти модули здесь не используются.

Не проверено и заблокировано:
- SIP trunk провайдера и входящий номер: **BLOCKED**. Без них Asterisk не принимает внешние звонки.
- Соединение Asterisk с LiveKit (медиа) и реальный звонок: **BLOCKED** теми же данными.
- Ни один звонок через SIP не помечен PASS.
