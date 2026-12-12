# Шлюз ассистента: безопасная интеграция и передача (v1)

Это проверяемый шлюз **без AI**. Он вызывает существующие CRM, календарь, поликлинику, Inbox и очередь. Нет LLM, STT, TTS, новых внешних отправок, платежей или реальных звонков. Исторические модули и настройки ключей прежних провайдеров не означают, что провайдер этого шлюза подключён; не подключайте и не переиспользуйте их для проверки. В кабинете отображается **«AI не подключён»**. Сохранённый режим и доступность синтетического теста — отдельные состояния.

Машинные входы и ответы всех 27 операций входят в OpenAPI: `paths["/api/v1/ai-gateway/invoke/"].post["x-gateway-contract"].functions`. Реестр строится из реальных валидаторов и не читает базу. При включённом изолированном режиме прежний текстовый модуль Django также не создаёт сетевой LLM-клиент, даже если сторонняя настройка случайно сохранилась. Это не замена отключению всех внешних каналов при развёртывании.

## Вход и граница доступа

Маршруты: GET /api/v1/ai-gateway/status/, POST /api/v1/ai-gateway/start/, POST /api/v1/ai-gateway/invoke/. Схема: /api/schema/?format=json. Для всех трёх нужен X-Company-ID (UUID) и обычная bearer-сессия владельца с недавней подтверждённой MFA. Не записывайте значение bearer в документацию, браузер, журналы или отчёт. Панель /app/assistant/gateway только читает статус/историю, не открывает browser proxy для изменений.

Шлюз заново проверяет владельца и его MFA, компанию, глобальный и tenant-опцион синтетики, активный тариф с разрешённой функцией и каналом, сохранённый режим и согласие, включая повторы. Режимы: leads, consultation, booking, semi. Запись, перенос, отмена и вступление в очередь требуют booking или semi. Допуск шлюза не отменяет более узкие проверки домена. Нельзя подставить компанию, пользователя, роль, модель, SQL, внешний URL или версию знаний в аргументах. Отдельной сервисной идентичности для живого AI ещё нет; согласуйте её отдельно с минимальными правами, без переиспользования учётных данных владельца, прямого доступа БД или админки.

Для старта укажите ровно одно: conversationId существующего согласованного диалога или заранее выданный владельцу consentId с разрешением создания. Второй вариант вызывает штатный Inbox start_thread и связывает ровно один реальный поток с грантом; повтор не создаёт второй. Клиент не выдаёт и не продлевает согласие. После отзыва/истечения запрещаются и новые вызовы, и повторы. После окончания/отзыва старой авторизации тот же владелец может снова привязать открытый диалог без сброса журнала; другой владелец не может присвоить эту сессию.

| Группа | Чтение, без ключа | Изменение, ключ обязателен | Поля и источники |
|---|---|---|---|
| Опубликованный контекст, 9 | get_company_info, get_branches, get_services, get_prices, get_working_hours, get_employees, get_knowledge_base, get_faq, get_assistant_config | Нет | [Точные контракты контекста](STAGE6_CONTEXT.md), core/gateway6/ops_info.py |
| CRM, 4 | find_customer | create_customer, create_lead, update_lead | [Точные контракты CRM](STAGE6_CRM_CALENDAR.md), core/gateway6/ops_business.py |
| Запись и очередь, 6 | get_available_slots, get_waitlist_status | create_booking, cancel_booking, reschedule_booking, add_to_waitlist | [Точные контракты календаря/поликлиники](STAGE6_CRM_CALENDAR.md), core/gateway6/ops_business.py |
| Диалог и коммуникации, 8 | Нет | transfer_to_operator, request_callback, save_message, save_call, save_transcript, save_summary, send_notification, finish_conversation | [Точные контракты коммуникаций](STAGE6_EVENTS_COMMS.md), core/gateway6/ops_comms.py |

Контекстные ответы содержат целочисленную version и опубликованное время publishedAt из одного разрешённого снимка. Не смешивайте страницы разных версий. configurationVersion привязана к опубликованному снимку; assistantConfigVersion в status — строковая текущая сохранённая версия для проверки допуска. Ни одна не означает подключение. Черновики, сырые документы и вложения не выдаются. find_customer не ищет по всей CRM: только уже связанный контакт. Запись использует обычные графики, лимиты и конфликты и возвращает held, не подтверждение. save_transcript, save_summary и save_call сохраняют синтетические входные данные: не распознают речь, не генерируют результат и не создают звонок.

## Формы HTTP и повтор

Вымышленные UUID и UTC-время ниже предназначены только для чтения документа. X-Company-ID берите из приватного манифеста; значение аутентификации не включено.

| Маршрут | Тело | Форма ответа HTTP 200 |
|---|---|---|
| GET /api/v1/ai-gateway/status/ | Нет | {"providerStatus":"not_connected","syntheticEnabled":true,"assistantMode":"booking","assistantConfigVersion":"1","knowledgeVersion":"1","history":[],"events":[]} |
| POST /api/v1/ai-gateway/start/ | {"consentId":"15316d60-17ab-4ab6-af2e-c503e0fcaabc"} | {"sessionId":"80bfa53d-4a4f-40fd-bbe0-8b696ad605f5","conversationId":"be1cc738-7d26-40ca-85dd-15a5295849bd","expiresAt":"2026-12-12T10:10:00Z","providerStatus":"not_connected","mode":"synthetic"} |
| POST /api/v1/ai-gateway/invoke/ | {"sessionId":"80bfa53d-4a4f-40fd-bbe0-8b696ad605f5","operation":"find_customer","arguments":{}} | {"sessionId":"80bfa53d-4a4f-40fd-bbe0-8b696ad605f5","operation":"find_customer","result":{"contactId":null,"found":false,"created":false},"replayed":false,"mode":"synthetic"} |
| POST /api/v1/ai-gateway/invoke/ (после создания контакта) | {"sessionId":"80bfa53d-4a4f-40fd-bbe0-8b696ad605f5","operation":"create_lead","arguments":{"title":"Синтетическая заявка","type":"booking"},"idempotencyKey":"fixture-lead-001"} | {"sessionId":"80bfa53d-4a4f-40fd-bbe0-8b696ad605f5","operation":"create_lead","result":{"leadId":"bdf7e64b-9252-44a8-b85a-e6bad51296b9","number":1,"status":"new","created":true},"replayed":false,"mode":"synthetic"} |

Один ключ на одно намерение: 8–96 символов A–Z a–z 0–9 _ -. Идентичный повтор возвращает ранее сохранённый результат с replayed:true и не пишет второй объект. Повтор с изменёнными параметрами/именем операции даёт 409 gateway_conflict. Если исполнение известно, но сохранённый результат уже нечитаем (срок его чтения 1200 секунд или проблема расшифровки), ответ 409 {"detail":"Операция уже выполнена, сохранённый ответ больше недоступен.","code":"gateway_replay_unavailable"}. **Не выдавайте новую команду с новым ключом**: сначала сверить фактическую запись и журнал. Это не продление сессии, первоначально она ограничена обычной авторизацией и десятью минутами. При неясном сетевом результате адаптер останавливается без автоматической повторной операции.

Ошибки имеют форму {"detail":"…","code":"gateway_conflict"}. Не используйте текст для ветвления. 400 gateway_invalid — формат/аргументы; 401 — требуется аутентификация; 403 gateway_denied / gateway_mode_denied / gateway_plan_denied / gateway_consent_required; 404 gateway_not_found — ресурс отсутствует или недоступен; 409 gateway_conflict или gateway_replay_unavailable; 429 gateway_limit; 503 gateway_unavailable. В диагностике используйте ID события/цепочки, операцию, итог и безопасный код, а не payload, персональный текст или токен.

## События и доставка

Все 21 события §32.4, версия схемы 1:

- call.started, call.answered, call.ended, call.missed, call.transferred;
- message.received, message.sent, conversation.started, conversation.ended, conversation.handover;
- lead.created, lead.updated, booking.created, booking.cancelled, booking.rescheduled, slot.released;
- knowledge.updated, knowledge.published, assistant.config_updated, notification.sent, integration.failed.

Запись включает стабильный UUID, tenant, вид/объект, необязательный диалог, UTC-время и correlationId. Событие и один gateway6.event в существующей очереди создаются вместе, повтор источника дедуплицируется. Worker отмечает обработку один раз, сеть при этом не вызывается. Status показывает состояние очереди, попытки и время обработки отдельно от ошибки вызова. queued — не доставлено; external_unavailable — внешний канал не отправлял. message.sent соответствует свидетельству принятия/подтверждения по правилам конкретного транспорта, а не простому сохранению тестового текста; in-app уведомление не внешнее подтверждение. После unknown автоматическая повторная внешняя отправка запрещена. См. [события и точки записи](STAGE6_EVENTS_COMMS.md) и [worker](COMMUNICATIONS_WORKER.md).

## Запустить только в изолированной синтетике

1. Чистая отдельная PostgreSQL и отдельный Redis. Проверить назначение базы, владельца и срок жизни тестового Neon; не использовать старую/рабочую базу или кеш. Python 3.12 и requirements.txt. Миграционная роль запускает python manage.py migrate --noinput; приложение и worker используют отдельные non-owner роли без SUPERUSER/BYPASSRLS. Выполнить python manage.py check_runtime_db из реального runtime-подключения, включить REQUIRE_RESTRICTED_RUNTIME_DB=1. См. [защиту runtime](STAGE2_RUNTIME_GUARDS.md); SQLite итоговый запуск не подтверждает.
2. Только в тесте включить GATEWAY6_SYNTHETIC_ENABLED=1 и STAGE6_SYNTHETIC_ONLY=1. COMMUNICATIONS_OUTBOUND_ENABLED=0 и ALLOW_OUTBOUND_EMAIL=0; провайдерские значения не задавать. Уникальный пароль и TOTP исключительно зарезервированной синтетической записи передавать приватным окружением; имена переменных см. в seed_gateway_fixture.py. Не писать секреты в команду, чат, манифест или репозиторий.
3. Из backend создать новый приватный манифест. Пример для loopback; подставьте свои локальные приватные пути и запущенный адрес:

   ~~~sh
   python manage.py seed_gateway_fixture --manifest /private/stage6/manifest.json
   python scripts/verify-gateway6.py --api http://127.0.0.1:8000/api/v1 --manifest /private/stage6/manifest.json --case local --report /private/stage6/report.json
   ~~~

   Другие допустимые значения --case: published (только явно разрешённый в скрипте изолированный HTTPS API) и reserve (запасной независимый поток, не повтор неизвестной записи). У каждого case отдельный грант. Манифест содержит ID, не пароли, MFA, bearer или рабочие данные. Адаптер проходит обычный вход с MFA, создаёт настоящий Inbox-диалог через consentId и вызывает те же HTTP-операции. Не направлять его на main/production.
4. Frontend: Node 24, pnpm 10.33.0 (закреплён в package.json). pnpm install --frozen-lockfile; pnpm typecheck; pnpm build; pnpm --filter @all/web start. Нужен Django-режим и API той же синтетической пары, без mock/demo auth. Перейти в /app/assistant/gateway после обычной MFA. Для pnpm --filter @all/web e2e stage6-gateway.spec.ts задать E2E_MODE=django, E2E_S6_BROWSER=1, E2E_URL и совпадающий E2E_S6_ALLOWED_ORIGIN; см. apps/web/e2e/stage6-gateway.spec.ts во frontend. Браузер проверяет статус, отсутствие кнопок записи и журнал; бизнес-записи проверяет HTTP-адаптер.
5. Контролируемая локальная обработка очереди: python manage.py run_communications_worker --once из отдельно настроенной worker-роли. На бесплатном Render отсутствие постоянного worker отмечать явно. Локальная обработка или успешная постановка не доказывают своевременную доставку на стенде.

## Отключение, выпуск и передача

Сначала отключить tenant opt-in или глобальный флаг и подтвердить отказ нового вызова и повтора. Отозвать тестовое согласие/сессию, если область или срок закончились, остановить только тестовый адаптер; не выключать существующий worker коммуникаций ради gateway. Сохранить журнал и бизнес-записи, не повторять неизвестные внешние доставки. Сохранённый режим в кабинете не означает подключённого провайдера.

Для выпуска сверить всю цепочку SHA парных draft PR, CI обеих репозиториев и совместный CI. Отдельно подтвердить состояние изолированных Render/Neon, без вывода о production. Резервную копию синтетической PostgreSQL восстановить в другую пустую базу совместимой версией инструментов pg_dump/pg_restore; сверить миграции, FORCE RLS, минимальные роли, контрольные счётчики и отсутствие живых данных. Дамп, манифест и секреты не публиковать. Для main и production нужны отдельная проверка цепочки, свежая рабочая резервная копия, план отката и решение владельца.

Перед будущим подключением согласовать поставщика/расходы, разрешённые данные и сроки хранения, серверную сервисную идентичность и отзыв, адресатов/транспорт и контроль повторов. См. [общую границу](GATEWAY_BOUNDARY_STAGE6.md), [аудит контрактов](STAGE6_CONTRACT_AUDIT.md), [реализацию](../core/gateway6/gateway.py), [HTTP-схему](../core/gateway6/views.py). Приёмка этапа 6 не принимает автоматически этапы 2–5, живой AI или отдельно запланированный демосервис §23.

Для независимого сравнения с кабинетом добавьте к адаптеру `--receipt <новый закрытый файл>` и передайте его `correlationId` как `E2E_S6_EXPECT_TIMELINE` в Playwright: так `conversation.ended` сравнится с этим запуском, не со старым. Служебный файл, идентификаторы, логин и cookie не публикуют.
