# AI-Manager backend

Самостоятельный backend ALL-менеджера: Django REST Framework, PostgreSQL с RLS, Redis/Celery и приватное S3-совместимое хранилище аудиозаписей.

Для бесплатного PythonAnywhere есть отдельный профиль `PYTHONANYWHERE_FREE=1`:
SQLite, WSGI, без Redis и постоянных фоновых задач. Инструкция —
[PYTHONANYWHERE.md](docs/PYTHONANYWHERE.md). Этот демонстрационный профиль не имеет PostgreSQL RLS.

Frontend находится отдельно: [ibrodevs/AI-Manager](https://github.com/ibrodevs/AI-Manager).

Для показа клиенту на PythonAnywhere: [создание демо-владельца и заполненного кабинета](docs/DEMO_OWNER.md).

```bash
./scripts/dev.sh --demo
```

API: `http://127.0.0.1:8000`, Swagger: `/api/docs/`. Нужны Python 3.12 или uv. Node.js и frontend для запуска API не нужны. Скрипт печатает случайный пароль локального демо-аккаунта; собственник настраивает TOTP при первом входе через frontend.

Во frontend задайте:

```dotenv
DATA_SOURCE=django
DJANGO_API_URL=http://127.0.0.1:8000/api/v1
```

- [Запуск, API, настройка Docker и проверки](docs/DJANGO_MVP.md)
- [Матрица приёмки MVP и оставшиеся требования](docs/MVP_ACCEPTANCE.md)
- [Отчёт о стабилизации этапа A](docs/PHASE_A_REPORT.md)
- [Локальный runbook этапов 1–3](docs/STAGES_1_3_RUNBOOK.md)
- [OpenAPI](openapi.yaml)
- [Деплой на PythonAnywhere и подключение Vercel](docs/PYTHONANYWHERE.md)

Подключение реальных провайдеров и полная приёмка ТЗ остаются отдельными задачами. Статус реализации при разделении репозиториев не изменялся.

Сохранённые голосовой сервис, Node.js-воркеры и старые SQL-миграции перенесены из frontend в [legacy/](legacy/). Основной Django backend от них не зависит.

## Финальная стабилизация

[Безопасный выпуск и возврат](docs/STAGE7_RELEASE_GATE.md) · [Постоянный изолированный контур и наблюдение](docs/STAGE7_OPERATIONS.md) · [Демосервис §23](docs/STAGE7_DEMONSTRATION.md).
