# AI Voice — Backend Specification

Backend выступает как безопасная прокладка между iOS-клиентом и AI/audio provider API. Клиент никогда не общается с провайдером напрямую и не содержит provider API keys. Все тяжёлые операции (TTS, voice conversion, dubbing) — асинхронные, через job queue с polling статуса.

**Стек:** Node.js/NestJS (или Python/FastAPI), PostgreSQL, Redis + workers, S3-compatible storage.

**Зоны ответственности backend:** авторизация, хранение проектов, интеграция с AI-провайдером, upload/download orchestration, job queue и статусы, billing / credits, pronunciation rules, export asset management.

---

## 1. Сущности и их структура

### User

```
User {
  id: UUID                       // для device-регистрации = client-generated user_id
  email: string | null           // null для анонимных (device) пользователей
  auth_provider: "device" | "email"
  created_at: timestamp
}
```

**Логика:**
- Solo-user продукт: никаких team workspace, ролей и shared-сущностей нет.
- Основной путь — анонимная регистрация по `user_id`: клиент генерирует стабильный UUID
  при первом запуске, хранит в Keychain и регистрируется через `POST /auth/register`.
  `id` пользователя = этот `user_id`; он же передаётся в Adapty как `customer_user_id`.
- Один аккаунт = один auth_provider. Связывание device + email в v1 не делаем.
- Пароль (для email) хранится как bcrypt/argon2 hash, в API никогда не возвращается.
- Удаление аккаунта (`DELETE /me`) обязательно — требование App Store Review.

---

### Subscription

```
Subscription {
  id: UUID
  user_id: UUID (FK → User)
  plan: "free" | "plus" | "pro"
  status: "active" | "expired" | "grace_period" | "canceled"
  original_transaction_id: string | null   // Apple original transaction
  renew_at: timestamp | null
  created_at: timestamp
  updated_at: timestamp
}
```

**Логика:**
- Источник истины по подписке — Apple (через Adapty). Backend хранит снапшот.
- Обновление статуса: основной путь — webhook `POST /webhooks/adapty` (purchase / renewal /
  expiration / refund); дополнительный — прямая валидация `POST /billing/validate-ios-purchase`.
- `grace_period` — billing retry от Apple: доступ сохраняется, в клиенте показывается warning «payment failed».
- У каждого пользователя всегда есть ровно одна запись Subscription (на free создаётся при регистрации).

---

### CreditLedger

Журнал движения кредитов. Баланс пользователя = сумма всех записей.

```
CreditLedger {
  id: UUID
  user_id: UUID (FK → User)
  type: "grant" | "purchase" | "hold" | "debit" | "refund" | "expire"
  amount: int                  // положительный или отрицательный
  source: string               // "signup_bonus", "subscription_renewal", "credit_pack_600",
                               // "job:{render_job_id}", "admin_adjustment"
  render_job_id: UUID | null   // для hold/debit/refund — связь с job
  created_at: timestamp
}
```

**Логика:**
- **1 кредит = 1 секунда сгенерированного аудио** (округление вверх до секунды).
- Баланс никогда не мутируется как одно число — только append-only журнал (audit-требование для billing).
- Жизненный цикл при генерации:
  1. При создании job создаётся `hold` на **оценочную** стоимость (отрицательный amount).
  2. При успехе hold заменяется на `debit` по **фактической** длительности результата (разница возвращается).
  3. При ошибке job hold снимается записью `refund` на ту же сумму — пользователь не платит за failed jobs.
- `expire` — сгорание неиспользованных подписочных кредитов при ренью (кредиты из credit packs не сгорают).
- Записи не удаляются. Audit logging для всех billing-операций обязателен.

**Стоимость операций:**

| Операция | Стоимость | Оценка для hold |
|---|---|---|
| TTS generate / block render | длительность результата, сек | `ceil(chars / 15)` |
| TTS preview | бесплатно (лимит в день) | — |
| Voice Changer | длительность входного аудио, сек | по metadata входного файла |
| Dubbing | длительность входного × 2 | по metadata входного файла |
| Translation | бесплатно (rate limit) | — |
| Pronunciation preview | бесплатно (лимит в день) | — |
| Project render (сборка блоков) | бесплатно — склейка уже сгенерированного | — |
| Export / transcode | бесплатно | — |

**Планы:**

| План | Кредиты | Premium voices | Product ID |
|---|---|---|---|
| Free | 60 one-time при регистрации | нет | — |
| Plus | 1800 / мес | да | `com.aivoice.plus.monthly` |
| Pro | 7200 / мес | да | `com.aivoice.pro.monthly` |
| Credit pack S | +600 (не сгорают) | — | `com.aivoice.credits.600` |
| Credit pack L | +3000 (не сгорают) | — | `com.aivoice.credits.3000` |

---

### Voice

Каталог доступных голосов. Маппится на голоса AI-провайдера.

```
Voice {
  id: UUID
  provider_voice_id: string     // id у AI-провайдера, клиенту не отдаётся
  name: string                  // "Natalie", "Ken"
  language: string              // ISO 639-1: "en", "ru", ...
  locale: string                // "en-US", "en-GB"
  gender: "male" | "female" | "neutral"
  styles: string[]              // ["narration", "promo", "conversational"] — если поддерживает провайдер
  preview_url: string           // короткий sample, CDN
  is_premium: bool
  supported_features: string[]  // ["tts", "voice_changer", "dubbing"]
  is_active: bool
  sort_order: int
}
```

**Логика:**
- Каталог синкается с провайдером периодической задачей, клиент получает его через `GET /voices`.
- `is_premium` голоса доступны только на plus/pro — backend валидирует при создании job (`403 PREMIUM_VOICE_REQUIRED`).
- `styles` опциональны — зависят от провайдера; пустой массив = только дефолтный стиль.
- `provider_voice_id` наружу не отдаётся — клиент работает только с нашим `id`.
- Неактивный голос (`is_active = false`) скрыт из каталога, но старые проекты с ним продолжают воспроизводиться.

---

### Project

```
Project {
  id: UUID
  user_id: UUID (FK → User)
  type: "tts" | "voice_changer" | "dubbing"
  title: string
  status: "draft" | "processing" | "ready" | "failed"
  source_language: string | null
  target_language: string | null    // для dubbing / translation
  is_favorite: bool
  source_asset_id: UUID | null      // входной файл для voice_changer / dubbing
  output_asset_id: UUID | null      // итоговый собранный результат
  created_at: timestamp
  updated_at: timestamp
  deleted_at: timestamp | null      // soft delete
}
```

**Логика:**
- `status` — агрегатный: `processing` если есть хотя бы один активный job по проекту; `ready` когда есть актуальный output.
- Для `tts`-проектов контент живёт в блоках (см. ProjectBlock). Для `voice_changer` и `dubbing` — один блок не нужен, результат привязан к проекту напрямую через `output_asset_id`.
- Soft delete: `DELETE` ставит `deleted_at`, файлы в storage удаляются через 7 дней (защита от случайного удаления).
- `POST /projects/{id}/duplicate` копирует проект, блоки и ссылки на готовые ассеты — без перегенерации и без списания кредитов.

---

### ProjectBlock

Блок сценария TTS-проекта. Проект = упорядоченный набор блоков.

```
ProjectBlock {
  id: UUID
  project_id: UUID (FK → Project)
  order_index: int
  text: string
  voice_id: UUID (FK → Voice)
  style_id: string | null
  speed: float                  // 0.5 – 2.0, default 1.0
  pitch: int                    // -12 .. +12 полутонов, default 0
  pauses_json: JSON             // { "before_ms": 0, "after_ms": 300, "inline": [{ "position": 42, "duration_ms": 500 }] }
  active_variant_id: UUID | null (FK → BlockVariant)
  created_at: timestamp
  updated_at: timestamp
}
```

**Логика:**
- `order_index` — плотная нумерация с 0; порядок меняется через `POST /projects/{id}/blocks/reorder` одним запросом (не по одному PATCH).
- Изменение `text` / `voice_id` / настроек **не** запускает генерацию автоматически — блок помечается как stale (`is_stale: true` в API-ответе, вычисляется: настройки изменены после created_at активного варианта). Генерация — только явным `POST /blocks/{id}/rerender`.
- `pauses_json.inline` — паузы внутри текста по символьной позиции; `before_ms`/`after_ms` — паузы на стыках блоков, применяются при сборке проекта.
- Лимит: 2000 символов на блок, 50 блоков на проект.

---

### BlockVariant

Сгенерированная версия блока. Один блок может иметь несколько вариантов (A/B compare).

```
BlockVariant {
  id: UUID
  block_id: UUID (FK → ProjectBlock)
  status: "pending" | "ready" | "failed"
  provider_job_id: string | null
  output_asset_id: UUID | null (FK → Asset)
  settings_json: JSON           // снапшот { text, voice_id, style_id, speed, pitch, pauses } на момент генерации
  created_at: timestamp
}
```

**Логика:**
- `settings_json` — иммутабельный снапшот: даже если блок потом отредактировали, вариант хранит то, из чего был сгенерирован.
- `POST /blocks/{id}/rerender` создаёт вариант и **автоматически делает его активным** после успешной генерации (основной флоу «поправил текст → пересобрал»).
- `POST /blocks/{id}/variants` создаёт вариант **без** автоактивации — для сценария Compare Variants; финальный выбирается через `POST /blocks/{id}/select-variant`.
- Храним максимум 5 последних вариантов на блок; старые неактивные удаляются вместе с ассетами.

---

### PronunciationRule

```
PronunciationRule {
  id: UUID
  user_id: UUID (FK → User)
  project_id: UUID | null       // null = глобальное правило пользователя
  term: string                  // слово или фраза: "GitHub", "Dr.", "2025"
  pronunciation: string         // как читать: "Гитхаб", "Doctor"
  rule_type: "word" | "brand" | "acronym" | "number" | "date" | "currency"
  locale: string                // правило применяется только для этой локали голоса
  created_at: timestamp
  updated_at: timestamp
}
```

**Логика:**
- Scope: `project_id = null` → глобальное; иначе действует только внутри проекта. **Project-правило перекрывает глобальное** при совпадении `term + locale`.
- Применение — на backend перед отправкой текста провайдеру: текст блока проходит подстановку правил (case-insensitive по `term`, целые слова). Клиент правила к тексту не применяет.
- `rule_type` для `number` / `date` / `currency` задаёт формат чтения класса значений (например, «читать даты как DD month YYYY»), `term` в этом случае — паттерн/пример.
- Дубликат `term + locale + scope` → `409`.
- Лимит: 500 глобальных правил на пользователя, 200 на проект.
- Shared/team dictionaries — вне scope, не проектируем.

---

### RenderJob

Единица асинхронной работы. Всё долгое — через RenderJob.

```
RenderJob {
  id: UUID
  user_id: UUID (FK → User)
  project_id: UUID | null
  block_id: UUID | null
  variant_id: UUID | null
  provider_job_id: string | null
  job_type: "tts" | "tts_preview" | "voice_change" | "dubbing" | "block_render"
            | "project_render" | "export" | "pronunciation_preview"
  status: "queued" | "processing" | "completed" | "failed"
  progress: int | null          // 0–100, если провайдер отдаёт; иначе null
  error_code: string | null     // машиночитаемый: "PROVIDER_TIMEOUT", "UNSUPPORTED_FORMAT", ...
  error_message: string | null  // человекочитаемый, безопасный для показа в UI
  output_asset_id: UUID | null
  credits_held: int
  credits_charged: int | null
  started_at: timestamp | null
  completed_at: timestamp | null
  created_at: timestamp
}
```

**Логика:**
- Polling-модель в v1: клиент опрашивает `GET /jobs/{id}`. Push — опционально (см. секцию 12).
- `error_message` всегда пригоден для показа пользователю («Файл слишком длинный, максимум 30 минут») — провайдерские stack traces туда не попадают.
- Worker timeout: TTS/voice_change — 5 мин, dubbing — 60 мин. По истечении job → `failed`, `error_code: "PROVIDER_TIMEOUT"`, кредиты возвращаются.
- Retry: 1 автоматический ретрай на провайдерские 5xx, прозрачно для клиента.
- Jobs старше 90 дней архивируются (из API пропадают).

---

### Asset

```
Asset {
  id: UUID
  user_id: UUID (FK → User)
  project_id: UUID | null
  kind: "source_audio" | "source_video" | "output_audio" | "output_video" | "preview" | "export"
  mime_type: string             // "audio/mpeg", "audio/wav", "video/mp4"
  storage_path: string          // внутренний путь в S3, наружу не отдаётся
  duration: float | null        // секунды
  size_bytes: int
  status: "awaiting_upload" | "ready"
  created_at: timestamp
}
```

**Логика:**
- Скачивание — только через signed URLs с TTL 1 час; прямых публичных ссылок нет. `GET /assets/{id}` каждый раз выдаёт свежий signed URL.
- `awaiting_upload` — создан под presigned upload, файл ещё не загружен (см. секцию 4). Не подтверждённые за 24 часа ассеты удаляются.
- Retention: `preview` — 24 часа; `source_*` — 30 дней после завершения jobs; `output_*` и `export` живут пока жив проект.
- Доступ строго по `user_id` — чужой asset → `404` (не `403`, чтобы не раскрывать существование).

---

## 2. Авторизация

### Токены

- **Access token** — JWT (RS256), TTL 1 час. Передаётся в `Authorization: Bearer <jwt>`.
- **Refresh token** — opaque, TTL 90 дней, one-time use с ротацией: каждый `POST /auth/refresh` выдаёт новую пару и инвалидирует старый refresh.
- На iOS оба токена хранятся в Keychain. Provider API keys на клиенте отсутствуют — всё через backend.
- Повторное использование уже сротированного refresh token → инвалидация всей цепочки сессии (защита от кражи токена).

### Флоу регистрации по user_id (основной)

1. При первом запуске клиент генерирует стабильный UUID (`user_id`) и сохраняет его в Keychain.
2. `POST /auth/register { user_id }`.
3. Backend создаёт пользователя с `id = user_id` (+ free Subscription + signup grant 60 кредитов)
   или, если такой `user_id` уже зарегистрирован, просто выдаёт новую пару токенов (идемпотентно).
4. Тот же `user_id` клиент передаёт в Adapty SDK как `customer_user_id` — по нему webhook
   находит пользователя при событиях покупок.
5. Знание `user_id` = доступ к аккаунту, поэтому он должен храниться только в Keychain
   и не попадать в логи/аналитику.

### Флоу Email (опциональный)

- `POST /auth/email/signup` → создание аккаунта, пара токенов сразу (email-верификация в v1 не блокирует вход).
- `POST /auth/email/signin` → пара токенов. Брутфорс-защита: 5 неудачных попыток → блок на 15 мин по email+IP.

---

## 3. Логика job processing

Единый pipeline для всех типов генерации:

```
Клиент                Backend                    Worker                AI Provider
  │  POST /tts/generate  │                          │                       │
  │─────────────────────>│ валидация лимитов        │                       │
  │                      │ hold кредитов            │                       │
  │                      │ создание RenderJob       │                       │
  │   202 { job_id }     │ → очередь (Redis)        │                       │
  │<─────────────────────│                          │                       │
  │                      │                          │  запрос к провайдеру  │
  │                      │                          │──────────────────────>│
  │  GET /jobs/{id}      │                          │  сохранить            │
  │─────────────────────>│ status: processing       │  provider_job_id      │
  │      (polling)       │                          │                       │
  │                      │                          │   результат / статус  │
  │                      │                          │<──────────────────────│
  │                      │   файл → S3, Asset       │                       │
  │                      │   debit кредитов         │                       │
  │  GET /jobs/{id}      │   привязка к блоку/проекту                       │
  │─────────────────────>│ status: completed        │                       │
  │<─────────────────────│ + output_asset           │                       │
```

**Шаги:**
1. Клиент отправляет запрос на создание задачи.
2. Backend валидирует входные данные и лимиты: баланс кредитов ≥ оценки → иначе `402 INSUFFICIENT_CREDITS` (job не создаётся).
3. Кредиты резервируются (`hold` в CreditLedger).
4. Создаётся RenderJob со статусом `queued`, ответ клиенту — `202` с `job_id`.
5. Worker забирает задачу, отправляет провайдеру, сохраняет `provider_job_id`, обновляет статус.
6. По завершении: результат скачивается в S3, создаётся Asset, hold → debit по фактической длительности, результат прикрепляется к проекту/блоку/варианту.
7. При ошибке: status `failed` + `error_code`/`error_message`, hold → refund.

**Polling:**
- Рекомендуемые интервалы (отдаются в ответе job как `poll_interval_sec`): TTS / voice change — 2 сек; dubbing — 10 сек.
- Клиент может уйти с экрана и вернуться: job живёт на сервере, история — `GET /projects/{id}/jobs`.

---

## 4. Логика загрузки файлов

Файлы (voice changer, dubbing) **не** проксируются через API — загрузка напрямую в S3 по presigned URL. Это даёт background upload / resume на iOS (URLSession background session) и снимает нагрузку с API.

**Флоу:**
1. Клиент вызывает `POST /voice-changer/upload` или `POST /dubbing/upload` с метаданными файла (`filename`, `mime_type`, `size_bytes`).
2. Backend валидирует формат и размер, создаёт Asset (`status: awaiting_upload`), возвращает `{ asset_id, upload_url, expires_at }`.
3. Клиент делает `PUT` файла на `upload_url` (presigned S3, TTL 1 час).
4. Клиент вызывает `POST /voice-changer/convert` / `POST /dubbing/start` с `asset_id` — backend проверяет, что файл реально загружен (HEAD в S3), извлекает длительность, помечает Asset `ready`.

**Ограничения:**

| | Voice Changer | Dubbing |
|---|---|---|
| Форматы | mp3, wav, m4a | mp3, wav, m4a, mp4, mov |
| Max размер | 100 MB | 500 MB |
| Max длительность (free) | 1 мин | 5 мин |
| Max длительность (plus/pro) | 15 мин | 30 мин |

- Неподдерживаемый формат → `400 UNSUPPORTED_FORMAT` сразу на шаге 1 (по mime_type) и повторно на шаге 4 (по реальному содержимому).
- Превышение длительности обнаруживается на шаге 4 → `400 DURATION_LIMIT_EXCEEDED` с лимитом в `details`.

---

## 5. Логика блочного редактора и вариантов

### Редактирование

- TTS-проект — это упорядоченные ProjectBlock. CRUD блоков мгновенный, без генерации.
- После изменения текста/настроек блок становится stale — клиент показывает индикатор «нужен re-render».
- `POST /blocks/{id}/rerender` — основной сценарий: создаёт BlockVariant + RenderJob (`block_render`), по успеху вариант автоматически становится активным.

### Варианты и сравнение (Compare Variants)

- `POST /blocks/{id}/variants` — генерирует альтернативную версию **без** смены активной. Можно передать override настроек (другой голос/стиль/скорость) поверх текущих настроек блока.
- Клиент проигрывает варианты A/B по их ассетам, выбирает финальный: `POST /blocks/{id}/select-variant { variant_id }` — мгновенно, без генерации.
- Каждый вариант — отдельная генерация и отдельное списание кредитов.

### Сборка проекта

- `POST /projects/{id}/render` — собирает итоговый файл: конкатенация output-ассетов активных вариантов всех блоков по `order_index` + паузы `before_ms`/`after_ms`.
- Это **склейка на нашей стороне** (ffmpeg в worker), провайдер не вызывается → кредиты не списываются.
- Если есть блоки без активного варианта или stale-блоки → `409 PROJECT_NOT_RENDERABLE` со списком проблемных `block_ids` в `details`. Stale-блоки — это warning: клиент может передать `force: true` и собрать с устаревшим аудио.
- Результат — Asset `output_audio`, пишется в `project.output_asset_id`. Экспорт и шаринг работают с ним.

---

## 6. Логика pronunciation rules

- Правила применяются **на backend** в момент генерации (TTS generate / preview, block render, dubbing): текст проходит подстановку до отправки провайдеру.
- Порядок применения: project-правила → затем глобальные (по терминам, которые ещё не заменены). Совпадение — case-insensitive, по целым словам/фразам.
- Локаль правила должна совпадать с локалью голоса генерации, иначе правило игнорируется.
- `POST /pronunciation-rules/preview` — короткая TTS-генерация фразы с применённым правилом (job `pronunciation_preview`, бесплатно, лимит в день). Позволяет проверить правило до сохранения — правило можно передать в body без `id`.
- IPA editor и smart pronunciation warnings — вне scope v1.

---

## 7. Логика billing

### Adapty webhook (основной путь обновления покупок)

1. Клиент совершает покупку через StoreKit 2 / Adapty SDK; `customer_user_id` в Adapty = `user_id` регистрации.
2. Adapty отправляет событие на `POST /webhooks/adapty` (верификация — заголовок `Adapty-Signature`).
3. Backend находит пользователя по `customer_user_id` и применяет продукт:
   - подписка (`subscription_initial_purchase`, `subscription_renewed`, `trial_converted`) → обновление Subscription + месячный grant кредитов;
   - credit pack (`non_subscription_purchase`) → запись `purchase` в CreditLedger;
   - `subscription_expired` / `subscription_refunded` → план сбрасывается на free.
4. Идемпотентность по `event_id` — ретраи Adapty не начисляют кредиты дважды.
5. Webhook отвечает `200` на любой корректно подписанный запрос, включая неизвестные типы событий и неизвестных пользователей (требование retry-механики Adapty); такие события логируются.
6. Клиент в этом не участвует — при следующем `GET /me/subscription` / `GET /me/credits` видит актуальное состояние.

### Прямая валидация покупки (дополнительный путь)

1. `POST /billing/validate-ios-purchase` с `transaction_id`.
2. Backend верифицирует через Apple App Store Server API.
3. Подписка: обновляется Subscription, начисляется месячный grant кредитов. Идемпотентность по `transaction_id` — повторная валидация (restore purchases) не начисляет кредиты дважды.
4. Credit pack (consumable): запись `purchase` в CreditLedger.
5. Ответ — актуальные plan + balance, клиент сразу обновляет UI.

### Админ-начисления

- `POST /admin/users/credits` — ручное начисление кредитов пользователю по `user_id`
  (поддержка, акции, компенсации). Auth — `X-Admin-Api-Key`; ключ никогда не попадает
  в мобильное приложение, только в доверенные admin-инструменты.
- Начисление пишется в CreditLedger с `source: admin_adjustment` — видно в `GET /billing/history`.

### Refund

- Refund → план сбрасывается; начисленные кредиты при refund подписки списываются (баланс может уйти в минус; новые генерации блокируются до пополнения).

### Блокировка по лимиту

- Любая генерация при `balance < оценка` → `402 INSUFFICIENT_CREDITS`, в `details`: `{ "required": 120, "balance": 40 }`. Клиент показывает paywall.
- Restore purchases: клиент перечитывает транзакции через StoreKit и повторяет validate — отдельный endpoint не нужен.

---

## 8. Описание эндпоинтов

**Base URL:** `https://api.aivoice.app/v1`

**Аутентификация:**
- Клиентские эндпоинты: Bearer JWT (`Authorization: Bearer <access_token>`), кроме `/auth/*`.
- `/webhooks/*`: заголовок `Adapty-Signature` (shared secret), JWT не используется.
- `/admin/*`: заголовок `X-Admin-Api-Key`; никогда не вызывается из мобильного приложения.

**Общие заголовки запроса:**
```
Authorization: Bearer <access_token>
X-App-Version: 1.0.0
X-Locale: ru                    // ISO 639-1, для локализации error_message
```

Все «создающие job» эндпоинты отвечают `202` с объектом job. Формат объекта job везде одинаковый (см. `GET /jobs/{id}`).

---

### Auth

#### `POST /auth/register`

**Описание:** Анонимная регистрация по клиентскому `user_id` (UUID, генерируется при первом
запуске, хранится в Keychain). Идемпотентен: повторный вызов с тем же `user_id` возвращает
свежую пару токенов для существующего аккаунта. Этот же `user_id` передаётся в Adapty
как `customer_user_id`.

**Request body:**
```json
{ "user_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7" }
```

**Response 200:**
```json
{
  "access_token": "<jwt>",
  "refresh_token": "<opaque>",
  "expires_in": 3600,
  "is_new_user": true
}
```

**Errors:**
- `400` — `user_id` не UUID
- `409 USER_ID_CONFLICT` — идентификатор занят email-аккаунтом

---

#### `POST /auth/email/signup` / `POST /auth/email/signin`

**Request body:**
```json
{ "email": "user@example.com", "password": "..." }
```

**Response 200:** как у `/auth/register`.

**Errors:**
- `400` — невалидный email / пароль короче 8 символов
- `409 EMAIL_ALREADY_EXISTS` (signup)
- `401 INVALID_CREDENTIALS` (signin)
- `429` — брутфорс-защита

---

#### `POST /auth/refresh`

**Request body:** `{ "refresh_token": "<opaque>" }`

**Response 200:** новая пара токенов. Старый refresh token инвалидируется.

**Errors:** `401 INVALID_REFRESH_TOKEN` — клиент уводит на re-login.

---

#### `POST /auth/logout`

Инвалидирует refresh token текущей сессии. **Response 204.**

---

### User

#### `GET /me`

**Response 200:**
```json
{
  "id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "email": null,
  "auth_provider": "device",
  "created_at": "2026-06-01T10:00:00Z"
}
```

---

#### `DELETE /me`

Полное удаление аккаунта: проекты, ассеты, правила, токены. Подписку в Apple пользователь отменяет сам — в ответе клиенту показывается напоминание об этом. **Response 204.**

---

#### `GET /me/subscription`

**Response 200:**
```json
{
  "plan": "plus",
  "status": "active",
  "renew_at": "2026-07-06T12:00:00Z",
  "premium_voices": true
}
```

---

#### `GET /me/credits`

**Response 200:**
```json
{
  "balance": 1540,
  "held": 120,
  "available": 1420,
  "monthly_grant": 1800,
  "grant_renews_at": "2026-07-06T12:00:00Z"
}
```

`available = balance - held` — именно по нему клиент решает, хватает ли на операцию.

---

### Voices

#### `GET /voices`

**Описание:** Каталог голосов для пикера. Кешируется.

**Query params:**
| Param | Type | Required | Description |
|---|---|---|---|
| `language` | string | no | Фильтр по ISO 639-1 |
| `feature` | string | no | `tts` / `voice_changer` / `dubbing` — только голоса с поддержкой |

**Response 200:**
```json
{
  "voices": [
    {
      "id": "uuid",
      "name": "Natalie",
      "language": "en",
      "locale": "en-US",
      "gender": "female",
      "styles": ["narration", "promo"],
      "preview_url": "https://cdn.aivoice.app/voices/natalie.mp3",
      "is_premium": false,
      "supported_features": ["tts", "dubbing"]
    }
  ],
  "languages": ["en", "ru", "es", "de", "fr"]
}
```

**Кеш:** `Cache-Control: max-age=3600` (1 час)

---

### Projects

#### `GET /projects`

**Query params:**
| Param | Type | Required | Description |
|---|---|---|---|
| `type` | string | no | `tts` / `voice_changer` / `dubbing` |
| `search` | string | no | Поиск по title |
| `favorite` | bool | no | Только избранные |
| `cursor` | string | no | Курсор пагинации |
| `limit` | int | no | Default 20, max 50 |

**Response 200:**
```json
{
  "projects": [
    {
      "id": "uuid",
      "type": "tts",
      "title": "Podcast intro",
      "status": "ready",
      "is_favorite": false,
      "duration": 42.5,
      "output_asset_id": "uuid",
      "created_at": "2026-06-08T10:00:00Z",
      "updated_at": "2026-06-09T15:30:00Z"
    }
  ],
  "next_cursor": "..."
}
```

---

#### `POST /projects`

**Описание:** Создание пустого проекта (обычно tts-драфт из редактора; quick-create флоу идёт через `POST /tts/generate`).

**Request body:**
```json
{ "type": "tts", "title": "Podcast intro", "source_language": "en" }
```

**Response 201:** объект проекта.

---

#### `GET /projects/{id}`

**Response 200:** проект целиком, с блоками и активными вариантами:
```json
{
  "id": "uuid",
  "type": "tts",
  "title": "Podcast intro",
  "status": "ready",
  "source_language": "en",
  "target_language": null,
  "is_favorite": false,
  "output_asset_id": "uuid",
  "blocks": [
    {
      "id": "uuid",
      "order_index": 0,
      "text": "Welcome to the show.",
      "voice_id": "uuid",
      "style_id": "narration",
      "speed": 1.0,
      "pitch": 0,
      "pauses": { "before_ms": 0, "after_ms": 300, "inline": [] },
      "is_stale": false,
      "active_variant_id": "uuid",
      "variants": [
        {
          "id": "uuid",
          "status": "ready",
          "output_asset_id": "uuid",
          "duration": 3.2,
          "created_at": "2026-06-08T10:05:00Z"
        }
      ]
    }
  ],
  "created_at": "2026-06-08T10:00:00Z",
  "updated_at": "2026-06-09T15:30:00Z"
}
```

**Errors:** `404` — не найден или принадлежит другому пользователю.

---

#### `PATCH /projects/{id}`

**Request body (любое подмножество):**
```json
{ "title": "New name", "is_favorite": true }
```

**Response 200:** обновлённый проект.

---

#### `DELETE /projects/{id}`

Soft delete. Файлы удаляются из storage через 7 дней. **Response 204.**

---

#### `POST /projects/{id}/duplicate`

Копирует проект с блоками и ссылками на готовые ассеты, без перегенерации. Title получает суффикс «Copy». **Response 201:** новый проект.

---

### Blocks

#### `POST /projects/{id}/blocks`

**Request body:**
```json
{
  "text": "Second paragraph.",
  "voice_id": "uuid",
  "style_id": null,
  "speed": 1.0,
  "pitch": 0,
  "pauses": { "before_ms": 200, "after_ms": 0, "inline": [] },
  "after_block_id": "uuid"
}
```

`after_block_id` — после какого блока вставить; `null` = в конец. Поля кроме `text` опциональны — наследуются от предыдущего блока (голос/настройки), чтобы добавление блока не требовало повторного выбора голоса.

**Response 201:** объект блока. Генерация не запускается.

**Errors:** `400 TEXT_TOO_LONG` (> 2000), `400 BLOCK_LIMIT_EXCEEDED` (> 50 блоков)

---

#### `PATCH /blocks/{id}`

**Request body:** любое подмножество `{ text, voice_id, style_id, speed, pitch, pauses }`.

**Response 200:** блок; если изменения затронули звучание — `is_stale: true`.

---

#### `DELETE /blocks/{id}`

Удаляет блок со всеми вариантами. `order_index` остальных уплотняется. **Response 204.**

---

#### `POST /projects/{id}/blocks/reorder`

**Request body:**
```json
{ "block_ids": ["uuid-3", "uuid-1", "uuid-2"] }
```

Полный список блоков проекта в новом порядке. Частичный список → `400`. **Response 200:** проект с новым порядком.

---

#### `POST /blocks/{id}/rerender`

**Описание:** Перегенерация блока с текущими настройками. Создаёт вариант, который по успеху становится активным.

**Response 202:**
```json
{
  "job": {
    "id": "uuid",
    "job_type": "block_render",
    "status": "queued",
    "block_id": "uuid",
    "variant_id": "uuid",
    "poll_interval_sec": 2
  },
  "credits_held": 14
}
```

**Errors:** `402 INSUFFICIENT_CREDITS`, `403 PREMIUM_VOICE_REQUIRED`, `409 BLOCK_RENDER_IN_PROGRESS` — по блоку уже идёт генерация.

---

#### `POST /blocks/{id}/variants`

**Описание:** Генерация альтернативного варианта без смены активного (Compare Variants). Можно передать override настроек.

**Request body (всё опционально):**
```json
{ "voice_id": "uuid", "style_id": "promo", "speed": 1.1 }
```

**Response 202:** как у rerender, `job_type: "block_render"`.

**Errors:** `400 VARIANT_LIMIT_EXCEEDED` (5 вариантов уже есть — нужно удалить или выбрать), `402`, `403`

---

#### `POST /blocks/{id}/select-variant`

**Request body:** `{ "variant_id": "uuid" }`

**Response 200:** блок с новым `active_variant_id`. Без генерации, мгновенно.

**Errors:** `400` — вариант не `ready` или принадлежит другому блоку.

---

### TTS

#### `POST /tts/generate`

**Описание:** Основной quick-create флоу с Home: текст → проект с одним блоком → генерация. Если передан `project_id` — блок добавляется в существующий проект.

**Request body:**
```json
{
  "text": "Welcome to the show. Today we talk about AI voices.",
  "voice_id": "uuid",
  "style_id": null,
  "language": "en",
  "speed": 1.0,
  "pitch": 0,
  "project_id": null,
  "title": "Podcast intro"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `text` | string | yes | Max 2000 символов (1 блок) |
| `voice_id` | UUID | yes | Голос из `GET /voices` |
| `style_id` | string | no | Из `voice.styles` |
| `language` | string | no | Default — язык голоса |
| `speed` | float | no | 0.5–2.0, default 1.0 |
| `pitch` | int | no | -12..+12, default 0 |
| `project_id` | UUID | no | null → создаётся новый проект |
| `title` | string | no | Для нового проекта; default — первые слова текста |

**Response 202:**
```json
{
  "project_id": "uuid",
  "block_id": "uuid",
  "variant_id": "uuid",
  "job": {
    "id": "uuid",
    "job_type": "tts",
    "status": "queued",
    "poll_interval_sec": 2
  },
  "credits_held": 4
}
```

**Errors:** `400 TEXT_TOO_LONG`, `402 INSUFFICIENT_CREDITS`, `403 PREMIUM_VOICE_REQUIRED`

---

#### `POST /tts/preview`

**Описание:** Быстрая предпрослушка до сохранения. Бесплатно, лимит в день. Результат не привязывается к проекту, ассет живёт 24 часа.

**Request body:** как `/tts/generate`, но `text` max 300 символов, без `project_id`/`title`.

**Response 202:**
```json
{
  "job": { "id": "uuid", "job_type": "tts_preview", "status": "queued", "poll_interval_sec": 2 }
}
```

**Errors:** `400`, `429 PREVIEW_LIMIT_EXCEEDED` — дневной лимит превью исчерпан.

---

### Voice Changer

#### `POST /voice-changer/upload`

**Описание:** Шаг 1 — получение presigned URL для загрузки исходного аудио. Для записи в приложении и для импорта файла — один и тот же флоу.

**Request body:**
```json
{ "filename": "recording.m4a", "mime_type": "audio/mp4", "size_bytes": 2400000 }
```

**Response 201:**
```json
{
  "asset_id": "uuid",
  "upload_url": "https://s3.../presigned",
  "expires_at": "2026-06-10T13:00:00Z"
}
```

**Errors:** `400 UNSUPPORTED_FORMAT`, `400 FILE_TOO_LARGE`

---

#### `POST /voice-changer/convert`

**Описание:** Шаг 2 — запуск конвертации загруженного аудио в выбранный голос.

**Request body:**
```json
{ "asset_id": "uuid", "voice_id": "uuid", "title": "My voice memo" }
```

**Response 202:**
```json
{
  "project_id": "uuid",
  "job": { "id": "uuid", "job_type": "voice_change", "status": "queued", "poll_interval_sec": 2 },
  "credits_held": 95
}
```

Создаёт проект `type: voice_changer`. Результат после завершения — в `project.output_asset_id`.

**Errors:**
- `400 UPLOAD_NOT_COMPLETED` — файл не загружен по presigned URL
- `400 UNSUPPORTED_FORMAT` — содержимое не аудио
- `400 DURATION_LIMIT_EXCEEDED` — `details: { "limit_sec": 60, "actual_sec": 312 }`
- `402`, `403 PREMIUM_VOICE_REQUIRED`

---

### Dubbing

#### `POST /dubbing/upload`

Аналогично `/voice-changer/upload`, но принимает и видео (mp4, mov), max 500 MB.

---

#### `POST /dubbing/start`

**Request body:**
```json
{
  "asset_id": "uuid",
  "source_language": null,
  "target_language": "es",
  "voice_id": null,
  "title": "Product demo ES"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `asset_id` | UUID | yes | Загруженный source asset |
| `source_language` | string | no | null = автоопределение |
| `target_language` | string | yes | ISO 639-1 |
| `voice_id` | UUID | no | null = провайдер сохраняет характер исходного голоса |
| `title` | string | no | |

**Response 202:**
```json
{
  "project_id": "uuid",
  "job": {
    "id": "uuid",
    "job_type": "dubbing",
    "status": "queued",
    "poll_interval_sec": 10,
    "estimated_duration_sec": 240
  },
  "credits_held": 360
}
```

Создаёт проект `type: dubbing`. Для видео-входа результат — дублированное видео (`output_video`) + аудиодорожка (`output_audio`); для аудио — только аудио.

**Errors:** `400 UPLOAD_NOT_COMPLETED`, `400 UNSUPPORTED_FORMAT`, `400 DURATION_LIMIT_EXCEEDED`, `400 LANGUAGE_NOT_SUPPORTED`, `402`

---

### Translation

#### `POST /translate/text`

**Описание:** Синхронный перевод текста — перед TTS или для подтверждения текста дубляжа. Бесплатно, под rate limit.

**Request body:**
```json
{ "text": "Welcome to the show.", "source_language": null, "target_language": "es" }
```

**Response 200:**
```json
{
  "translated_text": "Bienvenidos al programa.",
  "detected_source_language": "en",
  "target_language": "es"
}
```

**Errors:** `400 TEXT_TOO_LONG` (> 5000 символов), `400 LANGUAGE_NOT_SUPPORTED`, `429`

---

### Pronunciation Rules

#### `GET /pronunciation-rules`

**Query params:**
| Param | Type | Required | Description |
|---|---|---|---|
| `project_id` | UUID | no | null/отсутствует = только глобальные; задан = глобальные + project-правила этого проекта |
| `rule_type` | string | no | Фильтр по типу |

**Response 200:**
```json
{
  "rules": [
    {
      "id": "uuid",
      "term": "GitHub",
      "pronunciation": "Гитхаб",
      "rule_type": "brand",
      "locale": "ru",
      "project_id": null,
      "created_at": "2026-06-01T10:00:00Z"
    }
  ]
}
```

---

#### `POST /pronunciation-rules`

**Request body:**
```json
{
  "term": "GitHub",
  "pronunciation": "Гитхаб",
  "rule_type": "brand",
  "locale": "ru",
  "project_id": null
}
```

**Response 201:** объект правила.

**Errors:** `409 RULE_ALREADY_EXISTS` (дубликат term+locale+scope), `400 RULE_LIMIT_EXCEEDED`

---

#### `PATCH /pronunciation-rules/{id}` / `DELETE /pronunciation-rules/{id}`

Стандартные. `PATCH` принимает `{ pronunciation, rule_type }` (term и scope не меняются — пересоздать). **Response 200 / 204.**

---

#### `POST /pronunciation-rules/preview`

**Описание:** Озвучка примера с применённым правилом — для проверки до сохранения. Правило передаётся в body, сохранять заранее не нужно.

**Request body:**
```json
{
  "term": "GitHub",
  "pronunciation": "Гитхаб",
  "locale": "ru",
  "voice_id": "uuid",
  "sample_text": "Загрузите код на GitHub."
}
```

`sample_text` опционален — по умолчанию короткая фраза с term.

**Response 202:** job `pronunciation_preview` (ассет живёт 24 часа).

**Errors:** `429 PREVIEW_LIMIT_EXCEEDED`

---

### Jobs

#### `GET /jobs/{id}`

**Описание:** Основной polling-эндпоинт. Формат job единый для всех типов.

**Response 200 (processing):**
```json
{
  "id": "uuid",
  "job_type": "dubbing",
  "status": "processing",
  "progress": 45,
  "project_id": "uuid",
  "block_id": null,
  "variant_id": null,
  "poll_interval_sec": 10,
  "created_at": "2026-06-10T12:00:00Z",
  "started_at": "2026-06-10T12:00:05Z",
  "completed_at": null,
  "error": null,
  "output_asset": null
}
```

**Response 200 (completed):**
```json
{
  "id": "uuid",
  "job_type": "tts",
  "status": "completed",
  "progress": 100,
  "project_id": "uuid",
  "block_id": "uuid",
  "variant_id": "uuid",
  "completed_at": "2026-06-10T12:00:14Z",
  "credits_charged": 4,
  "error": null,
  "output_asset": {
    "id": "uuid",
    "kind": "output_audio",
    "mime_type": "audio/mpeg",
    "duration": 3.8,
    "download_url": "https://s3.../signed?ttl=1h"
  }
}
```

**Response 200 (failed):**
```json
{
  "id": "uuid",
  "status": "failed",
  "error": {
    "code": "PROVIDER_TIMEOUT",
    "message": "Генерация заняла слишком много времени. Кредиты возвращены."
  },
  "credits_charged": 0
}
```

---

#### `GET /projects/{id}/jobs`

Список jobs проекта, новые сверху. Используется при возврате на экран статуса. **Response 200:** `{ "jobs": [...] }`

---

### Assets

#### `GET /assets/{id}`

**Response 200:**
```json
{
  "id": "uuid",
  "kind": "output_audio",
  "mime_type": "audio/mpeg",
  "duration": 42.5,
  "size_bytes": 1020400,
  "download_url": "https://s3.../signed",
  "download_url_expires_at": "2026-06-10T13:00:00Z"
}
```

`download_url` — signed, TTL 1 час; протух → просто перезапросить эндпоинт.

---

#### `POST /assets/export`

**Описание:** Экспорт в нужном формате. Если формат совпадает с исходным — сразу ссылка; нужна конвертация (mp3 → wav и т.п.) — export job.

**Request body:**
```json
{ "asset_id": "uuid", "format": "wav" }
```

`format`: `mp3` | `wav` | `mp4` (mp4 — только для dubbing-видео).

**Response 200 (без конвертации):**
```json
{ "download_url": "https://s3.../signed", "download_url_expires_at": "..." }
```

**Response 202 (с конвертацией):** job `export`; по завершении `output_asset.download_url` — готовый файл.

**Errors:** `400 FORMAT_NOT_AVAILABLE` — например, mp4 для аудио-проекта.

---

#### `DELETE /assets/{id}`

Удаление ассета (например, исходной записи). Нельзя удалить ассет активного варианта — `409 ASSET_IN_USE`. **Response 204.**

---

### Billing

#### `POST /billing/validate-ios-purchase`

**Описание:** Валидация StoreKit 2 транзакции через Apple App Store Server API. Вызывается после покупки и при restore purchases.

**Request body:**
```json
{ "transaction_id": "2000000123456789" }
```

**Response 200:**
```json
{
  "is_valid": true,
  "product_id": "com.aivoice.plus.monthly",
  "subscription": {
    "plan": "plus",
    "status": "active",
    "renew_at": "2026-07-10T12:00:00Z"
  },
  "credits": { "balance": 1860, "held": 0, "available": 1860 }
}
```

**Response 200 (invalid):**
```json
{ "is_valid": false, "reason": "transaction_expired" }
```

**Логика:** идемпотентен — повторная отправка той же транзакции не дублирует начисления.

**Errors:** `400`, `503 APPLE_API_UNAVAILABLE` — клиент ретраит позже, доступ по последнему известному статусу.

---

#### `GET /billing/history`

**Response 200:**
```json
{
  "entries": [
    {
      "id": "uuid",
      "type": "debit",
      "amount": -360,
      "source": "job:uuid",
      "description": "Dubbing: Product demo ES",
      "created_at": "2026-06-10T12:04:00Z"
    },
    {
      "id": "uuid",
      "type": "grant",
      "amount": 1800,
      "source": "subscription_renewal",
      "description": "Monthly Plus credits",
      "created_at": "2026-06-06T12:00:00Z"
    }
  ],
  "next_cursor": "..."
}
```

`hold`-записи в историю не попадают (внутренняя механика) — только grant / purchase / debit / refund / expire.

---

### Webhooks

#### `POST /webhooks/adapty`

**Описание:** Приём событий покупок от Adapty — основной серверный путь пополнения кредитов
и обновления подписки. Auth — заголовок `Adapty-Signature` (shared secret), JWT не используется.

**Headers:** `Adapty-Signature: <secret>`

**Request body (упрощённый payload Adapty, лишние поля игнорируются):**
```json
{
  "event_type": "subscription_initial_purchase",
  "event_id": "evt-123",
  "customer_user_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "vendor_product_id": "com.aivoice.plus.monthly",
  "expires_at": "2026-07-10T12:00:00Z"
}
```

| Field | Type | Description |
|---|---|---|
| `event_type` | string | `subscription_initial_purchase`, `subscription_renewed`, `trial_converted`, `non_subscription_purchase`, `subscription_expired`, `subscription_refunded` |
| `event_id` | string | Ключ идемпотентности — ретраи не дублируют начисления |
| `customer_user_id` | string | = `user_id` регистрации, по нему находится пользователь |
| `vendor_product_id` | string | Product ID подписки или credit pack |
| `expires_at` | datetime | Для подписок — конец оплаченного периода |

**Response 200:**
```json
{ "status": "ok" }
```

`status`: `ok` | `ignored` (неизвестный event_type/продукт) | `user_not_found`.
Webhook отвечает `200` на любой корректно подписанный запрос — требование retry-механики Adapty.

**Errors:** `401 INVALID_SIGNATURE`

---

### Admin

#### `POST /admin/users/credits`

**Описание:** Ручное начисление кредитов пользователю по `user_id` (поддержка, акции,
компенсации). Auth — `X-Admin-Api-Key`; вызывается только из доверенных admin-инструментов,
ключ никогда не попадает в мобильное приложение.

**Headers:** `X-Admin-Api-Key: <admin_key>`

**Request body:**
```json
{
  "user_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "amount": 500,
  "reason": "Компенсация за сбой"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `user_id` | UUID | yes | Идентификатор пользователя |
| `amount` | int | yes | Кредиты к начислению, ≥ 1 |
| `reason` | string | no | Попадает в description записи ledger |

**Response 200:**
```json
{
  "user_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "credits": { "balance": 560, "held": 0, "available": 560, "monthly_grant": null, "grant_renews_at": null }
}
```

Начисление видно пользователю в `GET /billing/history` (`source: admin_adjustment`).

**Errors:** `401` — невалидный admin key, `404` — пользователь не найден

---

## 9. Обработка ошибок — единый формат

Все ошибочные ответы:

```json
{
  "error": {
    "code": "INSUFFICIENT_CREDITS",
    "message": "Недостаточно кредитов для этой операции",
    "details": { "required": 120, "balance": 40 }
  }
}
```

- `code` — машиночитаемый, стабильный, для логики клиента.
- `message` — локализован по `X-Locale`, безопасен для показа пользователю as is.
- `details` — структурированный контекст или `null`.

| HTTP Status | Когда |
|---|---|
| `200` / `201` | Успех |
| `202` | Job принят в обработку |
| `204` | Успешное удаление / logout |
| `400` | Невалидный запрос: `TEXT_TOO_LONG`, `UNSUPPORTED_FORMAT`, `FILE_TOO_LARGE`, `DURATION_LIMIT_EXCEEDED`, `LANGUAGE_NOT_SUPPORTED`, `VALIDATION_ERROR` |
| `401` | Невалидный/протухший access token (`TOKEN_EXPIRED` → клиент делает refresh), `INVALID_CREDENTIALS` |
| `402` | `INSUFFICIENT_CREDITS` → клиент показывает paywall |
| `403` | `PREMIUM_VOICE_REQUIRED`, `PLAN_LIMIT_EXCEEDED` |
| `404` | Ресурс не найден или принадлежит другому пользователю |
| `409` | Конфликт: `RULE_ALREADY_EXISTS`, `BLOCK_RENDER_IN_PROGRESS`, `PROJECT_NOT_RENDERABLE`, `ASSET_IN_USE` |
| `429` | Rate limit / дневные лимиты превью |
| `500` | Внутренняя ошибка |
| `503` | Внешний сервис недоступен (Apple, AI provider) |

Ошибки генерации (provider failed) **не** возвращаются HTTP-статусом — job создаётся успешно (`202`), ошибка приходит в `status: failed` job'а с понятным `error.message`.

---

## 10. Rate Limiting

| Endpoint | Free | Plus / Pro |
|---|---|---|
| `POST /tts/preview` | 20 / 24h | 200 / 24h |
| `POST /pronunciation-rules/preview` | 10 / 24h | 100 / 24h |
| `POST /translate/text` | 20 / 24h | 500 / 24h |
| Создание jobs (суммарно) | 30 / 24h | 300 / 24h |
| Остальные эндпоинты | 60 / мин | 60 / мин |

**Логика:**
- Лимит по `user_id`, rolling window 24h, хранение в Redis.
- Генерация при этом ограничена в первую очередь кредитами — rate limit здесь как защита от abuse, а не монетизация.
- Заголовки в ответах rate-limited эндпоинтов:
```
X-RateLimit-Limit: 20
X-RateLimit-Remaining: 3
X-RateLimit-Reset: 1781184000
```

---

## 11. Безопасность

- Provider API keys — только на backend, в клиенте отсутствуют (критерий приёмки MVP).
- JWT RS256, refresh rotation, токены на iOS — в Keychain.
- Все файлы — через signed URLs (TTL 1 час), bucket приватный.
- Изоляция данных по `user_id` на уровне каждого запроса; чужие ресурсы → `404`.
- Rate limiting (секция 10), брутфорс-защита на auth.
- Audit logging всех billing-операций (CreditLedger append-only + лог валидаций транзакций).
- Шифрование at rest: PostgreSQL и S3 — encrypted volumes/buckets.
- Webhook Adapty — верификация через `Adapty-Signature` (shared secret).
- Admin API key — только в доверенных admin-инструментах, ротация при компрометации.
- `user_id` анонимной регистрации = доступ к аккаунту: хранится только в Keychain, не логируется.

---

## 12. Push / статусы

- **v1:** polling — обязателен и достаточен. Клиент может уйти с экрана: статус доступен через `GET /jobs/{id}` / `GET /projects/{id}/jobs`.
- **Опционально (за feature-флагом):** APNs push при `dubbing completed`, `voice conversion completed`, `export ready`, `payment failed`. Регистрация device token — `POST /me/push-token` (добавим при включении пуша, в v1 не обязателен).

---

## 13. Нефункциональные требования

| Требование | Целевое значение |
|---|---|
| P95 latency CRUD-эндпоинтов | < 300 мс |
| P95 latency создания job (до 202) | < 500 мс |
| Время TTS-генерации (1 блок) | < 15 сек typical |
| Время dubbing | зависит от провайдера; `estimated_duration_sec` в job |
| Polling-интервал | 2 сек (TTS/VC), 10 сек (dubbing) — отдаётся сервером |
| Worker timeout | TTS/VC — 5 мин, dubbing — 60 мин |
| Auto-retry провайдерских 5xx | 1 ретрай, прозрачно |
| Signed URL TTL | 1 час |
| Preview-ассеты retention | 24 часа |
| Source-ассеты retention | 30 дней после завершения jobs |
| Soft-deleted проекты | физическое удаление через 7 дней |
| Jobs в API | 90 дней, потом архив |
| Access token TTL | 1 час |
| Refresh token TTL | 90 дней, ротация |
| Uptime | 99.5% |
| Очереди / rate limit / кеши | Redis |
| Мониторинг | structured logs, error tracking (Sentry), алерты на рост failed jobs |

---

## 14. Флоу клиента (iOS)

Backend не знает про экраны — клиент сам оркеструет вызовы. Ниже — карта вызовов основных флоу.

### Cold Start

```
App Launch
  ├── [первый запуск] генерация user_id → Keychain → POST /auth/register
  ├── POST /auth/refresh        (если access token истёк)
  ├── GET /me/subscription
  ├── GET /me/credits
  └── GET /projects?limit=10    (recent для Home)
```

`GET /voices` запрашивается лениво при первом входе в любой create-флоу, кеш 1 час.

---

### TTS flow (Quick Create)

```
Create TTS экран
  └── GET /voices?feature=tts
        │
  [preview]  POST /tts/preview → GET /jobs/{id} (poll) → играем download_url
        │
  [generate] POST /tts/generate → 202 { project_id, job }
        └── GET /jobs/{id} (poll, 2 сек)
              └── completed → играем output_asset.download_url
                    └── [сохранён автоматически — проект уже создан]
```

---

### Voice Changer flow

```
Voice Changer экран
  ├── GET /voices?feature=voice_changer
  ├── запись / выбор файла (локально)
  ├── POST /voice-changer/upload → { asset_id, upload_url }
  ├── PUT файла на upload_url      (URLSession background, resume поддерживается)
  └── POST /voice-changer/convert → 202 { project_id, job }
        └── GET /jobs/{id} (poll) → completed → preview → export
```

---

### Dubbing flow

```
Dubbing экран
  ├── POST /dubbing/upload → upload по presigned URL
  ├── (опционально) POST /translate/text — показать перевод на подтверждение
  └── POST /dubbing/start → 202 { project_id, job }
        └── Job Status экран: GET /jobs/{id} (poll, 10 сек)
              ├── пользователь может уйти — job живёт на сервере
              ├── возврат: GET /projects/{id}/jobs
              └── completed → preview → POST /assets/export (mp4)
```

---

### Project Editor flow

```
Project Detail
  └── GET /projects/{id}            (блоки + варианты одним запросом)
        │
  [правка]    PATCH /blocks/{id} → is_stale: true
  [re-render] POST /blocks/{id}/rerender → poll → вариант активирован
  [варианты]  POST /blocks/{id}/variants → poll
                └── Compare: играем A/B → POST /blocks/{id}/select-variant
  [структура] POST /projects/{id}/blocks, DELETE /blocks/{id},
              POST /projects/{id}/blocks/reorder
        │
  [сборка]    POST /projects/{id}/render → poll → assembled preview
  [export]    POST /assets/export → share sheet / save to Files
```

> `POST /projects/{id}/render` — job `project_render`: склейка активных вариантов с паузами, без списания кредитов. Если есть stale-блоки — `409 PROJECT_NOT_RENDERABLE`, клиент предлагает re-render или `force: true`.

---

### Subscription flow

```
Paywall
  ├── GET /me/subscription + GET /me/credits   (текущее состояние)
  ├── покупка через StoreKit 2 / Adapty SDK (customer_user_id = user_id)
  ├── [сервер] Adapty webhook → POST /webhooks/adapty → план + кредиты обновлены
  └── клиент перечитывает GET /me/subscription + GET /me/credits
        │
  [альтернатива] POST /billing/validate-ios-purchase → обновлённые plan + credits сразу в ответе
  [restore]      StoreKit restore → validate для каждой транзакции (идемпотентно)
  [history]      GET /billing/history
```

---

### Обработка ошибок на клиенте

| Ситуация | Поведение клиента |
|---|---|
| `401 TOKEN_EXPIRED` | Тихий `POST /auth/refresh` и повтор запроса |
| `402 INSUFFICIENT_CREDITS` | Paywall с `details.required` |
| `400 UNSUPPORTED_FORMAT` / `DURATION_LIMIT_EXCEEDED` | Алерт с `error.message` |
| Job `failed` | Показ `error.message`, кнопка retry; кредиты уже возвращены |
| Нет сети при polling | Продолжить polling при восстановлении; job не теряется |
| `503` при validate purchase | Доступ по последнему известному статусу, retry позже |
