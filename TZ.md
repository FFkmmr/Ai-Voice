The request is just about cleaning up line breaks in the text — no need for a file. Here's the cleaned-up version:

---

**1. Цель продукта**

Разработать iOS-приложение для генерации и обработки голоса с AI-функциями: Text-to-Speech, Voice Changer, Dubbing, Translation, Advanced Editing, Pronunciation Tools, Project Library, Subscriptions / Credits. Референс бренд: https://murf.ai/pricing. Референс функционал: https://apps.apple.com/ca/app/murf-ai-sound-raw-voice-maker/id6755953474. Приложение должно быть рассчитано на solo-user сценарий без team workspace, shared dictionaries и collaboration features.

**2. Платформы и стек**

Клиент: iOS, SwiftUI. Минимальная версия: iOS 17+ желательно, допустимо iOS 16+ если нужно расширить охват. Аудио: AVFoundation. Видео/экспорт: AVFoundation. Покупки: StoreKit 2. Backend API: REST. Backend stack: Node.js/NestJS или Python/FastAPI. БД: PostgreSQL. Хранилище файлов: S3-compatible storage. Очереди: Redis + workers или аналог. Push/status updates: polling в v1, webhooks/internal events на backend.

**3. Основные пользовательские сценарии**

Пользователь вводит текст, выбирает голос и генерирует озвучку. Пользователь записывает голос или загружает аудио и меняет его на AI-voice. Пользователь загружает видео/аудио и получает дубляж на другом языке. Пользователь редактирует проект по блокам: меняет текст, паузы, скорость, тон, перегенерирует отдельные части. Пользователь задает правила произношения слов, брендов, чисел, дат, аббревиатур. Пользователь просматривает историю проектов, слушает, экспортирует и удаляет результаты. Пользователь покупает подписку или кредиты.

**4. Scope v1**

Включить в первую версию: авторизация, Home / Quick Create, Text-to-Speech, Voice Changer, Dubbing, Translation, Project Library, поблочный редактор, паузы, скорость / тон, re-render отдельного блока, пользовательский словарь произношений, чтение чисел / дат / валют / аббревиатур, варианты одной фразы и сравнение, экспорт и шаринг, подписка / кредиты / лимиты.

Не включать: team workspace, shared team dictionary, совместное редактирование, approval flows, роли и права.

Отложить на потом: явный IPA editor, ручной видеотаймлайн покадрового уровня, smart pronunciation warnings на базе собственного ML.

**5. Информационная архитектура приложения**

Home, Create, Projects, Dictionary, Profile.

**6. Экраны iOS**

1. Onboarding / Auth: Welcome, Sign up / Sign in, Apple Sign In, Email auth, Consent / privacy.

2. Home: быстрые действия (Create voiceover, Change my voice, Dub a video, Translate text), recent projects, remaining credits/minutes, Upgrade CTA.

3. Create TTS: поле ввода текста, выбор языка, выбор голоса, выбор стиля (если доступно API), настройки (speed, pitch/tone, pause presets), preview, generate, save as project.

4. Voice Changer: record audio, upload audio, выбор target voice, preview input, convert, result preview, save/export.

5. Dubbing: upload audio/video, detect or choose source language, choose target language, choose voice preferences, start dubbing, job status screen, result preview, export.

6. Project Library: список проектов, фильтры (TTS, Voice Changer, Dubbing), search, favorite, delete, duplicate.

7. Project Detail / Editor: название проекта, блочная структура сценария, для каждого блока (текст, голос, speed, pitch, pauses, preview, re-render, duplicate variant), итоговый assembled preview, export/share.

8. Pronunciation Dictionary: список правил, add rule, edit rule, delete rule, типы правил (custom word, brand name, acronym, date, number, currency), scope (global, project only).

9. Compare Variants: A/B compare фраз, play variant A, play variant B, select final.

10. Subscription / Paywall: current plan, credits/minutes left, plans, restore purchases, billing history.

11. Profile / Settings: account, language, notifications, storage usage, privacy, logout.

**7. UX-требования**

Приложение должно быть usable одной рукой и не перегружать пользователя настройками. Все advanced controls должны быть спрятаны в отдельную expandable зону. Основной сценарий генерации результата должен проходить максимум за 3–4 действия. Долгие операции должны показывать статус, примерное ожидание и возможность уйти с экрана и вернуться позже. Ошибки должны быть понятными: unsupported format, insufficient credits, generation failed, upload failed. Все ключевые действия должны сопровождаться preview до финального экспорта.

**8. Дизайн-требования**

Визуально: премиальный AI/audio-product стиль, чистый интерфейс, упор на voice-first use cases, минимум шумных элементов, акцент на waveform, cards, voice presets, status states.

Нужно подготовить: UI kit, цветовую систему, typography scale, buttons / inputs / cards / segmented controls, audio player component, waveform component, voice picker component, job status component, empty states, error states, paywall components.

Дизайн-система должна покрывать light mode и желательно dark mode. Дизайнер должен отдать: high-fidelity макеты всех экранов, компонентную библиотеку, интерактивные сценарии (TTS flow, Voice changer flow, Dubbing flow, Project editing flow, Subscription flow).

**9. Функциональные требования по модулям**

9.1 Text-to-Speech: ввод и редактирование текста, выбор языка, выбор голоса, выбор style / tone (если поддерживает API), изменение скорости, изменение pitch, добавление пауз, предпрослушка, генерация итогового файла, сохранение в проект, экспорт в mp3/wav при доступности.

9.2 Voice Changer: запись аудио в приложении, импорт аудиофайла, ограничение длительности по API constraints, выбор нового голоса, отправка в обработку, прослушивание результата, сохранение и экспорт.

9.3 Dubbing: импорт аудио/видео, выбор исходного языка, выбор целевого языка, запуск dub job, отслеживание статуса, получение готового результата, экспорт.

9.4 Translation: перевод текста перед TTS, перевод контента для dubbing, выбор target language, подтверждение текста перед генерацией.

9.5 Project Editor: хранение проекта как набора блоков; для каждого блока — editable text, voice selection, speed, pitch, pauses, preview, re-render; возможность добавлять, удалять, дублировать и менять порядок блоков; итоговая сборка проекта из блоков.

9.6 Pronunciation Tools: CRUD для правил произношения, поддержка слов и фраз, правила для numbers / dates / currencies / acronyms / brand terms, scope правила (user global, project override), возможность preview конкретного правила.

9.7 Variants: пользователь может создать несколько версий одного блока, прослушать и выбрать финальную; выбранная версия становится активной в проекте.

9.8 Export: export audio, share sheet, save to Files, export dubbed video (если поддерживается пайплайном).

9.9 Payments: подписки, credits/minutes balance, блокировка запуска при нехватке лимита, restore purchases.

**10. Нефункциональные требования**

Быстрый запуск приложения, устойчивость при плохом интернете, поддержка background resume для загрузок, безопасное хранение токенов пользователя, нельзя хранить provider API keys в клиенте, все тяжелые операции асинхронные, логи и мониторинг ошибок обязательны, crash reporting обязателен.

**11. Архитектура backend**

Backend выступает как безопасная прокладка между iOS-клиентом и AI/audio API. Задачи backend: авторизация пользователей, хранение пользовательских данных, интеграция с AI provider API, upload/download orchestration, job queue, статусы задач, billing / credits, project storage, pronunciation rules storage, export asset management.

Основные модули: Auth Service, User Service, Project Service, Generation Service, Voice Conversion Service, Dubbing Service, Pronunciation Service, Billing Service, Storage Service, Notification/Status Service.

**12. Предлагаемая модель данных**

User: id, email, auth_provider, created_at. Subscription: id, user_id, plan, status, renew_at. CreditLedger: id, user_id, type, amount, source, created_at. Project: id, user_id, type, title, status, source_language, target_language, created_at, updated_at. ProjectBlock: id, project_id, order_index, text, voice_id, style_id, speed, pitch, pauses_json, active_variant_id. BlockVariant: id, block_id, provider_job_id, status, output_asset_id, settings_json. PronunciationRule: id, user_id, project_id (nullable), term, pronunciation, rule_type, locale, created_at. RenderJob: id, user_id, project_id, block_id (nullable), provider_job_id, job_type, status, error_message, started_at, completed_at. Asset: id, user_id, project_id, kind, mime_type, storage_path, duration, created_at.

**13. Backend API endpoints**

Auth: стандартная авторизация + логика под токены. User: GET /me, GET /me/subscription, GET /me/credits. Projects: GET /projects, POST /projects, GET /projects/{id}, PATCH /projects/{id}, DELETE /projects/{id}, POST /projects/{id}/duplicate. Blocks: POST /projects/{id}/blocks, PATCH /blocks/{id}, DELETE /blocks/{id}, POST /blocks/{id}/rerender, POST /blocks/{id}/variants, POST /blocks/{id}/select-variant. TTS: POST /tts/generate, POST /tts/preview. Voice changer: POST /voice-changer/upload, POST /voice-changer/convert. Dubbing: POST /dubbing/upload, POST /dubbing/start. Translation: POST /translate/text. Pronunciation: GET /pronunciation-rules, POST /pronunciation-rules, PATCH /pronunciation-rules/{id}, DELETE /pronunciation-rules/{id}, POST /pronunciation-rules/preview. Jobs: GET /jobs/{id}, GET /projects/{id}/jobs. Assets: GET /assets/{id}, POST /assets/export, DELETE /assets/{id}. Billing: POST /billing/validate-ios-purchase, GET /billing/history.

**14. Логика job processing**

Клиент отправляет запрос на создание задачи. Backend валидирует лимиты и входные данные. Backend загружает исходный файл в storage при необходимости. Backend создает RenderJob. Worker отправляет задачу в AI provider API. Backend хранит provider job id. Worker обновляет статус. После завершения файл сохраняется в storage. Клиент получает статус через polling. После успеха результат прикрепляется к проекту/блоку.

**15. Требования к безопасности**

Provider API keys хранятся только на backend, JWT или secure session tokens, secure storage токенов на iOS, signed URLs для скачивания файлов, rate limiting, audit logging для billing-операций, шифрование чувствительных данных at rest по возможности.

**16. Аналитика**

События: app_open, signup_completed, tts_started, tts_completed, voice_change_started, voice_change_completed, dubbing_started, dubbing_completed, block_rerendered, pronunciation_rule_created, export_completed, paywall_opened, purchase_completed.

**17. Push / notifications**

В v1: локальные in-app статусы обязательны, push опционально. Сценарии: dubbing complete, voice conversion complete, export ready, payment failed.

**18. QA и тестирование**

Нужно покрыть: логика работы с токенами, генерация TTS, конвертация голоса, dubbing job flow, поблочный редактор, pronunciation dictionary, export/share, покупки и восстановление, ошибки сети, пустые состояния, нехватка кредитов, долгие фоновые задачи.

**19. Артефакты на выходе от команды дизайна**

User flow map, wireframes, final UI in Figma, UI kit, clickable prototype, specs for iOS handoff.

**20. Артефакты на выходе от iOS-разработки**

Production-ready app, API integration, audio recording/playback, project editor, purchase flow, error handling, analytics integration.

**21. Артефакты на выходе от backend-разработки**

REST API, DB schema and migrations, provider integration, queue workers, file storage integration, billing validation, admin logs / monitoring basics, API documentation.

**22. Этапы работ**

1. Product/UX: утверждение feature scope, user flows, wireframes. 2. Design: UI direction, full high-fi screens, component system, prototype. 3. Backend foundation: auth, DB, storage, queue, provider integration skeleton. 4. iOS foundation: app architecture, navigation, auth, home, project list. 5. Core AI features: TTS, voice changer, dubbing, translation. 6. Advanced editing: block editor, re-render, variants, dictionary. 7. Billing / polish / QA: StoreKit, analytics, error handling, optimization, release prep.

**23. Критерии приемки MVP**

Пользователь может создать TTS-проект и экспортировать результат. Пользователь может загрузить/записать аудио и изменить голос. Пользователь может запустить dubbing для медиафайла и получить результат. Пользователь может редактировать проект блоками и пересобирать отдельные блоки. Пользователь может создать и применить pronunciation rules. Пользователь может просматривать историю проектов. Подписка/кредиты корректно ограничивают использование. Ключи provider API не находятся в приложении. Долгие задачи обрабатываются асинхронно и имеют видимый статус.