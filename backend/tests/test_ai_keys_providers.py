"""Совместимость старых действий с ключами и отдельных подключений провайдеров."""

from collections.abc import Iterator

import httpx2
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.providers import ProviderId
from app.core.errors import AppError
from app.core.i18n import has_key
from app.core.security import crypto
from app.db.models import AiConnection, AppSettings, UserSecret
from app.services.ai_keys import (
    admin_set_ai_mode,
    check_own_key,
    decide_return,
    delete_own_key,
    own_key_status,
    report_key_failure,
    request_return,
    save_own_key,
    set_ai_mode,
)
from app.services.sessions import utcnow
from tests.claude_mock import KEY, ClaudeMock, installed_mock, model_info, models_list
from tests.support import UserFactory

MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5")


def test_external_key_failure_texts_exist_for_notifications_and_push() -> None:
    for variant in ("provider", "provider_billing", "admin_provider", "admin_provider_billing"):
        for section in ("notifications", "push"):
            assert has_key(f"{section}.ai_key_failed.{variant}.title")
            assert has_key(f"{section}.ai_key_failed.{variant}.body")


@pytest.fixture
def claude() -> Iterator[ClaudeMock]:
    yield from installed_mock()


async def _connection(
    db: AsyncSession,
    *,
    user_id: int | None = None,
    provider: ProviderId = "openai",
    active: bool = True,
) -> AiConnection:
    row = AiConnection(
        scope="admin" if user_id is None else "own",
        user_id=user_id,
        provider=provider,
        ciphertext=b"synthetic-provider-ciphertext",
        key_version=1,
        last4="NEW1",
        verified_at=utcnow(),
        active=active,
        config={
            "parse_model": "api-model",
            "news_model": "api-model",
            "analysis_model": "api-model",
            "postmortem_model": "api-model",
            "news_enabled": False,
            "prices": [{"model": "api-model", "input": 1, "output": 2}],
        },
    )
    db.add(row)
    await db.commit()
    return row


async def _legacy_keys(db: AsyncSession, user_id: int) -> tuple[AppSettings, UserSecret]:
    settings = await db.get_one(AppSettings, 1)
    settings.anthropic_key_enc, settings.key_version = crypto.encrypt_str(
        KEY, crypto.aad_for(crypto.AAD_ADMIN_KEY, 1)
    )
    settings.key_verified_at = utcnow()
    ciphertext, version = crypto.encrypt_str(KEY, crypto.aad_for(crypto.AAD_USER_SECRET, user_id))
    secret = UserSecret(
        user_id=user_id,
        kind="anthropic_key",
        ciphertext=ciphertext,
        key_version=version,
        last4=KEY[-4:],
        verified_at=utcnow(),
        last_error=None,
    )
    db.add(secret)
    await db.commit()
    return settings, secret


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("code", ["ai.key_rejected", "ai.billing"])
async def test_failure_changes_only_pinned_provider_and_keeps_legacy_keys(
    db: AsyncSession, make_user: UserFactory, own: bool, code: str
) -> None:
    admin = await make_user(role="admin")
    member = await make_user(ai_mode="own")
    settings, secret = await _legacy_keys(db, member.id)
    old_admin_date, old_own_date = settings.key_verified_at, secret.verified_at
    pinned = await _connection(db, user_id=member.id if own else None, active=False)
    current = await _connection(db, user_id=member.id if own else None, provider="kimi")
    pinned_date, current_date = pinned.verified_at, current.verified_at

    [note] = await report_key_failure(
        db, "own" if own else "admin", member.id, code, provider="openai"
    )
    await db.commit()
    assert pinned.verified_at == (None if code == "ai.key_rejected" else pinned_date)
    assert current.verified_at == current_date
    assert settings.key_verified_at == old_admin_date
    assert secret.verified_at == old_own_date and secret.last_error is None
    assert note.user_id == (member.id if own else admin.id)
    assert "Claude" not in note.title + note.body
    assert "Anthropic" not in note.title + note.body
    assert note.link == ("/profile/key" if own else "/admin/key")
    assert (
        await report_key_failure(db, "own" if own else "admin", member.id, code, provider="openai")
        == []
    )


async def test_failure_without_provider_argument_targets_new_active_connection(
    db: AsyncSession, make_user: UserFactory
) -> None:
    member = await make_user(ai_mode="own")
    _, secret = await _legacy_keys(db, member.id)
    connection = await _connection(db, user_id=member.id)
    await report_key_failure(db, "own", member.id, "ai.key_rejected")
    await db.commit()
    assert connection.verified_at is None
    assert secret.verified_at is not None and secret.last_error is None


async def test_own_key_compatibility_status_and_mode_support_external_provider(
    db: AsyncSession, make_user: UserFactory
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    connection = await _connection(db, user_id=member.id)
    status = await own_key_status(db, member.user)
    assert status.has_key and status.last4 == "NEW1" and status.verified_at is not None
    assert status.last_error is None
    assert (await set_ai_mode(db, member.user, "own")).mode == "own"

    await admin_set_ai_mode(db, member.id, "shared", actor=admin.user)
    connection_id = connection.id
    connection.verified_at = None
    await db.commit()
    status = await own_key_status(db, member.user)
    assert status.has_key and status.last_error == "ai.key_rejected"
    with pytest.raises(AppError) as invalid:
        await set_ai_mode(db, member.user, "own")
    assert invalid.value.code == "ai.no_own_key"
    await db.rollback()
    await db.refresh(member.user)
    await db.refresh(admin.user)
    connection = await db.get_one(AiConnection, connection_id)
    connection.verified_at = utcnow()
    await db.commit()
    await admin_set_ai_mode(db, member.id, "own", actor=admin.user)
    assert (await own_key_status(db, member.user)).mode == "own"


async def test_legacy_save_and_check_use_anthropic_models_when_other_provider_is_active(
    db: AsyncSession, make_user: UserFactory, claude: ClaudeMock
) -> None:
    member = await make_user()
    await _connection(db)
    own = await _connection(db, user_id=member.id, provider="kimi")
    for _ in range(2):
        claude.add(httpx2.Response(200, json=models_list()))
        for model in MODELS:
            claude.add(httpx2.Response(200, json=model_info(model)))
    await save_own_key(db, member.user, KEY)
    await check_own_key(db, member.user)
    assert [request.url.path for request in claude.requests] == [
        "/v1/models",
        *(f"/v1/models/{model}" for model in MODELS),
    ] * 2
    assert own.active and own.verified_at is not None


@pytest.mark.parametrize("action", ["delete", "approved_return", "admin_self_return"])
async def test_removing_personal_keys_clears_all_own_connections_only(
    db: AsyncSession, make_user: UserFactory, action: str
) -> None:
    admin = await make_user(role="admin")
    owner = await make_user(
        role="admin" if action == "admin_self_return" else "member", ai_mode="own"
    )
    other = await make_user(ai_mode="own")
    await _legacy_keys(db, owner.id)
    await _connection(db, user_id=owner.id)
    await _connection(db, user_id=owner.id, provider="kimi", active=False)
    kept_own = await _connection(db, user_id=other.id)
    kept_shared = await _connection(db)

    if action == "delete":
        status = await delete_own_key(db, owner.user)
        assert not status.has_key and status.mode == "own"
    elif action == "approved_return":
        await request_return(db, owner.user)
        await decide_return(db, owner.id, approve=True, actor=admin.user)
    else:
        status = await set_ai_mode(db, owner.user, "shared")
        assert not status.has_key and status.mode == "shared"

    assert (
        await db.scalar(
            select(func.count()).select_from(UserSecret).where(UserSecret.user_id == owner.id)
        )
        == 0
    )
    assert (
        await db.scalar(
            select(func.count()).select_from(AiConnection).where(AiConnection.user_id == owner.id)
        )
        == 0
    )
    assert await db.get(AiConnection, kept_own.id) is not None
    assert await db.get(AiConnection, kept_shared.id) is not None
