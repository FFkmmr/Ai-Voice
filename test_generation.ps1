# =============================================================================
# test_generation.ps1 — запросы к генерирующим эндпоинтам (TTS, Voice Changer,
#                        Dubbing, Translation). Скачивает результат в папку.
#
# Запуск: .\test_generation.ps1
# Требует: uvicorn запущен на http://localhost:8000
#          FAL_API_KEY в .env (или убрать — будет MockProvider с WAV-тонами)
#
# Результаты сохраняются в .\test_output\
# =============================================================================

$BASE    = "http://localhost:8000/v1"
$OUT_DIR = "$PSScriptRoot\test_output"
$USER_ID = [System.Guid]::NewGuid().ToString()

New-Item -ItemType Directory -Force -Path $OUT_DIR | Out-Null

function Show-Section($title) {
    Write-Host "`n$("=" * 60)" -ForegroundColor Cyan
    Write-Host "  $title" -ForegroundColor Cyan
    Write-Host $("=" * 60) -ForegroundColor Cyan
}

function Invoke-API($method, $path, $body = $null, $token = $null, $label = "") {
    $uri = "$BASE$path"
    $headers = @{ "Content-Type" = "application/json" }
    if ($token) { $headers["Authorization"] = "Bearer $token" }

    if ($label) { Write-Host "`n>>> $method $path  ($label)" -ForegroundColor Yellow }
    else        { Write-Host "`n>>> $method $path" -ForegroundColor Yellow }

    try {
        $params = @{ Method = $method; Uri = $uri; Headers = $headers; ErrorAction = "Stop" }
        if ($body) { $params["Body"] = ($body | ConvertTo-Json -Depth 10) }
        $resp = Invoke-RestMethod @params
        Write-Host "    STATUS: OK" -ForegroundColor Green
        $resp | ConvertTo-Json -Depth 6 | Write-Host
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

function Wait-Job($jobId, $token, $intervalSec = 2, $maxWaitSec = 120) {
    Write-Host "  Polling job $jobId ..." -ForegroundColor DarkGray
    $elapsed = 0
    while ($elapsed -lt $maxWaitSec) {
        Start-Sleep -Seconds $intervalSec
        $elapsed += $intervalSec
        $j = Invoke-API "GET" "/jobs/$jobId" -token $token -label "poll ${elapsed}s"
        if ($j -and $j.status -in @("completed", "failed")) { return $j }
    }
    Write-Host "  TIMEOUT ждали ${maxWaitSec}s" -ForegroundColor Red
    return $null
}

function Download-Asset($url, $filename) {
    $path = Join-Path $OUT_DIR $filename
    Write-Host "  Скачиваю -> $path" -ForegroundColor Magenta
    try {
        Invoke-WebRequest -Uri $url -OutFile $path -ErrorAction Stop
        $size = (Get-Item $path).Length
        Write-Host "  OK: $filename ($size bytes)" -ForegroundColor Green
        Write-Host "  Открыть: start `"$path`"" -ForegroundColor DarkGray
        return $path
    } catch {
        Write-Host "  Ошибка скачивания: $_" -ForegroundColor Red
        return $null
    }
}

# =============================================================================
# SETUP: регистрация + получение голоса
# =============================================================================
Show-Section "SETUP: регистрация"
$auth = Invoke-API "POST" "/auth/register" @{ user_id = $USER_ID }
if (-not $auth) { Write-Host "СТОП: регистрация не прошла" -ForegroundColor Red; exit 1 }
$TOKEN = $auth.access_token
Write-Host "  Token OK, user_id: $USER_ID" -ForegroundColor Green

$voices = Invoke-API "GET" "/voices" -token $TOKEN
$VOICE_ID    = $voices.voices[0].id
$VOICE_NAME  = $voices.voices[0].name
$VOICE_LANG  = $voices.voices[0].language
Write-Host "  Голос: $VOICE_NAME ($VOICE_LANG) id=$VOICE_ID" -ForegroundColor Magenta

# =============================================================================
# 1. ПЕРЕВОД ТЕКСТА (синхронный, без job'а)
# =============================================================================
Show-Section "1. ПЕРЕВОД (POST /translate/text)"
Write-Host @"
  Ожидаемый результат:
    translated_text         — текст на испанском
    detected_source_language — "en"
    target_language          — "es"
  (MockProvider: текст с префиксом [es]; FalProvider: реальный перевод)
"@ -ForegroundColor DarkGray

Invoke-API "POST" "/translate/text" @{
    text            = "Welcome to the show. Today we talk about AI voices."
    source_language = "en"
    target_language = "ru"
} -token $TOKEN

# =============================================================================
# 2. TTS PREVIEW (бесплатно, ассет живёт 24ч)
# =============================================================================
Show-Section "2. TTS PREVIEW (POST /tts/preview)"
Write-Host @"
  Ожидаемый результат:
    job.job_type — "tts_preview"
    job.status   — "queued" (затем completed)
    output_asset.download_url — ссылка на WAV/MP3
  Файл: test_output\preview.wav
"@ -ForegroundColor DarkGray

$prev = Invoke-API "POST" "/tts/preview" @{
    text     = "Hello, this is a preview."
    voice_id = $VOICE_ID
    speed    = 1.0
    pitch    = 0
} -token $TOKEN

if ($prev) {
    $done = Wait-Job $prev.job.id $TOKEN
    if ($done -and $done.status -eq "completed" -and $done.output_asset) {
        Download-Asset $done.output_asset.download_url "preview.wav"
        Write-Host "  Длительность: $($done.output_asset.duration) сек" -ForegroundColor Green
    } elseif ($done) {
        Write-Host "  Job failed: $($done.error.message)" -ForegroundColor Red
    }
}

# =============================================================================
# 3. TTS GENERATE — создаёт проект + блок + job
# =============================================================================
Show-Section "3. TTS GENERATE (POST /tts/generate)"
Write-Host @"
  Ожидаемый результат:
    project_id, block_id, variant_id — UUIDs нового проекта
    job.job_type  — "tts"
    credits_held  — ~4 (ceil(60 chars / 15))
  После завершения:
    job.status           — "completed"
    job.credits_charged  — фактические секунды
    output_asset.kind    — "output_audio"
    output_asset.download_url — ссылка на файл
  Файл: test_output\tts_output.wav
"@ -ForegroundColor DarkGray

$gen = Invoke-API "POST" "/tts/generate" @{
    text     = "Welcome to the show. Today we talk about artificial intelligence and voice synthesis."
    voice_id = $VOICE_ID
    speed    = 1.0
    pitch    = 0
    language = "en"
    title    = "AI Test Episode"
} -token $TOKEN

$TTS_PROJECT_ID = $gen.project_id
$TTS_BLOCK_ID   = $gen.block_id

if ($gen) {
    Write-Host "  credits_held: $($gen.credits_held)" -ForegroundColor Magenta
    $done = Wait-Job $gen.job.id $TOKEN
    if ($done -and $done.status -eq "completed" -and $done.output_asset) {
        Write-Host "  credits_charged: $($done.credits_charged)" -ForegroundColor Magenta
        Write-Host "  duration: $($done.output_asset.duration) сек" -ForegroundColor Magenta
        Download-Asset $done.output_asset.download_url "tts_output.wav"
    } elseif ($done) {
        Write-Host "  Job failed: $($done.error.message)" -ForegroundColor Red
    }
}

# =============================================================================
# 4. BLOCK RERENDER — перегенерировать блок с новыми настройками
# =============================================================================
Show-Section "4. BLOCK RERENDER (POST /blocks/{id}/rerender)"
Write-Host @"
  Ожидаемый результат:
    job.job_type — "block_render"
    По завершении вариант становится активным автоматически
  Файл: test_output\block_rerender.wav
"@ -ForegroundColor DarkGray

if ($TTS_BLOCK_ID) {
    # сначала меняем текст, чтобы блок стал stale
    Invoke-API "PATCH" "/blocks/$TTS_BLOCK_ID" @{
        text  = "This is the updated text for re-rendering."
        speed = 1.2
    } -token $TOKEN -label "PATCH блока (делаем stale)"

    $rr = Invoke-API "POST" "/blocks/$TTS_BLOCK_ID/rerender" -token $TOKEN
    if ($rr) {
        $done = Wait-Job $rr.job.id $TOKEN
        if ($done -and $done.status -eq "completed" -and $done.output_asset) {
            Download-Asset $done.output_asset.download_url "block_rerender.wav"
        } elseif ($done) {
            Write-Host "  Job failed: $($done.error.message)" -ForegroundColor Red
        }
    }
}

# =============================================================================
# 5. PROJECT RENDER — склейка всех блоков (бесплатно)
# =============================================================================
Show-Section "5. PROJECT RENDER (POST /projects/{id}/render)"
Write-Host @"
  Ожидаемый результат:
    job.job_type  — "project_render"
    credits_held  — 0 (бесплатно, это локальная склейка)
  Файл: test_output\project_render.wav
"@ -ForegroundColor DarkGray

if ($TTS_PROJECT_ID) {
    $pr = Invoke-API "POST" "/projects/$TTS_PROJECT_ID/render" @{ force = $false } -token $TOKEN
    if ($pr) {
        $done = Wait-Job $pr.job.id $TOKEN
        if ($done -and $done.status -eq "completed" -and $done.output_asset) {
            Download-Asset $done.output_asset.download_url "project_render.wav"
        } elseif ($done) {
            Write-Host "  Job failed: $($done.error.code) — $($done.error.message)" -ForegroundColor Red
        }
    }
}

# =============================================================================
# 6. VOICE CHANGER — upload + convert
# =============================================================================
Show-Section "6. VOICE CHANGER (upload -> convert)"

# Для теста нужен исходный файл. Берём WAV из test_output если есть, иначе пропускаем.
$srcFile = Join-Path $OUT_DIR "tts_output.wav"
if (Test-Path $srcFile) {
    Write-Host @"
  Ожидаемый результат:
    upload: asset_id + upload_url (presigned PUT)
    convert: project_id + job (voice_change)
    credits_held — длительность исходника в сек
  Файл: test_output\voice_changed.wav
"@ -ForegroundColor DarkGray

    # Шаг 1: получить presigned upload URL
    $fileBytes = [System.IO.File]::ReadAllBytes($srcFile)
    $upload = Invoke-API "POST" "/voice-changer/upload" @{
        filename   = "source.wav"
        mime_type  = "audio/wav"
        size_bytes = $fileBytes.Length
    } -token $TOKEN

    if ($upload) {
        Write-Host "  upload_url получен, загружаю файл..." -ForegroundColor DarkGray

        # Шаг 2: PUT файла на upload_url
        try {
            Invoke-WebRequest -Method Put -Uri $upload.upload_url `
                -Body $fileBytes `
                -ContentType "audio/wav" `
                -ErrorAction Stop | Out-Null
            Write-Host "  PUT OK" -ForegroundColor Green
        } catch {
            Write-Host "  PUT failed: $_" -ForegroundColor Red
        }

        # Шаг 3: запустить конвертацию
        $conv = Invoke-API "POST" "/voice-changer/convert" @{
            asset_id = $upload.asset_id
            voice_id = $VOICE_ID
            title    = "Voice changed test"
        } -token $TOKEN

        if ($conv) {
            Write-Host "  credits_held: $($conv.credits_held)" -ForegroundColor Magenta
            $done = Wait-Job $conv.job.id $TOKEN -intervalSec 3 -maxWaitSec 180
            if ($done -and $done.status -eq "completed" -and $done.output_asset) {
                Download-Asset $done.output_asset.download_url "voice_changed.wav"
            } elseif ($done) {
                Write-Host "  Job failed: $($done.error.message)" -ForegroundColor Red
            }
        }
    }
} else {
    Write-Host "  ПРОПУЩЕНО: нет исходного файла $srcFile" -ForegroundColor Yellow
    Write-Host "  Запусти скрипт ещё раз после того как TTS generate отработает" -ForegroundColor Yellow
}

# =============================================================================
# 7. DUBBING — upload + start
# =============================================================================
Show-Section "7. DUBBING (upload -> start)"

if (Test-Path $srcFile) {
    Write-Host @"
  Ожидаемый результат:
    upload: asset_id + upload_url
    start:  project_id + job (dubbing), poll_interval_sec = 10
    credits_held — длительность × 2
  MockProvider: вернёт WAV-тон той же длительности
  FalProvider:  дублированный аудио на target_language
  Файл: test_output\dubbed.wav  (или dubbed.mp4 для видео)
"@ -ForegroundColor DarkGray

    $fileBytes = [System.IO.File]::ReadAllBytes($srcFile)
    $dubUpload = Invoke-API "POST" "/dubbing/upload" @{
        filename   = "source.wav"
        mime_type  = "audio/wav"
        size_bytes = $fileBytes.Length
    } -token $TOKEN

    if ($dubUpload) {
        try {
            Invoke-WebRequest -Method Put -Uri $dubUpload.upload_url `
                -Body $fileBytes `
                -ContentType "audio/wav" `
                -ErrorAction Stop | Out-Null
            Write-Host "  PUT OK" -ForegroundColor Green
        } catch {
            Write-Host "  PUT failed: $_" -ForegroundColor Red
        }

        $dub = Invoke-API "POST" "/dubbing/start" @{
            asset_id        = $dubUpload.asset_id
            source_language = "en"
            target_language = "es"
            voice_id        = $null
            title           = "Dubbing test EN->ES"
        } -token $TOKEN

        if ($dub) {
            Write-Host "  credits_held: $($dub.credits_held)" -ForegroundColor Magenta
            $done = Wait-Job $dub.job.id $TOKEN -intervalSec 10 -maxWaitSec 600
            if ($done -and $done.status -eq "completed" -and $done.output_asset) {
                $ext = if ($done.output_asset.mime_type -eq "video/mp4") { "mp4" } else { "wav" }
                Download-Asset $done.output_asset.download_url "dubbed.$ext"
            } elseif ($done) {
                Write-Host "  Job failed: $($done.error.message)" -ForegroundColor Red
            }
        }
    }
} else {
    Write-Host "  ПРОПУЩЕНО: нет исходного файла $srcFile" -ForegroundColor Yellow
}

# =============================================================================
# 8. EXPORT (WAV -> MP3)
# =============================================================================
Show-Section "8. EXPORT (POST /assets/export)"
Write-Host @"
  Ожидаемый результат:
    Если WAV -> MP3: 202 + export job
    Если формат совпадает: 200 + прямой download_url
  Требует ffmpeg в PATH для конвертации
  Файл: test_output\exported.mp3
"@ -ForegroundColor DarkGray

# Берём output_asset_id из TTS проекта
if ($TTS_PROJECT_ID) {
    $proj = Invoke-API "GET" "/projects/$TTS_PROJECT_ID" -token $TOKEN
    $assetId = $proj.output_asset_id
    if ($assetId) {
        $exp = Invoke-API "POST" "/assets/export" @{
            asset_id = $assetId
            format   = "mp3"
        } -token $TOKEN

        if ($exp -and $exp.download_url) {
            # 200 — тот же формат, прямая ссылка
            Download-Asset $exp.download_url "exported_direct.wav"
        } elseif ($exp -and $exp.job) {
            # 202 — запущена конвертация
            $done = Wait-Job $exp.job.id $TOKEN
            if ($done -and $done.status -eq "completed" -and $done.output_asset) {
                Download-Asset $done.output_asset.download_url "exported.mp3"
            }
        }
    } else {
        Write-Host "  output_asset_id не готов — запусти project render сначала" -ForegroundColor Yellow
    }
}

# =============================================================================
# 9. PRONUNCIATION PREVIEW
# =============================================================================
Show-Section "9. PRONUNCIATION PREVIEW (POST /pronunciation-rules/preview)"
Write-Host @"
  Ожидаемый результат:
    job.job_type — "pronunciation_preview"
    Озвучка фразы 'Загрузите код на GitHub.' с заменой GitHub -> Гитхаб
  Файл: test_output\pronunciation_preview.wav
"@ -ForegroundColor DarkGray

$pp = Invoke-API "POST" "/pronunciation-rules/preview" @{
    term          = "GitHub"
    pronunciation = "Гитхаб"
    locale        = "ru"
    voice_id      = $VOICE_ID
    sample_text   = "Upload your code to GitHub today."
} -token $TOKEN

if ($pp) {
    $done = Wait-Job $pp.job.id $TOKEN
    if ($done -and $done.status -eq "completed" -and $done.output_asset) {
        Download-Asset $done.output_asset.download_url "pronunciation_preview.wav"
    }
}

# =============================================================================
# ИТОГ
# =============================================================================
Write-Host "`n$("=" * 60)" -ForegroundColor Green
Write-Host "  ГОТОВО. Результаты в: $OUT_DIR" -ForegroundColor Green
Write-Host $("=" * 60) -ForegroundColor Green
Write-Host ""
Get-ChildItem $OUT_DIR -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Host "  $($_.Name)  ($($_.Length) bytes)" -ForegroundColor Magenta
}
Write-Host ""
Write-Host "  Открыть папку: start `"$OUT_DIR`"" -ForegroundColor DarkGray
