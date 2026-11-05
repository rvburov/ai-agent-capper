"""Ключи провайдеров по владельцам, без расшифровки при показе настроек.

Старые ключи Anthropic остаются на месте: отсутствие явно выбранного подключения
означает прежний сценарий. Тарифы общие, менять их может только администратор.
"""

from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import ClaudeStepError
from app.agent.providers import PROVIDERS, ProviderId, ProviderKey
from app.core.errors import AppError
from app.core.security import crypto
from app.db.models import AiConnection, AppSettings, ModelPrice, User, UserSecret
from app.schemas.providers import (
    ProviderConnectionsOut,
    ProviderModelPrice,
    ProviderModels,
    ProviderSaveIn,
    ProviderScope,
    ProviderSettings,
    ProviderStateOut,
)
from app.services.admin_confirm import TotpConfirm, check_totp
from app.services.app_settings import get_app_settings
from app.services.audit import write_audit
from app.services.claude_key import SECRET_KIND, check_anthropic_key
from app.services.sessions import utcnow


def _scope(key_source: str) -> ProviderScope:
    if key_source not in ("admin", "own"):
        raise ClaudeStepError("ai.no_key", detail="no_key_source")
    return cast(ProviderScope, key_source)


def _owner_query(scope: ProviderScope, user_id: int) -> Any:
    return AiConnection.user_id.is_(None) if scope == "admin" else AiConnection.user_id == user_id


def _aad(scope: ProviderScope, user_id: int, provider: ProviderId) -> bytes:
    return crypto.aad_for(
        "ai_connections.key", f"{scope}:{user_id if scope == 'own' else 0}:{provider}"
    )


def _model_key(provider: ProviderId, model: str) -> str:
    return model if provider == "anthropic" else f"{provider}:{model}"


def _prices_ready(settings: ProviderSettings) -> bool:
    return set(settings.models()).issubset({price.model for price in settings.prices})


async def active_connection(
    db: AsyncSession,
    *,
    key_source: str = "admin",
    user_id: int = 0,
    provider: ProviderId | None = None,
) -> AiConnection | None:
    """Без ключа: активная запись либо явно закрепленный провайдер, даже неактивный."""
    scope = _scope(key_source)
    query = select(AiConnection).where(AiConnection.scope == scope, _owner_query(scope, user_id))
    query = (
        query.where(AiConnection.active)
        if provider is None
        else query.where(AiConnection.provider == provider)
    )
    return await db.scalar(query.execution_options(populate_existing=True))


async def published_prices(db: AsyncSession, provider: ProviderId) -> list[ProviderModelPrice]:
    """Последний опубликованный тариф каждой модели, без пользовательских настроек."""
    prefix = f"{provider}:"
    condition = (
        ModelPrice.model.not_like("%:%")
        if provider == "anthropic"
        else ModelPrice.model.startswith(prefix)
    )
    rows = await db.scalars(
        select(ModelPrice)
        .where(condition, ModelPrice.valid_from <= utcnow())
        .order_by(ModelPrice.valid_from.desc())
    )
    found: dict[str, ProviderModelPrice] = {}
    for row in rows:
        model = row.model if provider == "anthropic" else row.model[len(prefix) :]
        if model in found:
            continue
        found[model] = ProviderModelPrice(
            model=model,
            input=row.input,
            output=row.output,
            cache_read=row.cache_read,
            cache_write_5m=row.cache_write_5m,
            cache_write_1h=row.cache_write_1h,
            search_price=row.search_price,
            long_input_threshold=row.long_input_threshold,
            long_multiplier=row.long_multiplier,
        )
    return sorted(found.values(), key=lambda price: price.model)


async def _legacy_config(db: AsyncSession) -> ProviderSettings:
    # Импорт локальный: load_agent_config использует подключения, а здесь нужен только
    # старый конфиг без повторного выбора провайдера.
    from app.agent.config import config_from_overrides

    config = config_from_overrides((await get_app_settings(db)).agent_config or {})
    return ProviderSettings(
        parse_model=config.parse_model,
        news_model=config.news_model,
        analysis_model=config.analysis_model,
        postmortem_model=config.postmortem_model,
        news_enabled=config.news_enabled,
        prices=await published_prices(db, "anthropic"),
    )


async def get_connection_config(
    db: AsyncSession,
    *,
    key_source: str = "admin",
    user_id: int = 0,
    provider: ProviderId | None = None,
) -> tuple[ProviderId, ProviderSettings]:
    """Чтение без расшифровки; закрепленный провайдер никогда не заменяется другим."""
    row = await active_connection(db, key_source=key_source, user_id=user_id, provider=provider)
    if row is not None:
        return cast(ProviderId, row.provider), ProviderSettings.model_validate(row.config)
    if provider not in (None, "anthropic"):
        raise ClaudeStepError("ai.no_key", detail="provider_not_configured")
    return "anthropic", await _legacy_config(db)


@dataclass(frozen=True)
class SelectedConnection:
    provider: ProviderId
    key: str = field(repr=False)
    settings: ProviderSettings
    connection_id: int | None
    legacy: bool


def _decrypt(row: AiConnection) -> str:
    scope = cast(ProviderScope, row.scope)
    aad = _aad(scope, row.user_id or 0, cast(ProviderId, row.provider))
    try:
        key = crypto.decrypt_str(row.ciphertext, row.key_version, aad)
    except crypto.CryptoError:
        raise ClaudeStepError("ai.no_key", detail="provider_key_decrypt") from None
    if crypto.needs_reencrypt(row.key_version):
        row.ciphertext, row.key_version = crypto.encrypt_str(key, aad)
    return key


async def _legacy_key(db: AsyncSession, scope: ProviderScope, user_id: int) -> str:
    secret: UserSecret | None = None
    if scope == "admin":
        row = await get_app_settings(db)
        ciphertext, version = row.anthropic_key_enc, row.key_version
        aad = crypto.aad_for(crypto.AAD_ADMIN_KEY, 1)
    else:
        secret = await db.scalar(
            select(UserSecret).where(UserSecret.user_id == user_id, UserSecret.kind == SECRET_KIND)
        )
        ciphertext = secret.ciphertext if secret is not None else None
        version = secret.key_version if secret is not None else None
        aad = crypto.aad_for(crypto.AAD_USER_SECRET, user_id)
    if ciphertext is None or version is None:
        raise ClaudeStepError("ai.no_key", detail=f"no_{scope}_key")
    try:
        key = crypto.decrypt_str(ciphertext, version, aad)
    except crypto.CryptoError:
        raise ClaudeStepError("ai.no_key", detail=f"{scope}_key_decrypt") from None
    if crypto.needs_reencrypt(version):
        encrypted, current = crypto.encrypt_str(key, aad)
        if scope == "admin":
            row.anthropic_key_enc, row.key_version = encrypted, current
        elif secret is not None:
            secret.ciphertext, secret.key_version = encrypted, current
        await db.flush()
    return key


async def selected_connection(
    db: AsyncSession,
    *,
    key_source: str,
    user_id: int,
    provider: ProviderId | None = None,
) -> SelectedConnection:
    """Ключ расшифровывается только перед запросом; вызывающий фиксирует ротацию commit."""
    row = await active_connection(db, key_source=key_source, user_id=user_id, provider=provider)
    if row is None:
        if provider not in (None, "anthropic"):
            raise ClaudeStepError("ai.no_key", detail="provider_not_configured")
        return SelectedConnection(
            "anthropic",
            await _legacy_key(db, _scope(key_source), user_id),
            await _legacy_config(db),
            None,
            True,
        )
    if row.verified_at is None:
        raise ClaudeStepError("ai.no_key", detail="provider_key_unverified")
    return SelectedConnection(
        cast(ProviderId, row.provider),
        _decrypt(row),
        ProviderSettings.model_validate(row.config),
        row.id,
        False,
    )


async def _lock_owner(db: AsyncSession, scope: ProviderScope, actor: User) -> None:
    fresh = await db.scalar(
        select(User)
        .where(User.id == actor.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if fresh is None or fresh.status != "active":
        raise AppError(403, "common.forbidden")
    if scope == "admin":
        if fresh.role != "admin":
            raise AppError(403, "common.forbidden")
        await db.scalar(select(AppSettings).where(AppSettings.id == 1).with_for_update())


async def connections(
    db: AsyncSession, *, scope: ProviderScope, actor: User
) -> ProviderConnectionsOut:
    if scope == "admin" and actor.role != "admin":
        raise AppError(403, "common.forbidden")
    rows = list(
        await db.scalars(
            select(AiConnection).where(AiConnection.scope == scope, _owner_query(scope, actor.id))
        )
    )
    by_provider = {row.provider: row for row in rows}
    active: ProviderId = next(
        (cast(ProviderId, row.provider) for row in rows if row.active), "anthropic"
    )
    app_settings = await get_app_settings(db)
    secret = None
    if scope == "own":
        secret = await db.scalar(
            select(UserSecret).where(UserSecret.user_id == actor.id, UserSecret.kind == SECRET_KIND)
        )
    result: list[ProviderStateOut] = []
    for provider, spec in PROVIDERS.items():
        row = by_provider.get(provider)
        catalog = await published_prices(db, provider)
        settings = ProviderSettings.model_validate(row.config) if row is not None else None
        has_key, last4, verified_at = False, None, None
        if row is not None:
            has_key, last4, verified_at = True, row.last4, row.verified_at
        elif provider == "anthropic":
            settings = await _legacy_config(db)
            if scope == "admin":
                has_key = app_settings.anthropic_key_enc is not None
                last4, verified_at = app_settings.key_last4, app_settings.key_verified_at
            elif secret is not None:
                has_key, last4, verified_at = True, secret.last4, secret.verified_at
        elif scope == "own":
            shared = await active_connection(db, key_source="admin", provider=provider)
            if shared is not None:
                settings = ProviderSettings.model_validate(shared.config)
        if settings is not None:
            selected = set(settings.models())
            settings = settings.model_copy(
                update={"prices": [price for price in catalog if price.model in selected]}
            )
        priced = settings is not None and _prices_ready(settings)
        result.append(
            ProviderStateOut(
                provider=provider,
                label=spec.label,
                has_key=has_key,
                last4=last4,
                verified_at=verified_at,
                active=active == provider,
                settings=settings,
                defaults=ProviderModels(
                    parse_model=spec.default_parse_model,
                    news_model=spec.default_news_model,
                    analysis_model=spec.default_analysis_model,
                ),
                legacy=row is None and provider == "anthropic",
                ready=(
                    has_key
                    and verified_at is not None
                    and priced
                    and (settings is not None and (not settings.news_enabled or spec.supports_news))
                ),
                prices_ready=priced,
                published_prices=catalog,
                news_supported=spec.supports_news,
            )
        )
    return ProviderConnectionsOut(
        scope=scope, mode=cast(Any, actor.ai_mode), active_provider=active, connections=result
    )


def _check_result(check: Any) -> None:
    if check.result == "rejected":
        raise AppError(400, "providers.key_rejected")
    if check.result == "unavailable":
        raise AppError(503, "providers.key_unavailable")
    if check.result == "error":
        raise AppError(502, "providers.key_check_failed", status=check.status_code)
    if check.missing_models:
        raise AppError(400, "providers.key_models", models=", ".join(check.missing_models))


async def _write_prices(
    db: AsyncSession, provider: ProviderId, settings: ProviderSettings, actor: User
) -> None:
    if actor.role != "admin":
        current = {price.model: price for price in await published_prices(db, provider)}
        if any(current.get(price.model) != price for price in settings.prices):
            raise AppError(409, "providers.prices_admin_required")
        return
    now = utcnow()
    for price in settings.prices:
        previous = await db.scalar(
            select(ModelPrice)
            .where(ModelPrice.model == _model_key(provider, price.model))
            .order_by(ModelPrice.valid_from.desc())
            .limit(1)
        )
        db.add(
            ModelPrice(
                model=_model_key(provider, price.model),
                valid_from=now,
                input=price.input,
                output=price.output,
                cache_read=price.cache_read,
                cache_write_5m=price.cache_write_5m,
                cache_write_1h=price.cache_write_1h,
                search_price=price.search_price,
                long_input_threshold=(
                    price.long_input_threshold
                    if price.long_input_threshold is not None
                    else previous.long_input_threshold
                    if previous is not None
                    else None
                ),
                long_multiplier=(
                    price.long_multiplier
                    if price.long_multiplier is not None
                    else previous.long_multiplier
                    if previous is not None
                    else None
                ),
            )
        )


async def save_connection(
    db: AsyncSession,
    *,
    scope: ProviderScope,
    actor: User,
    provider: ProviderId,
    body: ProviderSaveIn,
    ip: str | None,
    confirm: TotpConfirm | None = None,
) -> ProviderConnectionsOut:
    if body.settings.news_enabled and not PROVIDERS[provider].supports_news:
        raise AppError(409, "provider.news_budget_unsupported")
    if scope == "admin":
        if actor.role != "admin":
            raise AppError(403, "common.forbidden")
        await check_totp(db, actor, confirm, action="key_change")
    row = await active_connection(db, key_source=scope, user_id=actor.id, provider=provider)
    if body.key is not None:
        key = body.key
    elif row is not None:
        key = _decrypt(row)
    elif provider == "anthropic":
        try:
            key = await _legacy_key(db, scope, actor.id)
        except ClaudeStepError:
            raise AppError(400, "providers.key_required") from None
    else:
        raise AppError(400, "providers.key_required")
    # До сети проверяем чужие тарифы, затем освобождаем соединение с базой и код 2FA.
    if actor.role != "admin":
        await _write_prices(db, provider, body.settings, actor)
    await db.commit()
    checked = await check_anthropic_key(
        ProviderKey(key, provider=provider), models=body.settings.models()
    )
    _check_result(checked)
    await _lock_owner(db, scope, actor)
    current_active = await active_connection(db, key_source=scope, user_id=actor.id)
    row = await active_connection(db, key_source=scope, user_id=actor.id, provider=provider)
    cipher, version = crypto.encrypt_str(key, _aad(scope, actor.id, provider))
    if row is None:
        row = AiConnection(
            scope=scope,
            user_id=actor.id if scope == "own" else None,
            provider=provider,
            ciphertext=cipher,
            key_version=version,
            last4=key[-4:],
            active=current_active is None and provider == "anthropic",
        )
        db.add(row)
    row.ciphertext, row.key_version, row.last4 = cipher, version, key[-4:]
    row.verified_at = utcnow()
    row.config = body.settings.model_dump(mode="json")
    await _write_prices(db, provider, body.settings, actor)
    await write_audit(
        db,
        action="key_change",
        actor_id=actor.id,
        target_user_id=actor.id if scope == "own" else None,
        details={"provider": provider, "scope": scope, "last4": row.last4},
        ip=ip,
    )
    await db.commit()
    return await connections(db, scope=scope, actor=actor)


async def activate_connection(
    db: AsyncSession,
    *,
    scope: ProviderScope,
    actor: User,
    provider: ProviderId,
    ip: str | None,
    confirm: TotpConfirm | None = None,
) -> ProviderConnectionsOut:
    if scope == "admin":
        if actor.role != "admin":
            raise AppError(403, "common.forbidden")
        await check_totp(db, actor, confirm, action="agent_config_change")
    await _lock_owner(db, scope, actor)
    out = await connections(db, scope=scope, actor=actor)
    selected = next(item for item in out.connections if item.provider == provider)
    if not selected.ready:
        raise AppError(409, "providers.not_ready")
    await db.execute(
        update(AiConnection)
        .where(AiConnection.scope == scope, _owner_query(scope, actor.id))
        .values(active=False)
    )
    row = await active_connection(db, key_source=scope, user_id=actor.id, provider=provider)
    if row is not None:
        row.active = True
    if scope == "own":
        actor.ai_mode = "own"
    await write_audit(
        db,
        action="agent_config_change",
        actor_id=actor.id,
        target_user_id=actor.id if scope == "own" else None,
        details={"provider": provider, "scope": scope},
        ip=ip,
    )
    await db.commit()
    return await connections(db, scope=scope, actor=actor)


async def delete_connection(
    db: AsyncSession,
    *,
    scope: ProviderScope,
    actor: User,
    provider: ProviderId,
    ip: str | None,
    confirm: TotpConfirm | None = None,
) -> ProviderConnectionsOut:
    if scope == "admin":
        if actor.role != "admin":
            raise AppError(403, "common.forbidden")
        await check_totp(db, actor, confirm, action="key_change")
    await _lock_owner(db, scope, actor)
    active = await active_connection(db, key_source=scope, user_id=actor.id)
    effective = active.provider if active is not None else "anthropic"
    if effective == provider:
        raise AppError(409, "providers.active_delete")
    row = await active_connection(db, key_source=scope, user_id=actor.id, provider=provider)
    legacy_present = False
    if provider == "anthropic":
        if scope == "admin":
            settings = await get_app_settings(db)
            legacy_present = settings.anthropic_key_enc is not None
            settings.anthropic_key_enc = None
            settings.key_version = None
            settings.key_last4 = None
            settings.key_verified_at = None
        else:
            legacy_present = (
                await db.scalar(
                    select(UserSecret.id).where(
                        UserSecret.user_id == actor.id, UserSecret.kind == SECRET_KIND
                    )
                )
                is not None
            )
            await db.execute(
                delete(UserSecret).where(
                    UserSecret.user_id == actor.id, UserSecret.kind == SECRET_KIND
                )
            )
    if row is None and not legacy_present:
        raise AppError(404, "common.not_found")
    if row is not None:
        await db.execute(delete(AiConnection).where(AiConnection.id == row.id))
    await write_audit(
        db,
        action="key_change",
        actor_id=actor.id,
        target_user_id=actor.id if scope == "own" else None,
        details={"provider": provider, "scope": scope, "deleted": True},
        ip=ip,
    )
    await db.commit()
    return await connections(db, scope=scope, actor=actor)
