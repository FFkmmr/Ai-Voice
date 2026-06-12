# =============================================================================
# test_basic.ps1 — базовые запросы к AI Voice API (аккаунт, голоса, проекты)
#
# Запуск: .\test_basic.ps1
# Требует: uvicorn запущен на http://localhost:8000
#          (cd d:\Projects\Elisei\Ai-Voice && uvicorn app.main:app --reload)
# =============================================================================

$BASE = "http://localhost:8000/v1"
$USER_ID = [System.Guid]::NewGuid().ToString()   # новый UUID каждый запуск

function Show-Section($title) {
    Write-Host "`n$("=" * 60)" -ForegroundColor Cyan
    Write-Host "  $title" -ForegroundColor Cyan
    Write-Host $("=" * 60) -ForegroundColor Cyan
}

function Invoke-API($method, $path, $body = $null, $token = $null, $label = "") {
    $uri = "$BASE$path"
    $headers = @{ "Content-Type" = "application/json" }
    if ($token) { $headers["Authorization"] = "Bearer $token" }

    Write-Host "`n>>> $method $path" -ForegroundColor Yellow
    if ($label) { Write-Host "    ($label)" -ForegroundColor DarkGray }

    try {
        $params = @{ Method = $method; Uri = $uri; Headers = $headers; ErrorAction = "Stop" }
        if ($body) { $params["Body"] = ($body | ConvertTo-Json -Depth 10) }
        $resp = Invoke-RestMethod @params
        Write-Host "    STATUS: OK" -ForegroundColor Green
        $resp | ConvertTo-Json -Depth 10 | Write-Host
        return $resp
    } catch {
        $status = $_.Exception.Response.StatusCode.value__
        Write-Host "    STATUS: $status" -ForegroundColor Red
        try {
            $stream = $_.Exception.Response.GetResponseStream()
            $reader = [System.IO.StreamReader]::new($stream)
            Write-Host ($reader.ReadToEnd())
        } catch {}
        return $null
    }
}

# =============================================================================
# 1. РЕГИСТРАЦИЯ
# =============================================================================
Show-Section "1. РЕГИСТРАЦИЯ (POST /auth/register)"
Write-Host "  user_id: $USER_ID" -ForegroundColor DarkGray
Write-Host @"
  Ожидаемый результат:
    access_token  — JWT строка (~500 chars)
    refresh_token — opaque строка
    expires_in    — 3600
    is_new_user   — true
"@ -ForegroundColor DarkGray

$auth = Invoke-API "POST" "/auth/register" @{ user_id = $USER_ID } -label "Новый пользователь"
if (-not $auth) { Write-Host "СТОП: регистрация не прошла" -ForegroundColor Red; exit 1 }
$TOKEN = $auth.access_token
$REFRESH = $auth.refresh_token

# =============================================================================
# 2. ПОВТОРНАЯ РЕГИСТРАЦИЯ (идемпотентность)
# =============================================================================
Show-Section "2. ПОВТОРНАЯ РЕГИСТРАЦИЯ — идемпотентность"
Write-Host @"
  Ожидаемый результат:
    is_new_user — false (тот же user_id, новые токены)
"@ -ForegroundColor DarkGray
Invoke-API "POST" "/auth/register" @{ user_id = $USER_ID } -label "Повтор с тем же user_id"

# =============================================================================
# 3. ПРОФИЛЬ
# =============================================================================
Show-Section "3. ПРОФИЛЬ (GET /me)"
Write-Host @"
  Ожидаемый результат:
    id            — тот же UUID что передали при регистрации
    email         — null
    auth_provider — "device"
"@ -ForegroundColor DarkGray
Invoke-API "GET" "/me" -token $TOKEN

# =============================================================================
# 4. ПОДПИСКА
# =============================================================================
Show-Section "4. ПОДПИСКА (GET /me/subscription)"
Write-Host @"
  Ожидаемый результат:
    plan           — "free"
    status         — "active"
    renew_at       — null
    premium_voices — false
"@ -ForegroundColor DarkGray
Invoke-API "GET" "/me/subscription" -token $TOKEN

# =============================================================================
# 5. БАЛАНС КРЕДИТОВ
# =============================================================================
Show-Section "5. БАЛАНС КРЕДИТОВ (GET /me/credits)"
Write-Host @"
  Ожидаемый результат:
    balance   — 60   (signup grant)
    held      — 0
    available — 60
    monthly_grant — null (free план)
"@ -ForegroundColor DarkGray
Invoke-API "GET" "/me/credits" -token $TOKEN

# =============================================================================
# 6. КАТАЛОГ ГОЛОСОВ
# =============================================================================
Show-Section "6. КАТАЛОГ ГОЛОСОВ (GET /voices)"
Write-Host @"
  Ожидаемый результат:
    voices    — массив объектов (Natalie, Ken, Alisa, ...)
    languages — ["en", "ru", ...]
    Поля каждого голоса: id, name, language, locale, gender,
                         styles, is_premium, supported_features
    provider_voice_id — НЕ возвращается
"@ -ForegroundColor DarkGray
$voices = Invoke-API "GET" "/voices" -token $TOKEN
$VOICE_ID = $voices.voices[0].id
Write-Host "  -> Первый голос: $($voices.voices[0].name) ($($voices.voices[0].language)) id=$VOICE_ID" -ForegroundColor Magenta

# Фильтр по фиче
Write-Host "`n>>> GET /voices?feature=tts  (только TTS-голоса)" -ForegroundColor Yellow
Invoke-API "GET" "/voices?feature=tts" -token $TOKEN | Out-Null

# =============================================================================
# 7. СПИСОК ПРОЕКТОВ (пустой)
# =============================================================================
Show-Section "7. СПИСОК ПРОЕКТОВ (GET /projects)"
Write-Host @"
  Ожидаемый результат:
    projects   — [] (новый аккаунт, проектов нет)
    next_cursor — null
"@ -ForegroundColor DarkGray
Invoke-API "GET" "/projects" -token $TOKEN

# =============================================================================
# 8. СОЗДАНИЕ ПРОЕКТА
# =============================================================================
Show-Section "8. СОЗДАНИЕ TTS-ПРОЕКТА (POST /projects)"
Write-Host @"
  Ожидаемый результат:
    type   — "tts"
    status — "draft"
    blocks — []
"@ -ForegroundColor DarkGray
$project = Invoke-API "POST" "/projects" @{
    type            = "tts"
    title           = "Test Project"
    source_language = "en"
} -token $TOKEN
$PROJECT_ID = $project.id

# =============================================================================
# 9. ПАТЧ ПРОЕКТА
# =============================================================================
Show-Section "9. ОБНОВЛЕНИЕ ПРОЕКТА (PATCH /projects/{id})"
Write-Host @"
  Ожидаемый результат:
    title       — "Renamed Project"
    is_favorite — true
"@ -ForegroundColor DarkGray
Invoke-API "PATCH" "/projects/$PROJECT_ID" @{
    title       = "Renamed Project"
    is_favorite = $true
} -token $TOKEN

# =============================================================================
# 10. ПОЛУЧЕНИЕ ПРОЕКТА
# =============================================================================
Show-Section "10. ПОЛУЧЕНИЕ ПРОЕКТА (GET /projects/{id})"
Write-Host @"
  Ожидаемый результат:
    title       — "Renamed Project"
    is_favorite — true
    blocks      — []
"@ -ForegroundColor DarkGray
Invoke-API "GET" "/projects/$PROJECT_ID" -token $TOKEN

# =============================================================================
# 11. ДОБАВЛЕНИЕ БЛОКА
# =============================================================================
Show-Section "11. ДОБАВЛЕНИЕ БЛОКА (POST /projects/{id}/blocks)"
Write-Host @"
  Ожидаемый результат:
    text         — "Hello world."
    is_stale     — false
    active_variant_id — null (генерация не запущена)
    variants     — []
"@ -ForegroundColor DarkGray
$block = Invoke-API "POST" "/projects/$PROJECT_ID/blocks" @{
    text     = "Hello world."
    voice_id = $VOICE_ID
    speed    = 1.0
    pitch    = 0
} -token $TOKEN
$BLOCK_ID = $block.id

# Второй блок
$block2 = Invoke-API "POST" "/projects/$PROJECT_ID/blocks" @{
    text     = "Second sentence here."
    voice_id = $VOICE_ID
} -token $TOKEN -label "Второй блок"
$BLOCK2_ID = $block2.id

# =============================================================================
# 12. ПАТЧ БЛОКА
# =============================================================================
Show-Section "12. РЕДАКТИРОВАНИЕ БЛОКА (PATCH /blocks/{id})"
Write-Host @"
  Ожидаемый результат:
    text     — "Hello world, updated."
    is_stale — false (нет активного варианта — stale не считается)
"@ -ForegroundColor DarkGray
Invoke-API "PATCH" "/blocks/$BLOCK_ID" @{ text = "Hello world, updated." } -token $TOKEN

# =============================================================================
# 13. REORDER БЛОКОВ
# =============================================================================
Show-Section "13. REORDER БЛОКОВ (POST /projects/{id}/blocks/reorder)"
Write-Host @"
  Ожидаемый результат:
    blocks[0].id — $BLOCK2_ID  (поменяли местами)
    blocks[1].id — $BLOCK_ID
"@ -ForegroundColor DarkGray
Invoke-API "POST" "/projects/$PROJECT_ID/blocks/reorder" @{
    block_ids = @($BLOCK2_ID, $BLOCK_ID)
} -token $TOKEN

# =============================================================================
# 14. ИСТОРИЯ БИЛЛИНГА
# =============================================================================
Show-Section "14. ИСТОРИЯ БИЛЛИНГА (GET /billing/history)"
Write-Host @"
  Ожидаемый результат:
    entries[0].type   — "grant"
    entries[0].amount — 60
    entries[0].source — "signup_bonus"
"@ -ForegroundColor DarkGray
Invoke-API "GET" "/billing/history" -token $TOKEN

# =============================================================================
# 15. ПРАВИЛА ПРОИЗНОШЕНИЯ
# =============================================================================
Show-Section "15. ПРАВИЛА ПРОИЗНОШЕНИЯ (POST + GET /pronunciation-rules)"
Write-Host @"
  Ожидаемый результат (POST):
    term          — "GitHub"
    pronunciation — "Гитхаб"
    rule_type     — "brand"
"@ -ForegroundColor DarkGray
$rule = Invoke-API "POST" "/pronunciation-rules" @{
    term          = "GitHub"
    pronunciation = "Гитхаб"
    rule_type     = "brand"
    locale        = "ru"
    project_id    = $null
} -token $TOKEN

Invoke-API "GET" "/pronunciation-rules" -token $TOKEN -label "Список глобальных правил"

# =============================================================================
# 16. REFRESH TOKEN
# =============================================================================
Show-Section "16. ОБНОВЛЕНИЕ ТОКЕНОВ (POST /auth/refresh)"
Write-Host @"
  Ожидаемый результат:
    access_token  — новый JWT
    refresh_token — новый opaque (старый инвалидирован)
"@ -ForegroundColor DarkGray
$newAuth = Invoke-API "POST" "/auth/refresh" @{ refresh_token = $REFRESH }
if ($newAuth) { $TOKEN = $newAuth.access_token }

# =============================================================================
# 17. LOGOUT
# =============================================================================
Show-Section "17. LOGOUT (POST /auth/logout)"
Write-Host @"
  Ожидаемый результат:
    HTTP 204 No Content
"@ -ForegroundColor DarkGray
Invoke-API "POST" "/auth/logout" -token $TOKEN

Write-Host "`n$("=" * 60)" -ForegroundColor Green
Write-Host "  ГОТОВО: базовые запросы выполнены" -ForegroundColor Green
Write-Host $("=" * 60) -ForegroundColor Green
