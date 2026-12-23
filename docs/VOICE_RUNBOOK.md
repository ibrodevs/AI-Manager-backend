# Голосовой контур: установка, подключение и первый звонок

Единая инструкция для локального стенда и сервера. Результаты проверок — в [VOICE_STAGE_REPORT.md](VOICE_STAGE_REPORT.md).

## Как идёт звонок

```text
SIP-оператор ─► Asterisk ─► livekit-sip ─► комната LiveKit ◄─► голосовой воркер
                (PJSIP)                                         │  ▲
                                   STT / TTS (ElevenLabs) ◄─────┘  │ подписанный HTTP
                                                                   ▼
                              Django: допуск, анкета, AI, заявки, перевод, записи ─► PostgreSQL, S3
```

- **Asterisk** — граница с оператором: регистрация или доступ по адресам, номер транка, запасной номер. Другого маршрута, кроме «оператор ↔ LiveKit», в нём нет.
- **livekit-sip** переводит звонок в комнату LiveKit. До решения Django вызывающий слышит гудки: отказ не поднимает трубку и ничего не стоит.
- **Воркер** (`voice_gateway/`) слушает, говорит, переводит и пишет разговор. Бизнес-решений не принимает.
- **Django** определяет компанию по номеру и транку, ведёт диалог, создаёт заявки. Каждый запрос воркера подписан HMAC, действия в звонке дополнительно требуют токен этого звонка.

Asterisk нужен, потому что `livekit-sip` не умеет регистрироваться у оператора по логину.

## 1. Локальный стенд без ключей

Два варианта. В обоих речь тестовая: тон вместо фразы (`voice_gateway/test_phrases.json`). Так проверяется весь путь звука, но не качество распознавания и голоса.

### Docker

```bash
umask 077; scripts/generate-env.sh > .env.docker
# для проверки без платных ключей:
sed -i.bak -e 's/^VOICE_STT_PROVIDER=.*/VOICE_STT_PROVIDER=test/' -e 's/^VOICE_TTS_PROVIDER=.*/VOICE_TTS_PROVIDER=test/' \
  -e 's/^VOICE_VAD=.*/VOICE_VAD=energy/' -e 's/^AI_PRIMARY_PROVIDER=.*/AI_PRIMARY_PROVIDER=offline_test/' \
  -e 's/^AI_OFFLINE_TEST_MODE=.*/AI_OFFLINE_TEST_MODE=1/' .env.docker
docker compose --env-file .env.docker up --build -d            # кабинет и API, без голоса
docker compose --env-file .env.docker exec api python manage.py voice_service_key --add gateway-1
docker compose --env-file .env.docker --profile voice up --build -d
docker compose --env-file .env.docker exec voice-worker python -m voice_gateway.doctor
```

Без профиля `voice` и без ключей провайдеров CRM и кабинет работают полностью.

### Без Docker (macOS, Linux)

```bash
brew install postgresql@16 redis livekit pjproject seaweedfs go pkgconf opus opusfile libsoxr ffmpeg
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-voice.txt
scripts/build-livekit-sip.sh          # около 1,5 ГБ временного места
scripts/voice-local.sh up             # роли БД, хранилище, LiveKit, SIP, Django, Celery, воркер
scripts/voice-local.sh smoke          # настоящие SIP-звонки через pjsua, 12 сценариев
scripts/voice-local.sh down
```

`ASTERISK_BIN=/путь/к/asterisk scripts/voice-local.sh up` ставит перед LiveKit Asterisk с той же конфигурацией `deploy/voice/asterisk`, что и на сервере. Нужны модули PJSIP, `app_dial`, `app_stack`, `codec_alaw`, `codec_ulaw`.

Компьютер не должен засыпать во время прогона (`caffeinate -dims` на macOS), а на диске должно быть свободно больше 2 ГБ: SeaweedFS перестаёт принимать файлы раньше, чем диск заполнится.

## 2. Что нужно получить

| Что | У кого | Куда |
|---|---|---|
| Сервер: 4 ядра, 8 ГБ, от 80 ГБ диска, публичный IPv4, Docker с Compose ≥ 2.24 | хостинг, желательно рядом с Кыргызстаном | `PUBLIC_IP` |
| Три имени DNS (записи A на этот IP) | регистратор | `API_DOMAIN`, `LIVEKIT_DOMAIN`, `MEDIA_DOMAIN`, `ACME_EMAIL` |
| Адрес и порт SIP, сети, откуда приходят вызовы, диапазон RTP | оператор | `SIP_OPERATOR_ADDRESS`, `SIP_OPERATOR_MATCH` |
| Логин и пароль — только если оператор не работает по адресам | оператор | `SIP_OPERATOR_USERNAME`, `SIP_OPERATOR_PASSWORD`, `SIP_OPERATOR_DOMAIN` |
| Номер в том виде, в каком он приходит в вызове, число линий | оператор | команда `voice_number` |
| Разрешены ли исходящие вызовы (перевод на сотрудника) и с каким номером | оператор | `VOICE_OUTBOUND_NUMBER` |
| Ключ Anthropic | console.anthropic.com | `ANTHROPIC_API_KEY` |
| Ключ ElevenLabs и ID голоса; для кыргызского — отдельный голос | elevenlabs.io | `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, `ELEVENLABS_VOICE_ID_KY` |
| Ключ OpenAI и имя realtime-модели — только для сравнения архитектур | platform.openai.com | `OPENAI_API_KEY`, `OPENAI_REALTIME_MODEL` |

Все ключи лежат только в `.env.staging` на сервере (права `600`). Полный список переменных с пояснениями — [.env.docker.example](../.env.docker.example); CI проверяет, что Compose собирается именно с ним.

Модель `eleven_flash_v2_5` не говорит по-кыргызски. Поддержка кыргызского в потоковом распознавании ElevenLabs документацией прямо не подтверждена — это проверяется в E04.

## 3. Сервер

1. **DNS.** Три записи A на `PUBLIC_IP`. Дождитесь, пока `dig +short` вернёт адрес: иначе Caddy не получит сертификаты.
2. **Firewall** (у хостинга или в цепочке `DOCKER-USER`: обычный `ufw` порты Docker не закрывает).

   | Порт | Кому открыть |
   |---|---|
   | 80, 443 TCP и 443 UDP | всем |
   | 5060 UDP и TCP, 10000–10100 UDP | только адресам SIP-оператора |
   | 7881 TCP, 50000–50100 UDP | всем, если нужен тест из браузера |

   ```bash
   # пример: внешний интерфейс eth0, сеть оператора 198.51.100.0/24.
   # Без «-i eth0» правило закроет и внутренние вызовы между контейнерами.
   iptables -I DOCKER-USER -i eth0 -p udp -m multiport --dports 5060,10000:10100 ! -s 198.51.100.0/24 -j DROP
   iptables -I DOCKER-USER -i eth0 -p tcp --dport 5060 ! -s 198.51.100.0/24 -j DROP
   ```
3. **Конфигурация.**

   ```bash
   git clone <backend> && cd AI-Manager-backend
   umask 077; scripts/generate-env.sh > .env.staging && nano .env.staging
   alias dc='docker compose -f compose.yaml -f compose.staging.yaml --env-file .env.staging --profile voice'
   dc config --quiet && dc up --build -d
   dc exec api python manage.py voice_service_key --add gateway-1
   ```

   100 портов RTP у Asterisk — это до 25 одновременных разговоров (по два порта на плечо, два плеча на звонок). Для большего числа расширьте `PBX_RTP_START`/`PBX_RTP_END` и опубликованный диапазон.
4. **Администратор платформы.** `dc exec api python manage.py createsuperuser`, затем `enrol_mfa` для входа в `/admin/`.
5. **Frontend** (Vercel или свой): `DATA_SOURCE=django`, `DJANGO_API_URL=https://API_DOMAIN/api/v1`, `APP_URL`.

## 4. Подключение провайдеров

```bash
# в .env.staging: VOICE_STT_PROVIDER=elevenlabs, VOICE_TTS_PROVIDER=elevenlabs, VOICE_VAD=webrtc, ключи и голос
dc up -d voice-worker api worker
dc exec voice-worker python -m voice_gateway.doctor            # бесплатно: ключи, модель, LiveKit, SIP, Django
dc exec voice-worker python -m voice_gateway.doctor --speak    # одна короткая платная фраза туда и обратно
```

| Сервис | Проверка |
|---|---|
| API, БД, кеш | `curl https://API_DOMAIN/ready/` |
| Все компоненты одной строкой | `curl "https://API_DOMAIN/ready/?optional=1"` |
| Воркер | `dc exec voice-worker python -c "import urllib.request as u; print(u.urlopen('http://localhost:8090/ready').read().decode())"` (503 — принять звонок нельзя, в теле видно почему) |
| Метрики воркера | тот же адрес, путь `/metrics` |
| Регистрация у оператора | `dc exec asterisk asterisk -rx "pjsip show registrations"` |
| Адреса оператора и LiveKit | `dc exec asterisk asterisk -rx "pjsip show endpoints"` |
| Обмен SIP | `dc exec asterisk asterisk -rx "pjsip set logger on"`, затем `dc logs -f asterisk` |
| Роли БД и RLS | `DATABASE_BOOTSTRAP_URL=… scripts/check-db-roles.sh` |

В кабинете то же самое видно в разделе «Каналы и интеграции» → «Голосовая линия», с причинами на русском.

## 5. Первый звонок

1. Компания: `dc exec api python manage.py provision_company --email … --name …` (или уже существующая).
2. В `/admin/`: статус компании `active`, модерация `approved`, подписка оплачена, `lines_total` ≥ 1.
3. Владелец публикует анкету (не ниже 70%).
4. Номер, транк и телефон для переводов:

   ```bash
   dc exec api python manage.py voice_number --company-id UUID --e164 +996555123456 \
     --trunk "$VOICE_TRUNK_ID" --lines 1 --staff-name "Администратор" --staff-phone +996700111222
   ```

   Команда перечислит, что ещё мешает принимать звонки. Номер указывайте с кодом страны, даже если оператор
   присылает местный вид (`0555123456` или `555123456`): код добавит воркер (`VOICE_COUNTRY_CODE`, по умолчанию 996).
5. Владелец включает AI в кабинете. Сервер не даст включить, пока условия не выполнены.
6. Кабинет → «Ассистент» → «Как по телефону»: разговор с тем же воркером без оператора. Если он работает, а телефон нет, причина в SIP.
7. Звонок с мобильного. Вопрос о цене из анкеты, о цене, которой там нет, просьба записать, просьба соединить с человеком.
8. Проверьте карточку звонка: расшифровка, запись, резюме, задержки, одна заявка.

### Если звонок не проходит

| Что слышно | Где смотреть |
|---|---|
| «Номер не обслуживается», гудков нет | вызов не дошёл: `pjsip set logger on`, firewall, `SIP_OPERATOR_MATCH` |
| Занято сразу | Django отказал. Причина — `end_reason` звонка и лог воркера `refused reason=…`; `unknown_route` — номер или транк не совпадают с `voice_number` |
| Гудки и обрыв | воркер не отвечает: `/ready` воркера |
| Тишина после ответа | RTP: диапазон портов, `PUBLIC_IP`; TTS: `doctor --speak` |
| AI не слышит | STT: `doctor --speak`, строки `stt unavailable` в логе |
| Перевод сразу неудачен | исходящие у оператора, `VOICE_OUTBOUND_NUMBER`, `pjsip show endpoints` |

Один звонок прослеживается по `externalCallId` (`SCL_…`): он есть в логах воркера и LiveKit, в `Call.external_id` и `CallEvent.trace_id`. Номера в логах скрыты до последних трёх цифр.

## 6. Поведение при сбоях

| Сбой | Что происходит |
|---|---|
| STT или TTS не подключены | отказ до ответа (SIP 486): звонящий не слышит тишину, АТС может вызвать `PBX_FALLBACK_NUMBER` |
| Сотрудник забрал диалог в кабинете | звонящего переводят на сотрудника или оставляют заявку |
| STT или TTS | повтор, затем резервный провайдер (`VOICE_*_FALLBACK`), затем перевод на сотрудника или сохранённая заявка на перезвон |
| Модель не отвечает | `AI_FALLBACK_PROVIDER`, затем то же самое |
| Django недоступен | события ждут на диске воркера (том `voicedata`) и уходят по порядку; в звонке — честное «перезвоните» без обещаний |
| Хранилище недоступно | записи ждут на томе воркера до 7 дней |
| Воркер упал | другой процесс продолжает тот же звонок и ту же запись; если звонящий ушёл, звонок закрывается с причиной |
| Воркер останавливают | новые звонки не берёт, текущим даёт `VOICE_DRAIN_S` секунд (30) |
| Воркер исчез насовсем | линия освобождается через 180 секунд |

Одновременно работает один экземпляр воркера, до `VOICE_MAX_CALLS` звонков. Второму нужен другой `VOICE_INSTANCE_ID` и свой том; распределение по нагрузке между ними пока не реализовано.

## 7. Копии, обновление, откат, ключи

```bash
export DATABASE_BOOTSTRAP_URL=postgresql://allmanager_bootstrap:…@127.0.0.1:5432/allmanager   # через ssh-туннель или внутри db
scripts/backup-postgres.sh backups            # только bootstrap-роль: остальным RLS молча скрывает строки
scripts/verify-backup.sh backups/….dump       # восстановление в отдельную БД, сверка строк и RLS, удаление
```

Записи: том `seaweeddata` копируется отдельно (`dc stop seaweedfs`, архив тома, `dc start seaweedfs`). Копии храните на другой машине.

**Обновление:** копия и её проверка → `git pull` → `dc build` → `dc up -d migrate` → `dc up -d`. Миграция `0016` только добавляет столбцы и таблицу.
**Откат:** `git checkout <прежняя версия>` → `dc up --build -d`. Обратная миграция не нужна: прежний код новые столбцы не читает. До отката убедитесь, что `outbox.pending` на `/ready` воркера равен 0: прежняя версия не знает новых сообщений.

**Смена ключа воркера без простоя:** добавьте второй ключ в `VOICE_SERVICE_KEYS_JSON` (`{"gateway-1":"…","gateway-2":"…"}`), перезапустите `api`, выполните `voice_service_key --add gateway-2`, поставьте `VOICE_SERVICE_KEY_ID=gateway-2`, перезапустите воркер, затем `voice_service_key --revoke gateway-1`. Отзыв действует сразу.
**Ключи провайдеров:** замените в `.env.staging` и перезапустите `voice-worker` (ElevenLabs, OpenAI) или `api worker` (Anthropic).
**Ключи LiveKit:** перезапустите весь профиль `voice` и `api`; текущие звонки прервутся.

## 8. Измерения

У каждого ответа воркер измеряет: `sttMs`, `llmMs` (до первого готового предложения), `ttsFirstAudioMs`, `responseMs` (от последнего звука клиента до первого звука AI) и `bargeInStopMs`. Сводка p50/p95 — в `Call.metrics`, расход провайдеров — в `Call.metrics.usage`. Чего не измерили, того в данных нет. Стоимость не считается: цены провайдеров не заданы.

Пауза в конце фразы входит в `responseMs`: 500 мс после законченного предложения, 700 мс, если это неясно, 1300 мс после «мне бы на…» и посреди номера. Это самая большая управляемая часть задержки: `VOICE_ENDPOINT_SILENCE_MS`, `VOICE_ENDPOINT_UNSURE_MS`. Сравнить настройки на записях: `scripts/measure-vad.py`.

Сценарий E06: 20 звонков с мобильного по одному тексту, затем

```sql
SELECT percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY (meta#>>'{voice,timing,responseMs}')::int)
FROM core_message WHERE meta#>'{voice,timing,responseMs}' IS NOT NULL AND created_at > now() - interval '1 day';
```

Запрос выполняется ролью bootstrap. Цель ТЗ v2.4: p50 ≤ 700 мс, p95 ≤ 1200 мс, остановка речи ≤ 200 мс.
