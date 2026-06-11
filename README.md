# AI Voice — Backend

REST API для iOS-приложения генерации и обработки голоса (TTS, Voice Changer, Dubbing,
поблочный редактор, pronunciation dictionary, кредиты/подписки).
Спецификация: [docs/ai_voice_backend_spec.md](docs/ai_voice_backend_spec.md),
OpenAPI-контракт: [docs/ai_voice_openapi.yaml](docs/ai_voice_openapi.yaml).

## Стек

FastAPI + SQLAlchemy 2 (async) + Pydantic v2. БД — SQLite в dev (PostgreSQL через
`DATABASE_URL`), хранилище файлов — локальная папка с HMAC-signed URLs (контракт
повторяет S3 presigned), очередь — in-process asyncio worker'ы.

## Запуск

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
copy .env.example .env
uvicorn app.main:app --reload
```

Swagger UI: http://localhost:8000/docs. Все маршруты — под префиксом `/v1`.
Таблицы создаются на старте, каталог голосов сидится автоматически.

## Dev-режим (по умолчанию)

Внешние сервисы замоканы, всё работает end-to-end без ключей:

- **AI-провайдер** — `MockProvider` генерирует настоящие проигрываемые WAV
  (тон зависит от голоса/pitch, длительность = `chars/15` — совпадает с оценкой кредитов).
  Реальный провайдер подключается реализацией того же интерфейса в `app/services/provider.py`.
- **Авторизация** — основной путь: `POST /v1/auth/register` с client-generated UUID
  (`{"user_id": "<uuid>"}`), идемпотентно. Email-вход — опциональный.
- **Adapty webhook** — `POST /v1/webhooks/adapty`; без `ADAPTY_WEBHOOK_SECRET` подпись
  не проверяется. Пользователь находится по `customer_user_id` (= user_id регистрации).
- **Админ** — `POST /v1/admin/users/credits` с заголовком `X-Admin-Api-Key`
  (dev-ключ: `dev-admin-key-change-me`).
- **Storage** — файлы в `./storage`, signed URLs указывают на
  `PUT /v1/uploads/{id}` и `GET /v1/files/{id}` (аналог presigned S3).
- **mp3-экспорт** — требует ffmpeg в PATH; без него доступен исходный формат (wav).

## Быстрый смоук через curl

```bash
# регистрация по user_id (основной путь)
curl -s -X POST localhost:8000/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"user_id":"7c9e6679-7425-40de-944b-e07fc1f90ae7"}'
# -> access_token

TOKEN=...

# голоса
curl -s localhost:8000/v1/voices -H "Authorization: Bearer $TOKEN"

# TTS quick create
curl -s -X POST localhost:8000/v1/tts/generate \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text":"Welcome to the show","voice_id":"<voice_id>"}'
# -> { project_id, job: { id } }

# polling
curl -s localhost:8000/v1/jobs/<job_id> -H "Authorization: Bearer $TOKEN"
# completed -> output_asset.download_url (играбельный wav)
```

## Структура

```
app/
  main.py            # сборка приложения, lifespan (таблицы, seed, worker'ы, cleanup)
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
    provider.py      # абстракция AI-провайдера + MockProvider
    credits.py       # экономика кредитов (1 кредит = 1 сек аудио), ledger
    storage.py       # локальный storage + signed URLs (S3-совместимый контракт)
    audio.py         # WAV-генерация/склейка, ffprobe/ffmpeg
    pronunciation.py # применение правил произношения перед генерацией
    ratelimit.py     # rolling 24h лимиты + брутфорс-защита (in-memory, в prod -> Redis)
    apple.py         # Sign in with Apple + верификация покупок (dev-мок)
tests/
  test_smoke.py      # e2e-смоук основных флоу поверх ASGI
```

## Продакшен-чеклист (что заменить)

- `DATABASE_URL` -> PostgreSQL, миграции — Alembic (сейчас `create_all` на старте).
- `app/services/storage.py` -> S3 (контракт presigned URL уже совпадает).
- `app/services/ratelimit.py` + очередь jobs -> Redis (worker'ы — отдельные процессы).
- `app/services/provider.py` -> реальный AI-провайдер (ключи только в env бэкенда).
- `ADAPTY_WEBHOOK_SECRET` — включить проверку подписи webhook.
- `ADMIN_API_KEY` — заменить dev-ключ, хранить только в admin-инструментах.
- `JWT_PRIVATE_KEY`/`JWT_PUBLIC_KEY` (RS256) вместо dev HS256.
