"""Общие и личные подключения ИИ; чужие личные ключи через эти маршруты недоступны."""

from fastapi import APIRouter, Depends

from app.agent.providers import ProviderId
from app.api.routes.admin import Confirm
from app.core.deps import AdminUser, ClientIp, CurrentUser, DbSession, RedisClient, require_admin
from app.schemas.providers import (
    ProviderConfirmIn,
    ProviderConnectionsOut,
    ProviderSaveIn,
)
from app.services import provider_connections
from app.services.ai_budget import hit_key_check_limit

router = APIRouter(tags=["ai-providers"])
admin_router = APIRouter(
    prefix="/admin/ai/providers", tags=["ai-providers"], dependencies=[Depends(require_admin)]
)


@admin_router.get("")
async def get_admin_providers(db: DbSession, actor: AdminUser) -> ProviderConnectionsOut:
    return await provider_connections.connections(db, scope="admin", actor=actor)


@admin_router.put("/{provider}")
async def save_admin_provider(
    provider: ProviderId,
    body: ProviderSaveIn,
    db: DbSession,
    actor: AdminUser,
    redis: RedisClient,
    ip: ClientIp,
    confirm: Confirm,
) -> ProviderConnectionsOut:
    await hit_key_check_limit(redis, actor.id, ip)
    return await provider_connections.save_connection(
        db,
        scope="admin",
        actor=actor,
        provider=provider,
        body=body,
        ip=ip,
        confirm=confirm.with_code(body.totp_code),
    )


@admin_router.post("/{provider}/activate")
async def activate_admin_provider(
    provider: ProviderId,
    body: ProviderConfirmIn,
    db: DbSession,
    actor: AdminUser,
    ip: ClientIp,
    confirm: Confirm,
) -> ProviderConnectionsOut:
    return await provider_connections.activate_connection(
        db,
        scope="admin",
        actor=actor,
        provider=provider,
        ip=ip,
        confirm=confirm.with_code(body.totp_code),
    )


@admin_router.delete("/{provider}")
async def delete_admin_provider(
    provider: ProviderId,
    body: ProviderConfirmIn,
    db: DbSession,
    actor: AdminUser,
    ip: ClientIp,
    confirm: Confirm,
) -> ProviderConnectionsOut:
    return await provider_connections.delete_connection(
        db,
        scope="admin",
        actor=actor,
        provider=provider,
        ip=ip,
        confirm=confirm.with_code(body.totp_code),
    )


@router.get("/me/ai-providers")
async def get_own_providers(db: DbSession, actor: CurrentUser) -> ProviderConnectionsOut:
    return await provider_connections.connections(db, scope="own", actor=actor)


@router.put("/me/ai-providers/{provider}")
async def save_own_provider(
    provider: ProviderId,
    body: ProviderSaveIn,
    db: DbSession,
    actor: CurrentUser,
    redis: RedisClient,
    ip: ClientIp,
) -> ProviderConnectionsOut:
    await hit_key_check_limit(redis, actor.id, ip)
    return await provider_connections.save_connection(
        db,
        scope="own",
        actor=actor,
        provider=provider,
        body=body,
        ip=ip,
    )


@router.post("/me/ai-providers/{provider}/activate")
async def activate_own_provider(
    provider: ProviderId,
    db: DbSession,
    actor: CurrentUser,
    ip: ClientIp,
    body: ProviderConfirmIn | None = None,
) -> ProviderConnectionsOut:
    return await provider_connections.activate_connection(
        db,
        scope="own",
        actor=actor,
        provider=provider,
        ip=ip,
    )


@router.delete("/me/ai-providers/{provider}")
async def delete_own_provider(
    provider: ProviderId,
    db: DbSession,
    actor: CurrentUser,
    ip: ClientIp,
) -> ProviderConnectionsOut:
    return await provider_connections.delete_connection(
        db,
        scope="own",
        actor=actor,
        provider=provider,
        ip=ip,
    )


router.include_router(admin_router)
