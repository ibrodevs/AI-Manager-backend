# Бесплатный PythonAnywhere + Vercel

Backend: `https://aimanagerbackend.pythonanywhere.com`.
Frontend: `https://all-manager.vercel.app`.

Профиль использует SQLite, WSGI и один web worker. PostgreSQL, Redis, Celery
worker и платные фоновые задачи не требуются. `DJANGO_DEBUG=0`: ошибки и секреты
не показываются посетителям. Для размещения SQLite явно включается
`PYTHONANYWHERE_FREE=1`; обычный профиль по-прежнему требует PostgreSQL.

## 1. Загрузить backend

Загрузите архив `aimanagerbackend-pythonanywhere.zip` через Files и распакуйте
в домашний каталог: рядом с `manage.py` должен получиться путь
`/home/aimanagerbackend/AI-Manager-backend`.

Вместо архива можно клонировать актуальную ветку `main`:

```bash
git clone https://github.com/ibrodevs/AI-Manager-backend.git ~/AI-Manager-backend
```

В Bash console:

```bash
cd ~/AI-Manager-backend
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.pythonanywhere.example .env
chmod 600 .env
```

Версия Python в virtualenv и Web app должна совпадать. Если Python 3.12 не
доступен в списке Web, выберите доступную версию не ниже 3.12 и создайте venv
той же версией.

В редакторе Files откройте `.env` и замените `DJANGO_SECRET_KEY` на случайную
строку. Сгенерировать её можно командой:

```bash
.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(50))'
```

Сохраните этот ключ для следующих обновлений: он шифрует TOTP. Проверьте путь
`DATABASE_URL`: это файл SQLite внутри каталога проекта. Никакие пароли БД
или платные сервисы здесь не нужны. `.env` не входит в архив/Git.

## 2. База, статика и первый вход

```bash
cd ~/AI-Manager-backend
.venv/bin/python scripts/prepare-pythonanywhere.py
.venv/bin/python manage.py provision_company --email owner@example.com --name 'Моя компания'
```

Подготовка применяет миграции SQLite и собирает статику. Команда provisioning
покажет пароль первого собственника в личной консоли; сохраните его. При первом
входе через frontend нужно настроить TOTP. Используйте свой email.

Для отдельной административной учётной записи при необходимости:

```bash
.venv/bin/python manage.py createsuperuser
.venv/bin/python manage.py enrol_mfa --username YOUR_ADMIN_USERNAME
```

Подготовку можно запускать повторно при обновлениях. Предупреждения Django
`security.W005/W021` относятся к HSTS subdomains/preload и не мешают запуску.

## 3. Бесплатный Web app

**Web → Add a new web app → Manual configuration → Python 3.12**:

- Domain: `aimanagerbackend.pythonanywhere.com`.
- Source code / Working directory: `/home/aimanagerbackend/AI-Manager-backend`.
- Virtualenv: `/home/aimanagerbackend/AI-Manager-backend/.venv`.
- В WSGI-файл, открываемый по ссылке во вкладке Web, скопируйте содержимое
  [deploy/pythonanywhere_wsgi.py](../deploy/pythonanywhere_wsgi.py).
- Static files: URL `/static/`, directory
  `/home/aimanagerbackend/AI-Manager-backend/staticfiles`.
- Включите **Force HTTPS** и нажмите **Reload**.

WSGI автоматически читает `.env`. `runserver`, Docker и Gunicorn запускать не нужно.
Файл `db.sqlite3` не размещайте в Static files.

Проверка:

```bash
curl --fail https://aimanagerbackend.pythonanywhere.com/health/
curl -i https://aimanagerbackend.pythonanywhere.com/api/v1/contacts/
curl -i -X OPTIONS https://aimanagerbackend.pythonanywhere.com/api/v1/contacts/ \
  -H 'Origin: https://all-manager.vercel.app' \
  -H 'Access-Control-Request-Method: POST' \
  -H 'Access-Control-Request-Headers: authorization,content-type,x-company-id'
```

Ожидаются health `200`, contacts без токена `401`, preflight `200` и
`Access-Control-Allow-Origin: *`. Swagger: `/api/docs/`. Admin: `/admin/`.

## 4. Frontend на Vercel

В существующем проекте `ibroits-projects/all-manager` переменные Production/Preview:

```dotenv
DATA_SOURCE=django
DJANGO_API_URL=https://aimanagerbackend.pythonanywhere.com/api/v1
APP_URL=https://all-manager.vercel.app
DEMO_ENVIRONMENT=0
ALLOW_MOCK_AUTH=0
```

Они уже настроены в Vercel. После успешной проверки backend выполните **Redeploy**
frontend. Ранее созданный deployment не подхватывает изменения переменных.
Root Directory — `apps/web`, workspace-файлы за его пределами должны быть доступны.

Токен кабинета хранится в httpOnly cookie Next.js. Прямые сторонние клиенты могут
обращаться к `/api/` с любого origin, передавая `Authorization: Bearer TOKEN`
и `X-Company-ID: UUID`. Токен выдаёт `/api/v1/auth/login/`; для собственника нужен
TOTP. CORS не отменяет авторизацию, права и проверки принадлежности компании.
CSRF и MFA административного интерфейса сохраняются.

## Ограничения бесплатного режима

- Нет PostgreSQL RLS, PostgreSQL-триггеров неизменяемости и exclusion constraint
  календаря. Проверки доступа и валидация на уровне Django продолжают работать.
  Этот профиль подходит для демонстрации и проверки кабинета с тестовыми данными;
  приёмку изоляции и конкурентных записей по ТЗ он не заменяет.
- Постоянного worker/beat нет. Истечение предложений талонов и outbox можно
  обработать вручную в Bash console:

```bash
cd ~/AI-Manager-backend
.venv/bin/python manage.py run_background --once
```

- Новые бесплатные аккаунты не имеют scheduled tasks; старые могут иметь одну
  ежедневную задачу. Автоматическую обработку каждые 5 секунд этот профиль
  не обещает. Telegram/SMS/SMTP и голосовые сервисы автоматически не подключаются.
- Исходящие соединения ограничены allowlist PythonAnywhere. Базовый кабинет и
  локальный диалог не требуют внешних AI-провайдеров.
- Бесплатный аккаунт ограничен CPU, диском и одним web worker. Следите за квотой
  в Account. Веб-приложение необходимо продлевать через Web до истечения срока.
- Перед обновлением делайте копию `db.sqlite3` через Files/консоль; сохраняйте `.env`.

## Обновление и откат действующего сервера

На бесплатном профиле SQLite работает без реплики и непрерывного worker. Чтобы
резервная копия и миграция соответствовали одному состоянию, запланируйте короткое
окно обслуживания и во вкладке **Web → Disable webapp** остановите новые записи.
Проверьте, что текущая ветка `main` и `git status --short` не содержат чужих
изменений в отслеживаемых файлах. Не удаляйте локальные файлы, особенно `.env`.

В существующей Bash-консоли виртуального окружения:

```bash
cd ~/AI-Manager-backend
git rev-parse HEAD                         # запишите предыдущий SHA
.venv/bin/python scripts/backup-sqlite.py  # создаёт консистентный снимок
git pull --ff-only origin main
.venv/bin/python scripts/prepare-pythonanywhere.py
git rev-parse HEAD                         # запишите новый SHA
```

Снимок находится в `backups/` (каталог `0700`, файл `0600`), не попадает в Git и
проверяется `PRAGMA integrity_check`. Скрипт использует SQLite backup API, поэтому
не копирует один файл базы в обход возможного WAL. Сохраните ещё одну копию вне
аккаунта PythonAnywhere согласно вашей политике хранения: снимок в том же аккаунте
не защищает от потери аккаунта или диска. Не отправляйте базу и `.env` в Git.

В **Web** нажмите **Enable**, затем **Reload**. Проверьте `/health/` и `/ready/`
(оба должны дать 200, в `/ready/` база и кеш — `ok`), вход в опубликованный
кабинет, авторизованное чтение и отсутствие новых ошибок в error log. Если
какой-либо шаг до Enable не прошёл, оставьте Web выключенным и исправьте проблему.

При неудачной миграции или ошибке приложения оставьте Web выключенным.
Зафиксируйте текущую базу отдельно для разбора, затем верните **вместе** прежний
код и созданный перед обновлением снимок: `git switch --detach ПРЕДЫДУЩИЙ_SHA`,
проверьте `PRAGMA integrity_check` у снимка и скопируйте его в `db.sqlite3`
с правами `0600`. Не пытайтесь запускать старый код с уже изменённой схемой.
После восстановления выполните `manage.py check --deploy`, Enable/Reload и
проверьте `/ready/` и вход. Записи, сделанные после снимка, при откате базы
теряются; поэтому окно обслуживания и остановка записей обязательны.

Возвращение к обычному обновлению после отката: `git switch main`, проверьте
`git status`, затем выполните весь порядок с новым снимком. Сам по себе зелёный
CI не перезапускает PythonAnywhere и не подтверждает состояние его базы.

Официальные условия: [Free Accounts Features](https://help.pythonanywhere.com/pages/FreeAccountsFeatures/),
[Django/WSGI](https://help.pythonanywhere.com/pages/DeployExistingDjangoProject/).
