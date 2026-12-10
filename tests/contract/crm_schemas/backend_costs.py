"""Схемы страницы «Расход API» (04-api.md#backend-costs, ADR-084).

Два разных предмета в одном файле — не путать:

- `BackendDailyCostItem` — элемент ответа **БЭКА** (`GET {P}/costs/daily`, расширение
  контракта v1.3): дневная строка «дата × сырой провайдер». Ею воркер валидирует то,
  что прислал бэк.
- `BackendCostsResponse` и вложенные — ответ **CRM** (`GET /api/backend-costs`):
  агрегат по бэкам за период, а НЕ транзит дневных строк.

⛔ **`null` ≠ `0`** (ADR-072 §5, ADR-084 §1): `null` в величине означает «не измерено»,
измеренный ноль хранится и отдаётся как `0`. `value || 0` / `?? 0` / `coalesce` — и на
уровне строки, и на уровне агрегата — запрещены.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# --- Контракт БЭКА: расширение v1.3 «периодные расходы» ---


class BackendDailyCostItem(BaseModel):
    """Элемент `GET {P}/costs/daily` (modules/backend-costs § Дельта контракта v1.3).

    Поле контракта называется `date`; в схеме оно живёт под именем `cost_date` через
    `alias` — имя `date` затенило бы одноимённый тип в аннотациях, а `cost_date` ещё и
    совпадает с именем колонки хранилища.

    `spend_usd`/`requests`/`tokens` — `null` ⇒ бэк эту величину НЕ измеряет; отсутствие
    строки за `(день, провайдер)` — это измеренный НОЛЬ, а не «не измерено».
    """

    model_config = ConfigDict(populate_by_name=True)

    cost_date: dt.date = Field(alias="date")
    # СЫРОЙ ключ бэка: нормализация выполняется CRM при агрегации, а не при записи.
    provider: str = Field(min_length=1)
    spend_usd: float | None = None
    requests: int | None = None
    tokens: float | None = None


class BackendDailyCostsPage(BaseModel):
    """Страница ответа `GET {P}/costs/daily`: `{total, items}`."""

    total: int = 0
    items: list[BackendDailyCostItem] = Field(default_factory=list)


# --- Ответ CRM: GET /api/backend-costs ---

# Замороженный перечень из ПЯТИ значений (04-api.md#backend-costs). Порядок разбора —
# `no_admin_key` → `failed` → `never_polled` → `not_supported` → `ok`.
BackendCostsStatus = Literal["ok", "no_admin_key", "not_supported", "never_polled", "failed"]


class BackendCostsTotals(BaseModel):
    """KPI страницы. Считается **только** по элементам со `status = "ok"`."""

    # `null` — «ни один участвующий источник этого не измерял», НЕ ноль; провайдер вне
    # `BackendCostsResponse.providers` — тоже `null` (ADR-222 §2).
    openai_usd: float | None = None
    anthropic_usd: float | None = None
    sosana_usd: float | None = None
    kie_usd: float | None = None
    fal_usd: float | None = None
    other_usd: float | None = None
    # Сумма слагаемых провайдеров из `providers`; `null` — если непустых слагаемых нет вовсе.
    total_usd: float | None = None
    requests: int | None = None
    # `float`, а не `int`: контракт бэка объявляет поле `number`.
    tokens: float | None = None
    # Число бэков со `status = "ok"` — то есть вошедших в KPI (ячейка «Приложений»).
    backends: int = 0


class BackendCostsTeam(BaseModel):
    """Команда бэка: `account_apps.team_id` приложений с `app_code = backends.code` (ADR-222 §4)."""

    id: uuid.UUID
    name: str


class BackendCostsItem(BaseModel):
    """Строка таблицы — **на КАЖДЫЙ бэк реестра**, включая бэки без ключа и без v1.3.

    ⛔ Скрывать бэк на этой странице запрещено (ADR-084 §4): скрытая строка делает
    «расход не измерен» неотличимым от «приложения нет».
    """

    backend_id: uuid.UUID
    backend_code: str
    backend_name: str
    status: BackendCostsStatus
    # `null` при `status ≠ "ok"` ИЛИ когда бэк величину не измеряет.
    spend_usd: float | None = None
    requests: int | None = None
    tokens: float | None = None
    # Доля бэка в `totals.total_usd`, 0…100, один знак. `null` при `spend_usd = null`
    # ИЛИ `total_usd` = `null`/`0`.
    share_percent: float | None = None
    # Все команды бэка (включая вне scope актора, ADR-222 §5.3), `name ASC, id ASC`;
    # `[]` — бэк без команды.
    teams: list[BackendCostsTeam] = Field(default_factory=list)


class BackendCostsDay(BaseModel):
    """Строка таблицы режима «По дням» (ADR-088): один календарный день периода.

    Считается **только** по бэкам со `status = "ok"` — тем же множеством, что и
    `totals`. Отсюда главный инвариант ответа: сумма дневных ячеек по каждому
    провайдеру равна одноимённой ячейке `totals`, а сумма `total_usd` — `totals.total_usd`.
    Оператор, сложивший колонку «Всего», обязан получить KPI «Общий спенд».

    `null` в ячейке — «в этот день провайдера не измерял ни один покрывающий источник»,
    а НЕ ноль: UI рисует `—`. День, в который не вложил никто, в ответ не попадает
    вовсе (такие дни всегда образуют самый старый префикс периода — левее границы
    накопления, — поэтому дыр в списке не возникает).
    """

    cost_date: dt.date
    openai_usd: float | None = None
    anthropic_usd: float | None = None
    sosana_usd: float | None = None
    kie_usd: float | None = None
    fal_usd: float | None = None
    other_usd: float | None = None
    # Сумма ячеек дня провайдеров из `providers`; `null` ⇔ все они `null`.
    total_usd: float | None = None


class BackendCostsError(BaseModel):
    """Источник со `status = "failed"` — «опрашивался и не ответил» (ADR-080 §1).

    Бэк без admin-ключа и бэк без расширения v1.3 сюда не попадают НИКОГДА: их
    состояние штатное, и место ему в `status`, а не в списке сбоев.
    """

    backend_id: uuid.UUID
    backend_code: str
    backend_name: str
    message: str


class BackendCostsResponse(BaseModel):
    """Ответ 200 `GET /api/backend-costs` (04-api.md#backend-costs, полный состав)."""

    # Фактически применённый период (эхо запроса либо подставленное умолчание) —
    # клиент обязан брать период отсюда, а не полагаться на свой запрос.
    date_from: dt.date
    date_to: dt.date
    totals: BackendCostsTotals
    items: list[BackendCostsItem] = Field(default_factory=list)
    # Разбивка того же периода по дням (ADR-088) — отдаётся ВСЕГДА, отдельного
    # query-параметра нет: дни и KPI обязаны быть из одного снимка, а второй запрос
    # взял бы их из разных циклов воркера. Порядок задаёт СЕРВЕР — `cost_date` по
    # убыванию; клиент не пересортировывает.
    days: list[BackendCostsDay] = Field(default_factory=list)
    # Применённый набор провайдеров в каноническом порядке (`PROVIDER_KEYS`, ADR-222 §2);
    # без фильтра — все шесть.
    providers: list[str] = Field(default_factory=list)
    errors: list[BackendCostsError] = Field(default_factory=list)
    # Сумма неполна (формула — ADR-084 §4). UI обязан показать флаг, иначе неполная
    # сумма читается как полная.
    partial: bool = False
    # MAX(covered_from) по источникам с `daily_costs_supported = true`; `null` — не
    # собран ни один. Честный ответ для агрегата — самая ПОЗДНЯЯ граница.
    covered_from: dt.date | None = None
    # MIN(refreshed_at) по СОБРАННЫМ источникам; `null` — не собран ни один.
    refreshed_at: dt.datetime | None = None


__all__ = [
    "BackendCostsDay",
    "BackendCostsError",
    "BackendCostsItem",
    "BackendCostsResponse",
    "BackendCostsStatus",
    "BackendCostsTeam",
    "BackendCostsTotals",
    "BackendDailyCostItem",
    "BackendDailyCostsPage",
]
