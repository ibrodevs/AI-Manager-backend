# Этапы 1–3: локальный контур

Этот контур запускается без платных AI, STT/TTS и телефонных провайдеров. Он
подготавливает PostgreSQL, Redis/Celery, приватное S3-совместимое хранилище
SeaweedFS и Django API к последующему подключению сервисов.

## Первый запуск

Нужны Docker Desktop с Compose и свободный локальный порт `8000`.
Скопируйте `.env.docker.example` в неотслеживаемый `.env.docker` и задайте
разные случайные hex-значения для всех паролей и `DJANGO_SECRET_KEY`.
Если `8000` занят, измените `API_BIND_PORT`, например на `18000`.

```bash
docker compose --env-file .env.docker up --build -d
docker compose --env-file .env.docker ps
curl --fail http://127.0.0.1:8000/health/
curl --fail http://127.0.0.1:8000/ready/
```

SeaweedFS не публикует наружу S3 или административные порты: к нему обращаются
только сервисы внутренней Compose-сети. Bucket создаётся автоматически и
защищён S3-ключами. В базе хранится только ключ и метаданные записи;
постоянные публичные URL не хранятся.

## Роли PostgreSQL

- `allmanager_bootstrap` создаётся образом PostgreSQL и не используется API.
- `allmanager_migrator` владеет схемой и запускает только миграции.
- `allmanager_runtime` используется Django API и не обходит RLS.
- `allmanager_worker` наследует runtime-доступ и используется Celery.

Для volume, созданного старой версией Compose, сначала сделайте резервную
копию, задайте `DATABASE_BOOTSTRAP_URL` и выполните:

```bash
set -a
. ./.env.docker
set +a
DATABASE_BOOTSTRAP_URL='postgresql://EXISTING_ADMIN:PASSWORD@127.0.0.1:5432/allmanager' \
  ./scripts/reconcile-runtime-roles.sh
```

Если bootstrap-пользователь старого volume назывался `allmanager_migrator`,
именно его прежний пароль нужен для однократного reconciliation. После
успешного выполнения роль становится `NOSUPERUSER NOBYPASSRLS`.

## Проверка и остановка

```bash
docker compose --env-file .env.docker logs --tail=200 api worker beat
docker compose --env-file .env.docker exec api python manage.py showmigrations
docker compose --env-file .env.docker down
```

Команда `down` сохраняет данные. `down -v` удаляет PostgreSQL, Redis и SeaweedFS
volumes и поэтому допустима только для осознанного сброса локальной среды.

## Что пока намеренно не включено

Реальные LLM/STT/TTS, SIP/телефония, публичный домен и production-секреты не
нужны для этого шага. Их подключают после готовности UX и локальных сценариев,
чтобы платная подписка не простаивала.
