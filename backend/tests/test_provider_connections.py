"""Подключения провайдеров: права, шифрование, тарифы и явное переключение."""

from collections.abc import Sequence
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import ClaudeStepError
from app.agent.providers import ProviderKey
from app.core.errors import AppError
from app.db.models import AiConnection, ModelPrice, UserSecret
from app.schemas.providers import ProviderSaveIn
from app.services import provider_connections as service
from app.services.claude_key import KeyCheck
from app.services.sessions import utcnow
from tests.analysis_helpers import set_own_key
from tests.helpers_admin import admin_signed_in, error_code, signed_in
from tests.support import ClientFactory, LoginFn, TotpCodeFn, UserFactory

KEY = "sk-provider-test-" + "K" * 32
OTHER_KEY = "sk-provider-test-" + "Z" * 32


def body(*, key: str = KEY, price: str = "2") -> ProviderSaveIn:
    return ProviderSaveIn.model_validate(
        {
            "key": key,
            "settings": {
                "parse_model": "test-model",
                "news_model": "test-model",
                "analysis_model": "test-model",
                "prices": [{"model": "test-model", "input": price, "output": "10"}],
            },
        }
    )


@pytest.fixture
def key_check(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[str, ...]]]:
    seen: list[tuple[str, tuple[str, ...]]] = []

    async def check(key: str, *, models: Sequence[str] = ()) -> KeyCheck:
        assert isinstance(key, ProviderKey)
        seen.append((key.provider, tuple(models)))
        return KeyCheck("ok", models=tuple((model, True) for model in models))

    monkeypatch.setattr(service, "check_anthropic_key", check)
    return seen


async def seed_price(db: AsyncSession) -> None:
    db.add(
        ModelPrice(
            model="openai:test-model",
            valid_from=utcnow(),
            input=Decimal(2),
            output=Decimal(10),
            cache_read=Decimal(0),
            cache_write_5m=Decimal(0),
            cache_write_1h=Decimal(0),
            search_price=Decimal(0),
            long_input_threshold=None,
            long_multiplier=None,
        )
    )
    await db.commit()


def test_settings_require_explicit_complete_tariffs_and_safe_key() -> None:
    data = body().model_dump(mode="json")
    data["settings"]["prices"] = []
    with pytest.raises(ValidationError):
        ProviderSaveIn.model_validate(data)
    data = body().model_dump(mode="json")
    for unsafe in ("x" * 20 + "\r\nheader", "x" * 20 + "\tvalue", "ключ" * 20):
        data["key"] = unsafe
        with pytest.raises(ValidationError):
            ProviderSaveIn.model_validate(data)


async def test_admin_routes_require_admin_and_totp(
    db: AsyncSession,
    make_client: ClientFactory,
    make_user: UserFactory,
    login: LoginFn,
    key_check: list[tuple[str, tuple[str, ...]]],
    totp_code: TotpCodeFn,
) -> None:
    member = await signed_in(make_client, make_user, login)
    for method, path, payload in (
        ("GET", "/api/admin/ai/providers", None),
        ("PUT", "/api/admin/ai/providers/openai", body().model_dump(mode="json")),
        ("POST", "/api/admin/ai/providers/openai/activate", {}),
        ("DELETE", "/api/admin/ai/providers/openai", {}),
    ):
        response = await member.client.request(method, path, json=payload)
        assert response.status_code == 403
    admin = await admin_signed_in(make_client, make_user, login)
    payload = body().model_dump(mode="json")
    response = await admin.client.put("/api/admin/ai/providers/openai", json=payload)
    assert response.status_code == 403 and error_code(response) == "admin.totp_required"
    assert key_check == []
    payload["totp_code"] = await totp_code(admin.user)
    response = await admin.client.put("/api/admin/ai/providers/openai", json=payload)
    assert response.status_code == 200
    assert KEY not in response.text
    assert key_check == [("openai", ("test-model",))]
    connection = await db.scalar(select(AiConnection))
    assert connection is not None and KEY.encode() not in connection.ciphertext
    assert connection.user_id is None and not connection.active
    activate = await admin.client.post(
        "/api/admin/ai/providers/openai/activate",
        json={"totp_code": await totp_code(admin.user)},
    )
    assert activate.status_code == 200 and activate.json()["active_provider"] == "openai"


async def test_member_cannot_change_published_prices_or_other_owners(
    db: AsyncSession,
    make_client: ClientFactory,
    make_user: UserFactory,
    login: LoginFn,
    key_check: list[tuple[str, tuple[str, ...]]],
) -> None:
    await seed_price(db)
    first = await signed_in(make_client, make_user, login)
    second = await signed_in(make_client, make_user, login, ip="10.0.0.2")
    rejected = await first.client.put(
        "/api/me/ai-providers/openai", json=body(price="0").model_dump(mode="json")
    )
    assert rejected.status_code == 409
    assert error_code(rejected) == "providers.prices_admin_required"
    assert key_check == []
    assert await db.scalar(select(func.count()).select_from(ModelPrice)) == 1
    saved = await first.client.put(
        "/api/me/ai-providers/openai", json=body().model_dump(mode="json")
    )
    assert saved.status_code == 200
    own = next(row for row in saved.json()["connections"] if row["provider"] == "openai")
    assert own["has_key"] and own["last4"] == KEY[-4:] and not own["active"]
    other = await second.client.get("/api/me/ai-providers")
    own_other = next(row for row in other.json()["connections"] if row["provider"] == "openai")
    assert not own_other["has_key"] and own_other["last4"] is None
    assert own_other["published_prices"][0]["input"] == "2.0000"
    foreign = await second.client.get(f"/api/me/ai-providers?as_user={first.id}")
    assert foreign.status_code == 403
    deleted = await second.client.delete("/api/me/ai-providers/openai")
    assert deleted.status_code == 404
    assert await db.scalar(select(func.count()).select_from(AiConnection)) == 1


async def test_activation_pins_key_and_explicit_delete(
    db: AsyncSession,
    make_user: UserFactory,
    key_check: list[tuple[str, tuple[str, ...]]],
) -> None:
    await seed_price(db)
    member = await make_user()
    await service.save_connection(
        db,
        scope="own",
        actor=member.user,
        provider="openai",
        body=body(),
        ip=None,
    )
    out = await service.activate_connection(
        db,
        scope="own",
        actor=member.user,
        provider="openai",
        ip=None,
    )
    assert out.active_provider == "openai" and out.mode == "own"
    selected = await service.selected_connection(db, key_source="own", user_id=member.id)
    assert selected.key == KEY and selected.provider == "openai"
    assert KEY not in repr(selected)
    with pytest.raises(AppError) as blocked:
        await service.delete_connection(
            db, scope="own", actor=member.user, provider="openai", ip=None
        )
    assert blocked.value.code == "providers.active_delete"
    with pytest.raises(ClaudeStepError):
        await service.selected_connection(
            db, key_source="own", user_id=member.id, provider="gemini"
        )
    assert selected.key == KEY


async def test_failed_save_preserves_working_key(
    db: AsyncSession,
    make_user: UserFactory,
    key_check: list[tuple[str, tuple[str, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_price(db)
    member = await make_user()
    await service.save_connection(
        db,
        scope="own",
        actor=member.user,
        provider="openai",
        body=body(),
        ip=None,
    )

    async def rejected(key: str, *, models: Sequence[str] = ()) -> KeyCheck:
        return KeyCheck("rejected", 401)

    monkeypatch.setattr(service, "check_anthropic_key", rejected)
    with pytest.raises(AppError):
        await service.save_connection(
            db,
            scope="own",
            actor=member.user,
            provider="openai",
            body=body(key=OTHER_KEY),
            ip=None,
        )
    selected = await service.selected_connection(
        db,
        key_source="own",
        user_id=member.id,
        provider="openai",
    )
    assert selected.key == KEY


async def test_admin_own_connection_can_publish_prices(
    db: AsyncSession,
    make_user: UserFactory,
    key_check: list[tuple[str, tuple[str, ...]]],
) -> None:
    admin = await make_user(role="admin")
    saved = await service.save_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="openai",
        body=body(),
        ip=None,
    )
    assert next(row for row in saved.connections if row.provider == "openai").ready
    activated = await service.activate_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="openai",
        ip=None,
    )
    assert activated.mode == "own" and activated.active_provider == "openai"
    assert await db.scalar(select(func.count()).select_from(ModelPrice)) == 1


async def test_delete_inactive_legacy_key_never_restores_old_credential(
    db: AsyncSession,
    make_user: UserFactory,
    key_check: list[tuple[str, tuple[str, ...]]],
) -> None:
    admin = await make_user(role="admin")
    await set_own_key(db, admin.user, OTHER_KEY)
    await service.save_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="anthropic",
        body=body(),
        ip=None,
    )
    await service.save_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="openai",
        body=body(),
        ip=None,
    )
    await service.activate_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="openai",
        ip=None,
    )
    await service.delete_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="anthropic",
        ip=None,
    )
    assert await db.scalar(select(UserSecret).where(UserSecret.user_id == admin.id)) is None
    with pytest.raises(ClaudeStepError):
        await service.selected_connection(
            db, key_source="own", user_id=admin.id, provider="anthropic"
        )
    current = await service.selected_connection(db, key_source="own", user_id=admin.id)
    assert current.provider == "openai" and current.key == KEY


async def test_delete_legacy_only_key_is_explicit_and_active_key_is_protected(
    db: AsyncSession,
    make_user: UserFactory,
    key_check: list[tuple[str, tuple[str, ...]]],
) -> None:
    admin = await make_user(role="admin")
    await set_own_key(db, admin.user, OTHER_KEY)
    with pytest.raises(AppError) as active:
        await service.delete_connection(
            db,
            scope="own",
            actor=admin.user,
            provider="anthropic",
            ip=None,
        )
    assert active.value.code == "providers.active_delete"
    await service.save_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="openai",
        body=body(),
        ip=None,
    )
    await service.activate_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="openai",
        ip=None,
    )
    out = await service.delete_connection(
        db,
        scope="own",
        actor=admin.user,
        provider="anthropic",
        ip=None,
    )
    anthropic = next(row for row in out.connections if row.provider == "anthropic")
    assert not anthropic.has_key and out.active_provider == "openai"
