"""Настройки и доступ используют выбранного провайдера и владельца ключа."""

from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.config import (
    AgentConfig,
    config_from_overrides,
    load_agent_config,
    parse_setting,
    save_agent_config,
)
from app.agent.providers import ProviderId
from app.core.errors import AppError
from app.db.models import AiConnection, Analysis, AppSettings, ModelPrice, UserSecret
from app.schemas.providers import ProviderModelPrice, ProviderSettings
from app.services.ai_access import access_for, reserve_for_run, restart_access
from app.services.sessions import utcnow
from tests.support import UserFactory


async def _connection(
    db: AsyncSession,
    *,
    provider: ProviderId = "openai",
    user_id: int | None = None,
    model: str = "gpt-5.5",
    verified: bool = True,
    news_enabled: bool = False,
) -> AiConnection:
    settings = ProviderSettings(
        parse_model=model,
        news_model=model,
        analysis_model=model,
        postmortem_model=model,
        news_enabled=news_enabled,
        prices=[
            ProviderModelPrice(model=model, input=Decimal(1), output=Decimal(2)),
        ],
    )
    row = AiConnection(
        scope="admin" if user_id is None else "own",
        user_id=user_id,
        provider=provider,
        ciphertext=b"synthetic-encrypted-key",
        key_version=1,
        last4="ABCD",
        verified_at=utcnow() if verified else None,
        config=settings.model_dump(mode="json"),
        active=True,
    )
    db.add(row)
    await db.commit()
    return row


async def _price(db: AsyncSession, model: str) -> None:
    db.add(
        ModelPrice(
            model=model,
            valid_from=utcnow(),
            input=Decimal(1),
            output=Decimal(2),
            cache_read=Decimal(0),
            cache_write_5m=Decimal(0),
            cache_write_1h=Decimal(0),
            search_price=Decimal(0),
        )
    )
    await db.commit()


@pytest.mark.parametrize("provider", ["anthropic", "openai", "deepseek", "kimi", "qwen", "gemini"])
def test_provider_model_ids_are_qualified_and_bounded(provider: ProviderId) -> None:
    model = f"{provider}:vendor/model-1.0"
    assert AgentConfig(provider=provider, analysis_model=model).analysis_model == model
    longest = f"{provider}:" + "a" * 128
    assert AgentConfig(provider=provider, analysis_model=longest).analysis_model == longest
    with pytest.raises(ValueError):
        AgentConfig(analysis_model=longest + "a")
    assert AgentConfig().analysis_model == "claude-opus-5-5"


@pytest.mark.parametrize("model", ["gpt-5.5", "other:model", "openai:", "openai:model name"])
def test_unqualified_external_or_unknown_model_is_rejected(model: str) -> None:
    with pytest.raises(ValueError):
        AgentConfig(analysis_model=model)


def test_legacy_overrides_cannot_select_another_provider() -> None:
    config = config_from_overrides(
        {"provider": "openai", "analysis_model": "openai:gpt-5.5", "analysis_parallel": 2}
    )
    assert config.provider == "anthropic" and config.analysis_model == "claude-opus-5-5"
    assert config.analysis_parallel == 2
    for name, value in (("provider", "openai"), ("analysis_model", "openai:gpt-5.5")):
        with pytest.raises(AppError):
            parse_setting(name, value)


async def test_cli_config_cannot_override_runtime_provider(db: AsyncSession) -> None:
    for changes, reset in (
        ({"provider": "openai"}, ()),
        ({"analysis_model": "openai:gpt-5.5"}, ()),
        ({}, ("provider",)),
    ):
        with pytest.raises(AppError):
            await save_agent_config(db, changes=changes, reset=reset, actor_id=None)
        await db.rollback()
    assert not (await db.get_one(AppSettings, 1)).agent_config
    saved = await save_agent_config(
        db, changes={"analysis_model": "claude-sonnet-5-5"}, actor_id=None
    )
    assert saved.provider == "anthropic" and saved.analysis_model == "claude-sonnet-5-5"


async def test_runtime_config_uses_key_owner_and_preserves_other_settings(
    db: AsyncSession, make_user: UserFactory
) -> None:
    member = await make_user(ai_mode="own")
    app_settings = await db.get_one(AppSettings, 1)
    app_settings.agent_config = {"analysis_parallel": 2, "news_enabled": True}
    await _connection(db)
    await _connection(db, provider="qwen", user_id=member.id, model="qwen-plus")

    admin = await load_agent_config(db)
    own = await load_agent_config(db, key_source="own", user_id=member.id)
    assert admin.provider == "openai"
    assert admin.models() == ("openai:gpt-5.5",)
    assert admin.postmortem_model == admin.eval_alt_model == "openai:gpt-5.5"
    assert own.provider == "qwen"
    assert own.models() == ("qwen:qwen-plus",)
    assert own.postmortem_model == own.eval_alt_model == "qwen:qwen-plus"
    assert own.analysis_parallel == admin.analysis_parallel == 2
    assert not own.news_enabled and not admin.news_enabled


async def test_anthropic_connection_preserves_existing_model_names(db: AsyncSession) -> None:
    await _connection(db, provider="anthropic", model="claude-sonnet-5-5")
    config = await load_agent_config(db)
    assert config.provider == "anthropic"
    assert config.models() == ("claude-sonnet-5-5",)
    assert config.postmortem_model == "claude-sonnet-5-5"


async def test_shared_provider_access_needs_no_legacy_anthropic_key(
    db: AsyncSession, make_user: UserFactory
) -> None:
    member = await make_user()
    await _connection(db)
    await _price(db, "openai:gpt-5.5")
    assert (await db.get_one(AppSettings, 1)).anthropic_key_enc is None

    access = await access_for(db, member.user, estimate_usd=Decimal("0.10"))
    assert access.allowed
    assert access.key_source == "admin" and access.has_key
    assert access.key_last4 == "ABCD"


async def test_own_provider_access_uses_own_models_without_shared_key_or_prices(
    db: AsyncSession, make_user: UserFactory
) -> None:
    member = await make_user(ai_mode="own")
    app_settings = await db.get_one(AppSettings, 1)
    app_settings.monthly_budget_usd = Decimal(0)
    await _connection(db, model="admin-model")
    await _connection(db, provider="qwen", user_id=member.id, model="qwen-plus")
    await _price(db, "qwen:qwen-plus")

    access = await access_for(db, member.user, estimate_usd=Decimal("0.10"))
    assert access.allowed
    assert access.key_source == "own" and access.has_key
    assert access.budget_usd is None and access.monthly_limit_usd is None


@pytest.mark.parametrize("own", [False, True])
async def test_unverified_selected_connection_does_not_fall_back_to_legacy_key(
    db: AsyncSession, make_user: UserFactory, own: bool
) -> None:
    member = await make_user(ai_mode="own" if own else "shared")
    app_settings = await db.get_one(AppSettings, 1)
    app_settings.anthropic_key_enc = b"synthetic-old-admin-key"
    app_settings.key_version = 1
    if own:
        db.add(
            UserSecret(
                user_id=member.id,
                kind="anthropic_key",
                ciphertext=b"synthetic-old-own-key",
                key_version=1,
                last4="OLD1",
                verified_at=utcnow(),
            )
        )
    await _connection(db, user_id=member.id if own else None, verified=False)
    await _price(db, "openai:gpt-5.5")

    access = await access_for(db, member.user, estimate_usd=Decimal("0.10"))
    assert not access.has_key
    assert access.reason == ("ai.no_own_key" if own else "ai.no_admin_key")


async def test_existing_analysis_keeps_provider_and_models_after_global_switch(
    db: AsyncSession, make_user: UserFactory
) -> None:
    member = await make_user()
    old = await _connection(db)
    config = await load_agent_config(db)
    analysis = Analysis(
        user_id=member.id,
        input_text="synthetic match",
        status="needs_confirmation",
        provider="openai",
        checkpoint={"provider_config": config.model_dump(mode="json")},
    )
    db.add(analysis)
    old.active = False
    await db.commit()
    await _connection(db, provider="kimi", model="kimi-k3")
    await _price(db, "openai:gpt-5.5")

    assert (await load_agent_config(db)).provider == "kimi"
    assert (await load_agent_config(db, provider="openai")).provider == "openai"
    pinned = await access_for(db, member.user, estimate_usd=Decimal("0.10"), provider="openai")
    assert pinned.allowed
    # Даже правка моделей сохраненного подключения не меняет уже оплаченный анализ.
    old.config = {
        **old.config,
        "parse_model": "new-model",
        "news_model": "new-model",
        "analysis_model": "new-model",
        "postmortem_model": "new-model",
    }
    await db.commit()
    assert (await restart_access(db, member.user, analysis, estimate_usd=Decimal("0.10"))).allowed
    reserved = await reserve_for_run(db, member.user, analysis, estimate_usd=Decimal("0.10"))
    assert reserved.key_source == "admin"
    assert analysis.provider == "openai"
    assert analysis.checkpoint["provider_config"]["analysis_model"] == "openai:gpt-5.5"
    await db.commit()

    app_settings = await db.get_one(AppSettings, 1)
    app_settings.anthropic_key_enc = b"synthetic-legacy-key"
    app_settings.key_version = 1
    await db.delete(old)
    await db.commit()
    missing = await access_for(
        db, member.user, estimate_usd=Decimal("0.10"), provider="openai", config=config
    )
    assert not missing.has_key and missing.reason == "ai.no_admin_key"
    assert missing.key_last4 is None
