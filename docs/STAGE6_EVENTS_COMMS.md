# Этап 6: коммуникации и события шлюза без AI

Шлюз вызывает зарегистрированные операции через `POST /api/v1/ai-gateway/invoke/`. Передавайте ID активной gateway-сессии, имя операции, аргументы по схеме и отдельный `idempotencyKey` у всех восьми изменений. Текущая роль, выбранная компания, тариф, режим, MFA и согласие проверяются перед записью и повтором. История фоновой обработки и сами процедуры не являются доказательством подключения AI, SIP или провайдеров.

## Контракты

| Операция | Вход | Выход и побочный эффект |
|---|---|---|
| transfer_to_operator | Необязательный ID активного сотрудника; по умолчанию текущий | Состояние диалога и назначение. Использует inbox.change_conversation, отменяет старые автоматические черновики; не захватывает диалог другого оператора и не переводит реальный звонок. |
| request_callback | Только текущий диалог | Одно внутреннее задание на обратный звонок (существующий phone.callback_for при наличии привязанного звонка, иначе CRM lead с типом callback). Нужен связанный разрешённый контакт, если нет phone callback. Не звонит, не пишет клиенту. |
| save_message | body до 4 000 символов | ID локального синтетического внутреннего артефакта Inbox; не в истории виджета, нет задачи отправки и события message.sent. |
| save_call | Направление, длительность 0–14 400 секунд | Устойчивый ID синтетического артефакта в существующем диалоге. Не создаёт Call, SIP, запись, счётчик минут или выручку. |
| save_transcript | ID локального тестового сообщения, переданный текст до 8 000 символов | Записывает текст только к синтетическому артефакту текущего диалога; STT отсутствует. |
| save_summary | Переданный текст до 3 000 символов, при необходимости ID синтетического артефакта звонка | Сохраняет текст в текущем диалоге или его синтетическом артефакте. Не генерирует текст и не правит записи провайдера. |
| send_notification | in_app или запрошенный внешний канал | in_app ставит существующую уведомительную задачу только для текущего сотрудника, с повторной проверкой членства и предпочтений воркером; `queued` не означает `sent`. Внешний канал отвечает `external_unavailable` без постановки, при всех ответах `externalDelivery=false`. |
| finish_conversation | Только текущий диалог | Закрывает штатной операцией Inbox, не закрывает назначенный другому сотруднику диалог. Не меняет статус звонка и не отправляет сообщение. |

Не меняйте эксплуатационный режим шлюза ради принятия синтетических артефактов. При реальном отключении синтетического флага доступ перекрывается на gateway; сохранённые человеческие доменные события остаются внутренними и не запускают AI. Внешние исходящие Stage 4 продолжают жить по существующим правилам провайдера и отдельным настройкам; этот этап не включает их.

## Все 21 имя §32.4

| Имя | Точка записи | Что означает |
|---|---|---|
| call.started | scoped Call creation, notification_events subscriber | Принятый записью доменный lifecycle, включая тестовый Stage 4 ingress; не synthetic metadata operation `save_call`. |
| call.answered | Call.connected_at впервые записан | Сохранённое состояние шлюза телефонии, не вычисленное число. |
| call.ended | Call terminal state, legacy lease sweep or human timeout recovery | Сохранённый конечный lifecycle; без сетевой проверки этого этапа. |
| call.missed | Established missed classification or expired never-connected lease | Не считает просто любой ошибочный дозвон; проверяет сохранённое состояние. |
| call.transferred | Human phone applied transferred event / legacy transfer answered result | Только завершённый перевод, не запрос перевода. |
| message.received | Domain inbound Message persisted | Цепочка по текущему Conversation. |
| message.sent | Existing DeliveryJob transition with real evidence to accepted or delivered | Provider acceptance is not recipient receipt. Widget emits only after visitor acknowledgment; local synthetic save is not sent. |
| conversation.started | New scoped Conversation persisted | Включает нормализованный новый Stage 4 диалог и подготовленный дедуплицируемый тестовый диалог. |
| conversation.ended | InboxAction close after state saved | Нормальное закрытие/finish_conversation. |
| conversation.handover | InboxAction take, transfer or assign | Действительное назначение; no-op не меняет ACL и не создаёт новое событие. |
| lead.created | LeadEvent action created | Существующий CRM domain event; service callback gets origin correlation when attached. |
| lead.updated | LeadEvent field/status/comment/file | Записанное изменение либо добавление истории, не попытка. |
| booking.created | Calendar trace created | Действительная транзакционная запись через бизнес-календарь. |
| booking.cancelled | Calendar trace cancelled | Отмена; не взаимозаменяема с отсутствием свободного слота. |
| booking.rescheduled | Calendar trace moved | Успешный перенос. |
| slot.released | Calendar move/cancel from occupying status; ClinicEvent when ticket becomes available | Уход со старого слота или повторная доступность клинического талона, не подтверждение отправки уведомления. |
| knowledge.updated | Audit of actual kb.* domain updates | Только непрозрачный ID; не публикует черновик. |
| knowledge.published | services.publish after new published Questionnaire persisted | Включая восстановление старого снимка новой версией. |
| assistant.config_updated | AssistantConfigurationVersion persisted; existing assistant update audit | Новая запись конфигурации, а не доказательство работы AI. |
| notification.sent | Durable in-app Notification creation | Не означает подтверждённую доставку по сети. Fanout переносит UUID цепочки; внешний неподтверждённый канал не даёт этого события. |
| integration.failed | Integration error/degraded; adverse execution journal of connector; provider reply job unknown/dead | Только контролируемая категория ошибки/неопределённости. Тело запроса и данные провайдера не попадают в event. |

## Повторы и диагностика

`GatewayEvent` хранит версию 1, tenant, ID объекта/диалога, UTC timestamp, ID цепочки. ID события детерминирован от tenant, вида и SHA-256 стойкого source key. Каждое событие добавляет одну `gateway6.event` в имеющуюся DeliveryJob очередь в той же транзакции. Свой обработчик отмечает `processed_at` один раз и не вызывает сеть. Worker поддерживает обычный бизнес-приоритет и выделяет слот старым внутренним событиям каждые пять итераций; ограничение жизнеспособности опубликованного процесса всё равно нужно подтвердить. При неясной провайдерной отправке существующая работа остаётся `unknown`, её нельзя переотправить автоматически, внутреннее событие ошибки ничего не отправляет. Повтор подтверждённой операции воспроизводит прежний результат по отдельному ключу вызова шлюза.

Журнал gateway отделяет отклонённый вызов/ошибку от успешно записанного источника: отказ не притворяется business event. Проекция `latest_events` ограничена 50 и показывает очередь/попытки/код без текста сообщений, actor credentials, provider payload, токенов, номеров и исходных ключей. Старые таблицы и история не переписываются. События пишутся на перечисленных штатных транзакционных путях; прямой SQL, произвольный исторический импорт и сигналы без связанного tenant context не считаются поддержанным способом записи событий.

Проверки: `python manage.py test core.gateway6.test_comms_events core.test_communications_delivery core.test_communications_phone core.test_telephony_rls`. Локальная доставка события не равна опубликованному worker SLA или доказательству внешней интеграции.

Локальная проверка с отдельным PostgreSQL LOGIN `comms_runtime` (`current_user=session_user`, no SUPERUSER/BYPASSRLS, FORCE RLS на 89 таблицах) через обычные auth/scoped gateway API views подтвердила все восемь контрактов, повтор сообщения с тем же ключом, межтенантный отказ 404 и изолированную очередь: 18 обработано, 0 ошибок. Для этой проверки использовался синтетический bearer fixture, не реальный аккаунт. События доступны аудитору выбранной компании в `GET /api/v1/ai-gateway/status/`, отдельно от отказов журнала вызовов. У начавшегося раньше диалога общий conversationId связывает исходное событие и последующую gateway-сессию; корреляция самой сессии переносится через штатную цепочку уведомлений.
