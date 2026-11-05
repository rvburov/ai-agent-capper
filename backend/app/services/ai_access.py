"""Доступ к Claude: можно ли запустить анализ, резерв бюджета, проверка перед каждым
вызовом и предупреждения о расходе (Р7, Р9, Р12, Р13).

Источник правды о деньгах — agent_runs.cost_usd в базе. Расход месяца считается по UTC
(как в кабинете администратора), «анализов в день» — по календарному дню в поясе
участника: анализы на ключе администратора по analyses.started_at. started_at ставится
при первом запуске, а после запусков на своем ключе — при первом перезапуске на ключе
администратора; повторный запуск на нем started_at не меняет и второй раз не считается.
Проверки (eval и теневые прогоны shadow) идут из своего бюджета
(app_settings.eval_budget_usd) и в расход месяца не входят.

Резерв: при запуске анализа в analyses.budget_reserved_usd пишется расход анализа плюс
оценка запуска. Пока анализ в работе (ANALYSIS_ACTIVE_STATUSES), неизрасходованная часть
резерва (резерв минус analyses.cost_usd) считается занятой: параллельные анализы не
превышают лимит. Резерв берется под FOR UPDATE (users → app_settings → ai_limits →
analyses — один порядок во всех функциях), commit — за вызывающим вместе со сменой
статуса анализа.

Порядок причин отказа — как в макете (mockup/js/data.js, access): свой ключ — нет ключа,
дороже своего потолка; ключ администратора — пауза, анализы на сегодня, дороже потолка
анализа, лимит месяца, общий бюджет; затем нет ключа администратора и нет цены модели.
У администратора на ключе администратора нет личных лимитов (как в макете), но потолок
анализа (per_analysis_hard_usd) действует.

Перед каждым вызовом (fit_call) худший случай вызова плюс худший случай уже идущих вызовов
этого анализа должен поместиться в потолок анализа, лимит месяца и общий бюджет. Не
помещается только из-за своих вызовов в полете — вызов ждет их конца; не помещается и
без них — max_tokens оценки матча урезается до остатка, но не ниже analysis_min_tokens.
Лимит месяца и общий бюджет до запуска проверяются той же мерой (launch_need_usd):
свободной должна быть оценка шагов до последнего вызова Opus плюс худший случай самого
маленького допустимого вызова Opus (около $0,16). Иначе анализ запускался, платил за
новости и останавливался на вызове Opus.
"""

import calendar
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.batches import reserved_usd
from app.agent.config import AgentConfig, default_per_analysis, load_agent_config
from app.agent.errors import ClaudeStepError
from app.agent.provider_search import news_call_budget
from app.agent.providers import ProviderId, provider_id
from app.agent.runs import max_tokens_within, worst_case_usd
from app.core.errors import AppError
from app.db.models import (
    ANALYSIS_ACTIVE_STATUSES,
    DEFAULT_TZ,
    AgentRun,
    AiLimit,
    Analysis,
    AppSettings,
    ModelPrice,
    Notification,
    User,
    UserSecret,
)
from app.services.admin_users import CHECK_RUN_KINDS, month_start
from app.services.app_settings import SETTINGS_ROW_ID
from app.services.check_runs import month_budget
from app.services.claude_key import SECRET_KIND
from app.services.notifications import notify
from app.services.sessions import utcnow

ACCESS_REASONS = (
    "ai.no_own_key",
    "ai.own_cap",
    "ai.paused",
    "ai.daily_limit",
    "ai.analysis_cap",
    "ai.monthly_limit",
    "ai.budget_exhausted",
    "ai.no_admin_key",
    "ai.no_price",
)
# Пакеты Batch, которые платит общий бюджет ключа администратора (а не бюджет проверок)
SHARED_BATCH_KINDS = ("postmortem",)
# Статус ответа API при отказе в запуске: запрос верный, но состояние лимитов не дает
ACCESS_STATUS = 409
CENT = Decimal("0.01")
ESTIMATE_STEP = Decimal("0.0001")
ZERO = Decimal(0)
# Куда ведут уведомления о расходе: участнику — «Личный кабинет → Ключ Claude» (лимит и
# расход), администратору — «Администрирование → Ключ и бюджет»: к лимитам участников или
# к общему бюджету. Экраны «ИИ и расходы» и «Расход ИИ» — этап 4, пока там заглушки
MEMBER_LIMIT_LINK = "/profile/key"
ADMIN_LIMITS_LINK = "/admin/key#adm-limits"
ADMIN_BUDGET_LINK = "/admin/key"
# pg_advisory_xact_lock: предупреждения о расходе не дублируются параллельными анализами
AI_ALERTS_LOCK = 0x61695F616C657274  # "ai_alert"


def usd_text(value: Decimal) -> str:
    """Сумма в долларах для текста уведомления или ошибки: 8,40."""
    return f"{value.quantize(CENT):.2f}".replace(".", ",")


@dataclass(frozen=True)
class Limits:
    """Лимиты участника на ключе администратора (строка ai_limits или значения по
    умолчанию из app_settings, если строки нет)."""

    monthly_usd: Decimal
    daily_analyses: int
    per_analysis_usd: Decimal
    paused: bool
    own_per_analysis_usd: Decimal
    return_requested_at: datetime | None


@dataclass(frozen=True)
class Access:
    """Состояние доступа участника к Claude и причина отказа (None — можно).

    mode — режим участника (shared, own), key_source — чей ключ платит (admin, own).
    spent_month_usd — расход за месяц (UTC) на ключе этого режима, reserved_usd —
    занятый резерв активных анализов участника на ключе администратора.
    monthly_limit_usd, daily_limit — пусто, если личных лимитов нет (свой ключ,
    администратор). budget_* — общий бюджет ключа администратора (пусто на своем ключе).
    """

    mode: str
    key_source: str
    has_key: bool
    key_last4: str | None
    monthly_limit_usd: Decimal | None
    spent_month_usd: Decimal
    reserved_usd: Decimal
    daily_limit: int | None
    analyses_today: int
    cap_usd: Decimal
    soft_cap_usd: Decimal
    paused: bool
    budget_usd: Decimal | None
    budget_spent_usd: Decimal | None
    budget_reserved_usd: Decimal | None
    estimate_usd: Decimal | None
    return_requested_at: datetime | None
    reason: str | None
    reason_params: dict[str, Any]

    @property
    def allowed(self) -> bool:
        return self.reason is None

    @property
    def left_month_usd(self) -> Decimal | None:
        if self.monthly_limit_usd is None:
            return None
        return max(ZERO, self.monthly_limit_usd - self.spent_month_usd - self.reserved_usd)

    @property
    def budget_left_usd(self) -> Decimal | None:
        if self.budget_usd is None or self.budget_spent_usd is None:
            return None
        reserved = self.budget_reserved_usd or ZERO
        return max(ZERO, self.budget_usd - self.budget_spent_usd - reserved)


@dataclass(frozen=True)
class Reservation:
    """Итог резерва при запуске анализа."""

    key_source: str
    reserved_usd: Decimal
    cap_usd: Decimal
    estimate_usd: Decimal
    started_at: datetime
    access: Access


@dataclass(frozen=True)
class BudgetOverview:
    """Общий бюджет ключа администратора на месяц (UTC). forecast_usd — прогноз на конец
    месяца по темпу (как в макете: участник на 100% лимита и на паузе дальше не тратит).
    members_limits_usd — сумма месячных лимитов активных участников на ключе
    администратора. eval_* — отдельный бюджет проверок."""

    month_start: datetime
    days_in_month: int
    days_left: int
    budget_usd: Decimal
    spent_usd: Decimal
    reserved_usd: Decimal
    left_usd: Decimal
    forecast_usd: Decimal
    members_limits_usd: Decimal
    alert_pct: int
    eval_budget_usd: Decimal
    eval_spent_usd: Decimal


# --- чтение ---


def _day_start(now: datetime, tz_name: str) -> datetime:
    """Начало календарного дня в поясе участника (для «анализов в день»)."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo(DEFAULT_TZ)
    local = now.astimezone(tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _month_runs(now: datetime) -> ColumnElement[bool]:
    """Вызовы на ключе администратора за месяц, без проверок (eval, shadow)."""
    return and_(
        AgentRun.key_source == "admin",
        AgentRun.created_at >= month_start(now),
        AgentRun.kind.not_in(CHECK_RUN_KINDS),
    )


def _outstanding() -> ColumnElement[Decimal]:
    """Неизрасходованная часть резерва анализа."""
    return func.greatest(Analysis.budget_reserved_usd - Analysis.cost_usd, 0)


async def _sum(db: AsyncSession, stmt: Any) -> Decimal:
    value = await db.scalar(stmt)
    return Decimal(value or 0)


async def member_spent(
    db: AsyncSession, user_id: int, now: datetime, *, key_source: str = "admin"
) -> Decimal:
    """Расход участника за месяц на ключе key_source (без проверок)."""
    stmt = select(func.sum(AgentRun.cost_usd)).where(
        AgentRun.user_id == user_id,
        AgentRun.key_source == key_source,
        AgentRun.created_at >= month_start(now),
        AgentRun.kind.not_in(CHECK_RUN_KINDS),
    )
    return await _sum(db, stmt)


async def _budget_spent(db: AsyncSession, now: datetime) -> Decimal:
    return await _sum(db, select(func.sum(AgentRun.cost_usd)).where(_month_runs(now)))


async def _reserved(
    db: AsyncSession, *, user_id: int | None, exclude_analysis_id: int | None
) -> Decimal:
    """Занятый резерв активных анализов на ключе администратора (одного участника или
    всех), кроме exclude_analysis_id. В общем бюджете (user_id None) — еще худший
    случай незабранных пакетов разборов ставок (этап 5, В3: платит ключ администратора)."""
    stmt = select(func.sum(_outstanding())).where(
        Analysis.key_source == "admin", Analysis.status.in_(ANALYSIS_ACTIVE_STATUSES)
    )
    if user_id is not None:
        stmt = stmt.where(Analysis.user_id == user_id)
    if exclude_analysis_id is not None:
        stmt = stmt.where(Analysis.id != exclude_analysis_id)
    total = await _sum(db, stmt)
    if user_id is None:
        total += await reserved_usd(db, SHARED_BATCH_KINDS)
    return total


async def shared_budget_left(
    db: AsyncSession, now: datetime | None = None, *, lock: bool = False
) -> Decimal:
    """Остаток общего бюджета ключа администратора на месяц: бюджет минус расход месяца
    (без проверок) и резервы идущих анализов и незабранных пакетов разборов. Им проверяется
    пакет разборов ставок до отправки (app/services/postmortems.py). lock — под FOR UPDATE
    строки app_settings, той же блокировкой, что резерв анализа (reserve_for_run): пока
    вызывающий не сделал commit своего резерва, другой резерв общего бюджета ждет."""
    moment = now or utcnow()
    settings = await _settings(db, lock=lock)
    spent = await _budget_spent(db, moment)
    reserved = await _reserved(db, user_id=None, exclude_analysis_id=None)
    return max(ZERO, settings.monthly_budget_usd - spent - reserved)


async def _analyses_today(db: AsyncSession, user: User, now: datetime) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(Analysis)
        .where(
            Analysis.user_id == user.id,
            Analysis.key_source == "admin",
            Analysis.started_at >= _day_start(now, user.tz),
        )
    )
    return int(count or 0)


def limits_of(row: AiLimit | None, settings: AppSettings) -> Limits:
    """Лимиты участника: строка ai_limits, а если ее нет — значения по умолчанию."""
    if row is None:
        cap = default_per_analysis(settings)
        return Limits(
            monthly_usd=settings.default_member_limit_usd,
            daily_analyses=settings.default_daily_analyses,
            per_analysis_usd=cap,
            paused=False,
            own_per_analysis_usd=cap,
            return_requested_at=None,
        )
    return Limits(
        monthly_usd=row.monthly_usd,
        daily_analyses=row.daily_analyses,
        per_analysis_usd=row.per_analysis_usd,
        paused=row.paused,
        own_per_analysis_usd=row.own_per_analysis_usd,
        return_requested_at=row.return_requested_at,
    )


async def missing_prices(
    db: AsyncSession, config: AgentConfig, now: datetime | None = None
) -> list[str]:
    """Модели из настроек агента, для которых нет действующей цены."""
    models = config.models()
    priced = set(
        await db.scalars(
            select(ModelPrice.model)
            .where(ModelPrice.model.in_(models), ModelPrice.valid_from <= (now or utcnow()))
            .distinct()
        )
    )
    return [model for model in models if model not in priced]


async def call_need_usd(db: AsyncSession, config: AgentConfig, now: datetime) -> Decimal:
    """Сколько должно быть свободно, чтобы перед вызовом оценки матча его пропустили
    (fit_call): худший случай самого маленького допустимого вызова — вход по оценке
    estimate_analysis_input_tokens, выход analysis_min_tokens (меньше max_tokens не
    урезается). Нет цены модели — 0: тогда отказ ai.no_price."""
    price = await db.scalar(
        select(ModelPrice)
        .where(ModelPrice.model == config.analysis_model, ModelPrice.valid_from <= now)
        .order_by(ModelPrice.valid_from.desc())
        .limit(1)
    )
    if price is None:
        return ZERO
    return worst_case_usd(
        price,
        input_tokens=config.estimate_analysis_input_tokens,
        max_tokens=min(config.analysis_min_tokens, config.analysis_max_tokens),
    )


async def launch_need_usd(
    db: AsyncSession, config: AgentConfig, now: datetime, estimate_usd: Decimal | None
) -> Decimal:
    """Сколько должно быть свободно в лимите месяца и общем бюджете, чтобы запустить
    анализ с оценкой estimate_usd. Вызовы оплачиваются по ходу, а последний вызов оценки
    матча проверяется по худшему случаю: свободным должна быть оценка шагов до него
    (новости, другие матчи) плюс худший случай этого вызова (call_need_usd), а не
    максимум из двух. Иначе анализ запускался, платил за новости и останавливался на
    вызове Opus. estimate_usd None — без оценки: хватит ли хотя бы на один вызов; 0 —
    вызовов Claude не будет (перезапуск после всех оценок)."""
    need = await call_need_usd(db, config, now)
    if estimate_usd is None:
        return need
    if estimate_usd <= 0:
        return ZERO
    price = await db.scalar(
        select(ModelPrice)
        .where(ModelPrice.model == config.analysis_model, ModelPrice.valid_from <= now)
        .order_by(ModelPrice.valid_from.desc())
        .limit(1)
    )
    if price is None:
        return estimate_usd
    per_input = max(price.input, price.cache_write_5m)
    one_call = (
        config.estimate_analysis_input_tokens * per_input
        + config.estimate_analysis_output_tokens * price.output
    ) / Decimal(1_000_000)
    return estimate_usd + max(ZERO, need - one_call)


async def _settings(db: AsyncSession, *, lock: bool) -> AppSettings:
    stmt = select(AppSettings).where(AppSettings.id == SETTINGS_ROW_ID)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = await db.scalar(stmt)
    if row is None:
        raise AppError(500, "admin.settings_missing")
    return row


async def _limit_row(db: AsyncSession, user_id: int, *, lock: bool) -> AiLimit | None:
    stmt = select(AiLimit).where(AiLimit.user_id == user_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row: AiLimit | None = await db.scalar(stmt)
    return row


async def _evaluate(
    db: AsyncSession,
    user: User,
    *,
    settings: AppSettings,
    limit_row: AiLimit | None,
    estimate_usd: Decimal | None,
    now: datetime,
    check_daily: bool = True,
    exclude_analysis_id: int | None = None,
    analysis_spent_usd: Decimal = ZERO,
    config: AgentConfig | None = None,
    provider: ProviderId | None = None,
) -> Access:
    """analysis_spent_usd — уже потраченное анализом при повторном запуске: потолок анализа
    сравнивается с ним плюс оценкой (как в check_before_call), лимиты месяца — с оценкой
    (потраченное уже в расходе месяца). Для лимита месяца и общего бюджета свободной
    должна быть оценка плюс запас на худший случай последнего вызова оценки матча
    (launch_need_usd). Оценка 0 — все оценки матчей уже есть (перезапуск после них):
    вызовов не будет."""
    from app.services.provider_connections import active_connection

    key_source = "own" if user.ai_mode == "own" else "admin"
    if config is not None and provider is None:
        provider = config.provider
    if config is None:
        config = await load_agent_config(
            db, key_source=key_source, user_id=user.id, provider=provider
        )
    connection = await active_connection(
        db, key_source=key_source, user_id=user.id, provider=provider
    )
    limits = limits_of(limit_row, settings)
    cost = estimate_usd if estimate_usd is not None else ZERO
    total = analysis_spent_usd + cost
    if cost > 0:
        # Вызов оценки матча пропустят, только если в потолок помещается худший случай
        # самого маленького допустимого вызова (fit_call). Перезапуск, которому осталась
        # одна дешевая по оценке оценка матча, иначе упал бы на ней сразу же
        total = max(total, analysis_spent_usd + await call_need_usd(db, config, now))
    need = await launch_need_usd(db, config, now, estimate_usd)
    reason: str | None = None
    params: dict[str, Any] = {}

    def refuse(code: str, **values: Any) -> None:
        nonlocal reason, params
        if reason is None:
            reason, params = code, values

    if user.ai_mode == "own":
        if connection is not None:
            has_key = bool(connection.ciphertext) and connection.verified_at is not None
            key_last4 = connection.last4
        elif provider not in (None, "anthropic"):
            has_key, key_last4 = False, None
        else:
            secret = await db.scalar(
                select(UserSecret).where(
                    UserSecret.user_id == user.id, UserSecret.kind == SECRET_KIND
                )
            )
            has_key = secret is not None and secret.verified_at is not None
            key_last4 = secret.last4 if secret is not None else None
        cap = limits.own_per_analysis_usd
        if not has_key:
            refuse("ai.no_own_key")
        if total > cap:
            refuse("ai.own_cap", cap=usd_text(cap), estimate=usd_text(total))
        access_fields: dict[str, Any] = {
            "mode": "own",
            "key_source": "own",
            "has_key": has_key,
            "key_last4": key_last4,
            "monthly_limit_usd": None,
            "spent_month_usd": await member_spent(db, user.id, now, key_source="own"),
            "reserved_usd": ZERO,
            "daily_limit": None,
            "analyses_today": 0,
            "cap_usd": cap,
            "paused": False,
            "budget_usd": None,
            "budget_spent_usd": None,
            "budget_reserved_usd": None,
        }
    else:
        member = user.role != "admin"
        spent = await member_spent(db, user.id, now)
        reserved = await _reserved(db, user_id=user.id, exclude_analysis_id=exclude_analysis_id)
        today = await _analyses_today(db, user, now)
        cap = limits.per_analysis_usd if member else settings.per_analysis_hard_usd
        if member:
            if limits.paused:
                refuse("ai.paused")
            if check_daily and today >= limits.daily_analyses:
                refuse("ai.daily_limit", daily=limits.daily_analyses)
        if total > cap:
            refuse("ai.analysis_cap", cap=usd_text(cap), estimate=usd_text(total))
        if member:
            left = limits.monthly_usd - spent - reserved
            if left <= 0 or need > left:
                refuse("ai.monthly_limit", limit=usd_text(limits.monthly_usd))
        budget_spent = await _budget_spent(db, now)
        budget_reserved = await _reserved(db, user_id=None, exclude_analysis_id=exclude_analysis_id)
        budget_left = settings.monthly_budget_usd - budget_spent - budget_reserved
        if budget_left <= 0 or need > budget_left:
            refuse("ai.budget_exhausted")
        has_key = (
            bool(connection.ciphertext) and connection.verified_at is not None
            if connection is not None
            else provider in (None, "anthropic") and settings.anthropic_key_enc is not None
        )
        if not has_key:
            refuse("ai.no_admin_key")
        access_fields = {
            "mode": "shared",
            "key_source": "admin",
            "has_key": has_key,
            "key_last4": (
                connection.last4
                if connection is not None
                else settings.key_last4
                if provider in (None, "anthropic")
                else None
            ),
            "monthly_limit_usd": limits.monthly_usd if member else None,
            "spent_month_usd": spent,
            "reserved_usd": reserved,
            "daily_limit": limits.daily_analyses if member else None,
            "analyses_today": today,
            "cap_usd": cap,
            "paused": limits.paused if member else False,
            "budget_usd": settings.monthly_budget_usd,
            "budget_spent_usd": budget_spent,
            "budget_reserved_usd": budget_reserved,
        }
    missing = await missing_prices(db, config, now)
    if missing:
        refuse("ai.no_price", model=missing[0])
    return Access(
        **access_fields,
        soft_cap_usd=settings.per_analysis_soft_usd,
        estimate_usd=estimate_usd,
        return_requested_at=limits.return_requested_at,
        reason=reason,
        reason_params=params,
    )


async def access_for(
    db: AsyncSession,
    user: User,
    *,
    estimate_usd: Decimal | None,
    provider: ProviderId | None = None,
    config: AgentConfig | None = None,
) -> Access:
    """Состояние доступа участника и причина отказа. estimate_usd — оценка анализа;
    None — без оценки (экран «ИИ и расходы»): проверки «дороже потолка» не срабатывают."""
    now = utcnow()
    settings = await _settings(db, lock=False)
    limit_row = await _limit_row(db, user.id, lock=False)
    return await _evaluate(
        db,
        user,
        settings=settings,
        limit_row=limit_row,
        estimate_usd=estimate_usd,
        now=now,
        provider=provider,
        config=config,
    )


def estimate_cost(config: AgentConfig, prices: dict[str, ModelPrice], *, matches: int) -> Decimal:
    """Оценка анализа до запуска (для резерва): на каждый матч — новости (если включены)
    и один вызов анализа по estimate_* из настроек, вход — по цене записи кэша.
    prices — цены моделей по имени (price_for)."""
    analysis = prices[config.analysis_model]
    per_input = max(analysis.input, analysis.cache_write_5m)
    total = (
        config.estimate_analysis_input_tokens * per_input
        + config.estimate_analysis_output_tokens * analysis.output
    ) / Decimal(1_000_000)
    if config.news_enabled:
        news = prices[config.news_model]
        news_input = max(news.input, news.cache_write_5m)
        input_tokens, output_tokens, searches = news_call_budget(
            config.provider,
            input_tokens=config.estimate_news_input_tokens,
            max_tokens=config.estimate_news_output_tokens,
            searches=config.estimate_news_searches,
        )
        total += (input_tokens * news_input + output_tokens * news.output) / Decimal(
            1_000_000
        ) + searches * news.search_price
    return (total * matches).quantize(ESTIMATE_STEP, rounding=ROUND_UP)


# --- резерв ---


def _counted_today(analysis: Analysis) -> bool:
    """Анализ уже в «анализах за день»: запускался на ключе администратора."""
    return analysis.started_at is not None and analysis.key_source == "admin"


def _analysis_config(analysis: Analysis) -> tuple[AgentConfig | None, ProviderId | None]:
    """До первого платного шага настройки текущие, после него закреплены за анализом."""
    raw = (analysis.checkpoint or {}).get("provider_config")
    if not isinstance(raw, dict):
        return None, None
    return AgentConfig.model_validate(raw), provider_id(analysis.provider)


async def restart_access(
    db: AsyncSession, user: User, analysis: Analysis, *, estimate_usd: Decimal
) -> Access:
    """Пустит ли сейчас reserve_for_run повторный запуск анализа с оценкой estimate_usd:
    та же проверка, но без блокировок и резерва. /api/ai/budget отвечает про новый
    анализ, а у перезапуска свои правила: дневной счетчик не проверяется у засчитанного
    анализа, потолок — с уже потраченным, резерв самого анализа не мешает."""
    settings = await _settings(db, lock=False)
    limit_row = await _limit_row(db, user.id, lock=False)
    config, provider = _analysis_config(analysis)
    return await _evaluate(
        db,
        user,
        settings=settings,
        limit_row=limit_row,
        estimate_usd=estimate_usd.quantize(ESTIMATE_STEP, rounding=ROUND_UP),
        now=utcnow(),
        check_daily=not _counted_today(analysis),
        exclude_analysis_id=analysis.id,
        analysis_spent_usd=analysis.cost_usd,
        config=config,
        provider=provider,
    )


async def reserve_for_run(
    db: AsyncSession, user: User, analysis: Analysis, *, estimate_usd: Decimal
) -> Reservation:
    """Резерв бюджета при запуске (и повторном запуске) анализа. Под FOR UPDATE заново
    считает доступ с оценкой estimate_usd; отказ — AppError(409, код причины).
    Пишет в анализ key_source (режим участника сейчас), estimate_usd, резерв (уже
    потраченное анализом плюс оценка, с округлением вверх до цента), потолок анализа и
    started_at. Потолок проверяется с уже потраченным: перезапуск, которому не хватит
    потолка, получает отказ сразу, а не на первом вызове. «Анализы за день» проверяются
    и started_at ставится, пока анализ не запускался на ключе администратора: повторный
    запуск на нем второй раз не считается, а первый перезапуск после своего ключа
    считается запуском этого дня. Делает flush; commit — за вызывающим, вместе со сменой
    статуса анализа (до commit блокировки держатся)."""
    now = utcnow()
    locked_user = await db.scalar(
        select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_user is None:
        raise AppError(404, "common.not_found")
    settings = await _settings(db, lock=locked_user.ai_mode != "own")
    limit_row = await _limit_row(db, locked_user.id, lock=True)
    row = await db.scalar(
        select(Analysis)
        .where(Analysis.id == analysis.id, Analysis.user_id == locked_user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise AppError(404, "common.not_found")
    estimate = estimate_usd.quantize(ESTIMATE_STEP, rounding=ROUND_UP)
    counted = _counted_today(row)
    config, provider = _analysis_config(row)
    access = await _evaluate(
        db,
        locked_user,
        settings=settings,
        limit_row=limit_row,
        estimate_usd=estimate,
        now=now,
        check_daily=not counted,
        exclude_analysis_id=row.id,
        analysis_spent_usd=row.cost_usd,
        config=config,
        provider=provider,
    )
    if access.reason is not None:
        raise AppError(ACCESS_STATUS, access.reason, **access.reason_params)
    reserved = (row.cost_usd + estimate).quantize(CENT, rounding=ROUND_UP)
    if row.started_at is None or (access.key_source == "admin" and not counted):
        row.started_at = now
    row.key_source = access.key_source
    row.estimate_usd = estimate
    row.budget_reserved_usd = reserved
    row.cost_cap_usd = access.cap_usd
    await db.flush()
    return Reservation(
        key_source=access.key_source,
        reserved_usd=reserved,
        cap_usd=access.cap_usd,
        estimate_usd=estimate,
        started_at=row.started_at,
        access=access,
    )


async def release_reservation(db: AsyncSession, analysis: Analysis) -> None:
    """Снимает резерв (анализ закончился: done, failed, cancelled). flush; commit — за
    вызывающим. Анализ не в работе резерв и так не занимает: это для отчетов."""
    analysis.budget_reserved_usd = ZERO
    await db.flush()


@dataclass(frozen=True)
class Room:
    """Сколько еще можно потратить на вызовы анализа по одному из ограничений (потолок
    анализа, лимит месяца участника, общий бюджет) и код отказа, если не хватит."""

    left_usd: Decimal
    code: str
    params: dict[str, Any]


async def call_rooms(db: AsyncSession, analysis: Analysis) -> list[Room]:
    """Остатки ограничений перед вызовом Claude в анализе, по порядку проверок: потолок
    анализа; на ключе администратора — лимит месяца участника (с резервами его других
    анализов) и общий бюджет (с резервами всех других анализов). Пауза участника —
    ClaudeStepError ai.paused сразу: на паузе вызов нельзя при любом остатке."""
    now = utcnow()
    spent = await _sum(
        db, select(func.sum(AgentRun.cost_usd)).where(AgentRun.analysis_id == analysis.id)
    )
    settings = await _settings(db, lock=False)
    cap = analysis.cost_cap_usd
    if cap is None:
        cap = settings.per_analysis_hard_usd
    rooms = [Room(cap - spent, "ai.analysis_cap", {"cap": usd_text(cap)})]
    if analysis.key_source != "admin":
        return rooms
    user = await db.get(User, analysis.user_id)
    if user is not None and user.role != "admin":
        limits = limits_of(await _limit_row(db, user.id, lock=False), settings)
        if limits.paused:
            raise ClaudeStepError("ai.paused")
        member = await member_spent(db, user.id, now)
        others = await _reserved(db, user_id=user.id, exclude_analysis_id=analysis.id)
        rooms.append(
            Room(
                limits.monthly_usd - member - others,
                "ai.monthly_limit",
                {"limit": usd_text(limits.monthly_usd)},
            )
        )
    total = await _budget_spent(db, now)
    others_all = await _reserved(db, user_id=None, exclude_analysis_id=analysis.id)
    rooms.append(Room(settings.monthly_budget_usd - total - others_all, "ai.budget_exhausted", {}))
    return rooms


def short_room(rooms: Sequence[Room], need_usd: Decimal) -> Room | None:
    """Первое по порядку ограничение, в которое need_usd не помещается (None — все)."""
    for room in rooms:
        if need_usd > room.left_usd:
            return room
    return None


async def check_before_call(db: AsyncSession, analysis: Analysis, worst_case_usd: Decimal) -> None:
    """Перед каждым вызовом Claude в анализе: расход анализа плюс худший случай вызова
    (runs.worst_case_usd) не больше потолка анализа; на ключе администратора — еще пауза,
    лимит месяца участника и общий бюджет с учетом резервов других анализов. Нельзя —
    ClaudeStepError с кодом причины: анализ останавливается до вызова."""
    short = short_room(await call_rooms(db, analysis), worst_case_usd)
    if short is not None:
        raise ClaudeStepError(short.code, **short.params)


@dataclass(frozen=True)
class CallFit:
    """Решение перед вызовом: max_tokens вызова и его худший случай (резерв вызова в
    полете); wait — подождать свои вызовы в полете; refuse — отказ с этой причиной, тогда
    worst_usd — худший случай самого маленького допустимого вызова (сколько не хватило)."""

    max_tokens: int | None = None
    worst_usd: Decimal = ZERO
    wait: bool = False
    refuse: Room | None = None


def fit_call(
    rooms: Sequence[Room],
    price: ModelPrice,
    *,
    input_tokens: int,
    max_tokens: int,
    min_tokens: int,
    searches: int,
    in_flight_usd: Decimal,
) -> CallFit:
    """Можно ли вызвать Claude сейчас и с каким max_tokens (PLAN.md, раздел 6, «Резерв
    бюджета»). Худший случай вызова плюс худший случай уже идущих вызовов этого анализа
    (in_flight_usd) должен поместиться во все остатки. Не помещается:
    - только из-за своих вызовов в полете — ждать их конца (они вернут неистраченное);
    - и без них — урезать max_tokens до остатка, но не ниже min_tokens;
    - меньше min_tokens — ждать своих вызовов в полете, если без них поместится, иначе
      отказ с причиной первого ограничения, в которое не влезает даже такой вызов.
    Ошибку дает только «потрачено + худший случай одного вызова больше остатка»: потолок
    $1 (Р13) меньше трех параллельных вызовов Opus по худшему случаю ($0,35 каждый)."""

    def worst(tokens: int) -> Decimal:
        return worst_case_usd(
            price, input_tokens=input_tokens, max_tokens=tokens, searches=searches
        )

    full = worst(max_tokens)
    if short_room(rooms, full + in_flight_usd) is None:
        return CallFit(max_tokens=max_tokens, worst_usd=full)
    room = min(item.left_usd for item in rooms)
    if in_flight_usd > 0 and full <= room:
        return CallFit(wait=True)
    smallest = min(min_tokens, max_tokens)
    fits = min(
        max_tokens,
        max_tokens_within(
            price, budget_usd=room - in_flight_usd, input_tokens=input_tokens, searches=searches
        ),
    )
    if fits >= smallest:
        return CallFit(max_tokens=fits, worst_usd=worst(fits))
    if in_flight_usd > 0 and short_room(rooms, worst(smallest)) is None:
        return CallFit(wait=True)
    return CallFit(refuse=short_room(rooms, worst(smallest)) or rooms[0], worst_usd=worst(smallest))


def refusal_params(fit: CallFit) -> dict[str, Any]:
    """Параметры ошибки отказа перед вызовом: причина ограничения и need — до скольких
    мог стоить следующий вызов (с округлением вверх до цента), как в тексте макета
    «Следующий вызов Claude может стоить до $0,16»."""
    assert fit.refuse is not None
    return {**fit.refuse.params, "need": usd_text(fit.worst_usd.quantize(CENT, rounding=ROUND_UP))}


# --- предупреждения о расходе ---

# Отказы, после которых стоит проверить порог 100%: лимит мог кончиться без вызова
# (администратор снизил лимит, выросла цена модели)
LIMIT_REFUSALS = frozenset({"ai.monthly_limit", "ai.budget_exhausted"})


async def _active_admins(db: AsyncSession) -> list[User]:
    return list(
        await db.scalars(
            select(User).where(User.role == "admin", User.status == "active").order_by(User.id)
        )
    )


async def _already_sent(
    db: AsyncSession, recipient: int, kinds: tuple[str, ...], subject: str, since: datetime
) -> bool:
    found = await db.scalar(
        select(Notification.id)
        .where(
            Notification.user_id == recipient,
            Notification.kind.in_(kinds),
            Notification.created_at >= since,
            Notification.params["subject"].astext == subject,
        )
        .limit(1)
    )
    return found is not None


def threshold_level(spent: Decimal, total: Decimal, pct: int, need: Decimal) -> str | None:
    """Пройденный порог расхода (80 или 100) по правилу уведомлений — для главной
    администратора (app/services/dashboard.py)."""
    return _threshold(spent, total, pct, need)


def _threshold(spent: Decimal, total: Decimal, pct: int, need: Decimal) -> str | None:
    """Пройденный порог: 100 — остатка не хватает даже на самый маленький вызов оценки
    матча (need, call_need_usd): анализы уже не запускаются, хотя до 100% расхода может
    не хватать нескольких центов; alert — budget_alert_pct процентов."""
    if total <= 0:
        return None
    if spent >= total or total - spent < need:
        return "100"
    if spent * 100 >= total * pct:
        return "80"
    return None


async def _send_once(
    db: AsyncSession,
    *,
    recipients: list[int],
    level: str,
    family: str,
    subject: str,
    since: datetime,
    params: dict[str, Any],
    admin_ids: set[int],
) -> list[Notification]:
    """Уведомление порога level (80 или 100) каждому получателю, если в этом месяце он
    его (или более высокий порог) еще не получал по этому subject."""
    kind = f"{family}_{level}"
    # Порог 100 уже был — 80 не нужен
    seen = (kind, f"{family}_100") if level == "80" else (kind,)
    created: list[Notification] = []
    for recipient in recipients:
        if await _already_sent(db, recipient, seen, subject, since):
            continue
        to_admin = recipient in admin_ids
        variant = "admin" if family == "limit" and to_admin else None
        if not to_admin:
            link = MEMBER_LIMIT_LINK
        else:
            link = ADMIN_LIMITS_LINK if family == "limit" else ADMIN_BUDGET_LINK
        if kind == "limit_80":
            note = await notify(
                db, user_id=recipient, kind="limit_80", variant=variant, link=link, **params
            )
        elif kind == "limit_100":
            note = await notify(
                db, user_id=recipient, kind="limit_100", variant=variant, link=link, **params
            )
        elif kind == "budget_80":
            note = await notify(db, user_id=recipient, kind="budget_80", link=link, **params)
        else:
            note = await notify(db, user_id=recipient, kind="budget_100", link=link, **params)
        # None — получатель выключил этот вид в настройках уведомлений
        if note is not None:
            created.append(note)
    return created


async def after_run_notifications(db: AsyncSession, user_id: int | None) -> list[Notification]:
    """После вызова Claude на ключе администратора и при отказе в нем по лимиту месяца или
    общему бюджету: предупреждения о расходе. limit_80 и limit_100 — участнику и
    администраторам (порог — budget_alert_pct и остаток лимита меньше самого маленького
    вызова оценки матча), budget_80 и budget_100 — администраторам (общий бюджет, так же).
    Каждый порог — не чаще раза в месяц на получателя. flush; commit — за вызывающим."""
    now = utcnow()
    since = month_start(now)
    await db.execute(select(func.pg_advisory_xact_lock(AI_ALERTS_LOCK)))
    settings = await _settings(db, lock=False)
    need = await call_need_usd(db, await load_agent_config(db), now)
    admins = await _active_admins(db)
    admin_ids = {admin.id for admin in admins}
    created: list[Notification] = []
    user = await db.get(User, user_id) if user_id is not None else None
    if (
        user is not None
        and user.role != "admin"
        and user.ai_mode == "shared"
        and user.status == "active"
    ):
        limits = limits_of(await _limit_row(db, user.id, lock=False), settings)
        spent = await member_spent(db, user.id, now)
        level = _threshold(spent, limits.monthly_usd, settings.budget_alert_pct, need)
        if level is not None:
            created += await _send_once(
                db,
                recipients=[user.id, *sorted(admin_ids)],
                level=level,
                family="limit",
                subject=str(user.id),
                since=since,
                params={
                    "subject": user.id,
                    "name": user.display_name or user.email,
                    "pct": settings.budget_alert_pct,
                    "spent": usd_text(spent),
                    "limit": usd_text(limits.monthly_usd),
                },
                admin_ids=admin_ids,
            )
    spent_all = await _budget_spent(db, now)
    level = _threshold(spent_all, settings.monthly_budget_usd, settings.budget_alert_pct, need)
    if level is not None:
        created += await _send_once(
            db,
            recipients=sorted(admin_ids),
            level=level,
            family="budget",
            subject="budget",
            since=since,
            params={
                "subject": "budget",
                "pct": settings.budget_alert_pct,
                "spent": usd_text(spent_all),
                "budget": usd_text(settings.monthly_budget_usd),
            },
            admin_ids=admin_ids,
        )
    return created


# --- общий бюджет ---


def _pace(value: Decimal, day: int, days: int) -> Decimal:
    return value / day * days


# --- темп месяца (числа для экранов расхода: считает сервер) ---


def month_days(now: datetime) -> tuple[int, int]:
    """Какой сегодня день месяца по UTC (с 1) и сколько в месяце дней."""
    start = month_start(now)
    return now.astimezone(start.tzinfo).day, calendar.monthrange(start.year, start.month)[1]


def per_day_usd(spent: Decimal, day: int) -> Decimal:
    """Средний расход в день с 1-го числа (сегодня включая)."""
    return (spent / day).quantize(CENT) if day > 0 else ZERO


def can_per_day_usd(left: Decimal, day: int, days: int) -> Decimal:
    """Сколько можно тратить в день до конца месяца, включая сегодня, чтобы уложиться в
    остаток (вниз до цента: чтобы не превысить)."""
    rest_days = max(1, days - day + 1)
    return (max(ZERO, left) / rest_days).quantize(CENT, rounding=ROUND_DOWN)


def alert_usd(total: Decimal, pct: int) -> Decimal:
    """Сумма, на которой приходит уведомление о расходе: total × pct %."""
    return (total * pct / 100).quantize(CENT)


def member_forecast(
    spent: Decimal, day: int, days: int, *, limit: Decimal | None, paused: bool
) -> Decimal:
    """Прогноз участника на конец месяца по темпу, как в общем прогнозе бюджета: на паузе
    — потрачено, с личным лимитом — не выше лимита."""
    if paused:
        return spent.quantize(CENT)
    forecast = _pace(spent, day, days) if day > 0 else spent
    if limit is not None:
        forecast = min(limit, forecast)
    return forecast.quantize(CENT, rounding=ROUND_UP)


def runs_out_on(spent: Decimal, limit: Decimal, now: datetime) -> date | None:
    """День (UTC), когда при нынешнем темпе месяца кончится лимит: остаток делится на
    средний расход в день. Пусто — темпа нет, лимит уже кончился или кончится не в этом
    месяце (с 1-го числа расход считается заново)."""
    day, days = month_days(now)
    pace = spent / day if day > 0 else ZERO
    rest = limit - spent
    if pace <= 0 or rest <= 0:
        return None
    ahead = math.ceil(rest / pace)
    if day + ahead > days:
        return None
    return now.astimezone(UTC).date() + timedelta(days=ahead)


async def budget_overview(db: AsyncSession, now: datetime) -> BudgetOverview:
    """Общий бюджет ключа администратора на месяц: потрачено, резервы, прогноз, сумма
    личных лимитов, бюджет проверок."""
    start = month_start(now)
    days = calendar.monthrange(start.year, start.month)[1]
    day = now.astimezone(start.tzinfo).day
    settings = await _settings(db, lock=False)
    rows = await db.execute(
        select(AgentRun.user_id, func.sum(AgentRun.cost_usd))
        .where(_month_runs(now))
        .group_by(AgentRun.user_id)
    )
    by_user: dict[int | None, Decimal] = {uid: Decimal(total or 0) for uid, total in rows.all()}
    known_ids = [uid for uid in by_user if uid is not None]
    users = {user.id: user for user in await db.scalars(select(User).where(User.id.in_(known_ids)))}
    members = list(
        await db.scalars(
            select(User).where(
                User.role == "member", User.status == "active", User.ai_mode == "shared"
            )
        )
    )
    limit_rows = {
        row.user_id: row
        for row in await db.scalars(
            select(AiLimit).where(AiLimit.user_id.in_([m.id for m in members]))
        )
    }
    forecast = ZERO
    for uid, spent in by_user.items():
        user = users.get(uid) if uid is not None else None
        if user is None:
            # Общие фоновые вызовы без участника растут по темпу
            forecast += _pace(spent, day, days)
            continue
        if user.ai_mode != "shared" or user.status != "active":
            forecast += spent
        elif user.role == "admin":
            forecast += _pace(spent, day, days)
        else:
            limits = limits_of(limit_rows.get(user.id), settings)
            forecast += spent if limits.paused else min(limits.monthly_usd, _pace(spent, day, days))
    spent_all = sum(by_user.values(), ZERO)
    members_limits = sum(
        (limits_of(limit_rows.get(m.id), settings).monthly_usd for m in members), ZERO
    )
    eval_spent = await _sum(
        db,
        select(func.sum(AgentRun.cost_usd)).where(
            AgentRun.kind.in_(CHECK_RUN_KINDS), AgentRun.created_at >= start
        ),
    )
    return BudgetOverview(
        month_start=start,
        days_in_month=days,
        days_left=days - day,
        budget_usd=settings.monthly_budget_usd,
        spent_usd=spent_all,
        reserved_usd=await _reserved(db, user_id=None, exclude_analysis_id=None),
        left_usd=max(ZERO, settings.monthly_budget_usd - spent_all),
        forecast_usd=forecast.quantize(CENT, rounding=ROUND_UP),
        members_limits_usd=members_limits,
        alert_pct=settings.budget_alert_pct,
        # В месяц первого замороженного набора — бюджет первого месяца (Р25: $30)
        eval_budget_usd=(await month_budget(db, now))[0],
        eval_spent_usd=eval_spent,
    )
