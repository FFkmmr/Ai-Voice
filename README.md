# AI Voice — Backend

REST API для iOS-приложения генерации и обработки голоса (TTS, Voice Changer, Dubbing,
поблочный редактор, pronunciation dictionary, кредиты/подписки).
Спецификация: [docs/ai_voice_backend_spec.md](docs/ai_voice_backend_spec.md),
OpenAPI-контракт: [docs/ai_voice_openapi.yaml](docs/ai_voice_openapi.yaml).

## Стек

FastAPI + SQLAlchemy 2 (async) + Pydantic v2 + Alembic + Redis.
БД — SQLite в dev, PostgreSQL в prod; хранилище файлов — локальная папка (контракт
повторяет S3 presigned); очередь и rate limiting — in-memory в dev, Redis в prod.

## Запуск

### Docker (рекомендуется)

Одна команда поднимает API + PostgreSQL + Redis с volume-персистентностью:

```bash
cp .env.example .env   # заполни POSTGRES_PASSWORD, SECRET_KEY, ADMIN_API_KEY
docker compose up --build
```

Swagger UI: http://localhost:8000/docs

При ребилде (`docker compose up --build`) данные в БД и storage не теряются —
они в именованных Docker volumes (`postgres_data`, `storage_data`, `redis_data`).

### Локально (dev без Docker)

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

Таблицы создаются на старте. Для миграций: `alembic upgrade head`.

## AI-провайдер: fal.ai

`FAL_API_KEY` задан в `.env` → реальный провайдер [fal.ai](https://fal.ai) (queue API:
submit → poll → fetch). Ключ убран → `MockProvider` (играбельные WAV-тоны, без сети).

| Фича | Модель (env) | Статус |
|---|---|---|
| TTS | `FAL_SPEECH_MODEL` = `fal-ai/minimax/speech-02-turbo` | работает (mp3, duration от модели) |
| Voice Changer | `FAL_VC_MODEL` = `fal-ai/elevenlabs/voice-changer` | работает (speech-to-speech, голос из ElevenLabs каталога) |
| Dubbing | `FAL_DUBBING_MODEL` = `fal-ai/elevenlabs/dubbing` | работает; аудио и видео, auto-detect исходного языка, голоса сохраняются (voice_id игнорируется) |
| Translation | `FAL_TEXT_MODEL` = `openrouter/router` + `FAL_TRANSLATE_LLM` = `google/gemini-2.5-flash` | работает; LLM-перевод с автоопределением языка |
| Music | `FAL_MUSIC_MODEL` = `fal-ai/minimax-music` | зарезервирована, эндпоинтов пока нет |

`provider_voice_id` голосов в сиде — реальные voice ids minimax (`Calm_Woman`,
`Casual_Guy`, ...). Если БД сидилась старой версией — удалите её или обновите
`voices.provider_voice_id`, иначе minimax не примет голос.

## Dev-режим

Без `FAL_API_KEY` все внешние сервисы замоканы, всё работает end-to-end:

- **AI-провайдер** — `MockProvider` генерирует настоящие проигрываемые WAV.
- **Авторизация** — основной путь: `POST /v1/auth/register` с client-generated UUID
  (`{"user_id": "<uuid>"}`), идемпотентно. Email-вход — опциональный.
- **Adapty webhook** — `POST /v1/webhooks/adapty`; без `ADAPTY_WEBHOOK_SECRET` подпись
  не проверяется. Пользователь находится по `customer_user_id` (= user_id регистрации).
- **Админ** — `POST /v1/admin/users/credits` с заголовком `X-Admin-Api-Key`.

## Broad CRM Admin API

`app/routers/crm_admin.py`, префикс `/v1/admin`, заголовок `X-Admin-Key` (принимается и
`X-Admin-Api-Key`), секрет — `ADMIN_API_KEY`; пустой секрет = 401 на всё. Ошибки — `{"detail": ...}`.

| Группа | Эндпоинты |
|---|---|
| Пользователи | `GET /users`, `GET /users/{id}`, `GET /users/{id}/payments`, `GET /users/{id}/requests`, `GET /stats`, `POST /users/{id}/tokens`, `POST /users/{id}/subscription` |
| Экономика | `GET /capabilities`, `GET/POST /products`, `PATCH/DELETE /products/{id}`, `GET /pricing`, `PATCH /pricing/{tariff_id}`, `GET /settings`, `PATCH /settings/{setting_id}` |
| Расходы | `GET /costs/daily?date_from&date_to` |
| Креденшлы | `GET /credentials`, `PATCH /credentials/{id}` (`fal.api_key`, `adapty.webhook_secret`, `cloudpayments.api_token`; запись требует `CREDENTIALS_ENCRYPTION_KEY`) |

- Каталог продуктов = продукты из конфига + таблица `crm_products`; он же используется при
  начислении по вебхуку Adapty (`POST /v1/webhooks/adapty`, он же `POST /v1/billing/adapty/webhook`).
- Тарифы (кредитов за секунду аудио: `tts`, `voice_change`, `dubbing`) и настройки — оверрайды в
  `crm_overrides`, читаются из БД при каждом запросе.
- Каждый принятый fal.ai запрос пишется в `provider_usage` (модель, единицы, USD). Цены — только в
  `app/services/provider_costs.py` (`FAL_PRICES`). Вызовы, исход которых воркер не увидел
  (таймаут, рестарт), досчитывает фоновая сверка по статусу очереди fal.
- Старые `POST /v1/admin/users/credits` и `/users/subscription` работают как раньше.
- **Storage** — файлы в `./storage` (или volume в Docker), signed URLs указывают на
  `PUT /v1/uploads/{id}` и `GET /v1/files/{id}` (аналог presigned S3).
- **mp3-экспорт** — требует ffmpeg в PATH; без него доступен исходный формат (wav).

## Оплата картой: CloudPayments через агрегатор BroadApps

Как в Chat Bot: бэкенд сам CloudPayments не вызывает и подпись не проверяет — всё идёт через
`CLOUDPAYMENTS_API_BASE` (`https://pay.broadapps.dev/api/v1`). Код — `app/services/cloudpayments.py`,
`app/routers/cloudpayments.py`.

| Эндпоинт | Что делает |
|---|---|
| `POST /v1/billing/cloudpayments/checkout` (Bearer) | `{"productId","customerEmail"?}` → `POST /payments/link` (multipart `app_id`, `product_id`, `user_id` = наш user id, `customer_email`) → `{"paymentId","paymentUrl","status","expiresAt"}`; 422 `unknown_product`, 503 `cloudpayments_checkout_not_configured` |
| `GET /v1/billing/cloudpayments/payments/{paymentId}` (Bearer) | журнал, затем `GET /users/{uid}/payments`; оплаченный, но не начисленный платёж начисляется сразу |
| `POST /v1/billing/cloudpayments/cancel` (Bearer) | `GET /users/{uid}/subscriptions` → `POST /subscriptions/{id}/cancel`; RU-подписка → `grace_period` (доступ до конца периода) |
| `POST /v1/billing/cloudpayments/webhook` (публичный) | только триггер: `Status=Completed` + `OperationType=Payment`, пользователь `AccountId` → `Data.user_id`; проверка `GET /users/{uid}/payments` своим токеном, окно 72 ч, `{"code":0}`; 500 без токена / при сбое агрегатора или БД |

- Начисление: журнал `processed_transactions` (`cp-txn:{payment_id}`, `store=cloudpayments`), сумма и
  валюта платежа — `price_local`/`currency` (RUB); `price_usd` пуст, USD-выручка CRM не меняется.
  Кредиты: каталог (тип и кредиты продукта), иначе `CLOUDPAYMENTS_PRODUCT_TOKENS`, иначе для подписки
  `CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT`. Подписка: план до now + интервал из кода
  (day/week/month/year, иначе 30 дней); более длинная активная подписка не сокращается.
- CRM: креденшл `cloudpayments.api_token` («API KEY CloudPayments») и настройка
  `cloudpayments.app_id` («UUID CloudPayments») поверх `CLOUDPAYMENTS_API_TOKEN`/`CLOUDPAYMENTS_APP_ID`,
  читаются из БД на каждом вызове. Callback URL для BroadApps:
  `https://corvexaapp.shop/v1/billing/cloudpayments/webhook`.
- Переменные `CLOUDPAYMENTS_*` необязательны (см. `.env.example`); пусто = канал выключен.

## Тесты

```bash
pytest tests/             # все тесты вместе
pytest tests/test_api.py  # 123 теста по OpenAPI-спецификации
pytest tests/test_smoke.py # 15 e2e-тестов основных флоу
pytest tests/test_crm_admin.py # контракт Broad CRM (схемы CRM — tests/contract/crm_schemas)
pytest tests/test_cloudpayments.py # оплата картой через BroadApps (агрегатор замокан)
```

Тесты используют SQLite in-memory в `%TEMP%` — Redis и PostgreSQL не нужны.

## Структура

```
app/
  main.py            # сборка приложения, lifespan (миграции, seed, worker'ы, cleanup)
  config.py          # настройки (pydantic-settings, .env)
  models.py          # SQLAlchemy-модели (User, Project, Block, Variant, Job, Asset, Ledger...)
  schemas.py         # Pydantic-схемы запросов/ответов
  presenters.py      # ORM -> API-ответы (job/block/project), курсорная пагинация
  deps.py            # auth-зависимость, ownership-проверки
  errors.py          # единый формат ошибок { error: { code, message, details } }
  security.py        # JWT (RS256/HS256), bcrypt, refresh-ротация, HMAC signed URLs
  seed.py            # сид каталога голосов
  cleanup.py         # retention: preview 24h, soft-deleted проекты 7d
  routers/           # эндпоинты по доменам (auth, projects, blocks, tts, media, billing...)
  services/
    jobs.py          # job pipeline: hold кредитов -> queue -> провайдер -> asset -> debit
                     # queue: asyncio.Queue в dev, Redis list (LPUSH/BRPOP) в prod
    provider.py      # абстракция AI-провайдера + MockProvider
    credits.py       # экономика кредитов (1 кредит = 1 сек аудио), ledger
    storage.py       # локальный storage + signed URLs (S3-совместимый контракт)
    audio.py         # WAV-генерация/склейка, ffprobe/ffmpeg
    pronunciation.py # применение правил произношения перед генерацией
    ratelimit.py     # rolling 24h лимиты + брутфорс (in-memory в dev, Redis sorted sets в prod)
alembic/             # async-миграции (alembic upgrade head)
tests/
  conftest.py        # изоляция модулей между test-файлами
  test_api.py        # 123 теста по OpenAPI-спецификации
  test_smoke.py      # 15 e2e-тестов основных флоу
```

## Продакшен-чеклист

Осталось:
- **`app/services/storage.py`** — опционально заменить локальный storage на S3/R2
  (нужно только если несколько серверов или хочешь CDN). Контракт presigned URL уже совпадает.
- **`ADAPTY_WEBHOOK_SECRET`** — включить проверку подписи когда iOS-команда настроит Adapty.
