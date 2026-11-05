"""Провайдер проходит весь конвейер; переключение не меняет уже закрепленный анализ."""

from collections.abc import Iterator
from decimal import Decimal

import pytest
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.agent.providers import ProviderId
from app.core.security import crypto
from app.db.models import AgentRun, AiConnection, Analysis, MatchAssessment, ModelPrice, User
from app.schemas.analyses import ConfirmIn
from app.schemas.providers import ProviderModelPrice, ProviderScope, ProviderSettings
from app.services import analyses
from app.services.sessions import utcnow
from tests.analysis_helpers import (
    event_in,
    install,
    make_analysis,
    run,
    seed_world,
    set_admin_key,
)
from tests.claude_mock import KEY, OTHER_KEY, seed_prices
from tests.fake_claude import FakeClaude
from tests.support import UserFactory

RAW_MODEL = "test-model"
TEXT = "Синнер vs Руне, Шанхай, хард\nКэфы: П1 = 1.30, П2 = 3.60"


@pytest.fixture
def fake() -> Iterator[FakeClaude]:
    yield from install(FakeClaude())


async def connection(
    db: AsyncSession,
    *,
    provider: ProviderId,
    scope: ProviderScope,
    user: User,
    key: str = OTHER_KEY,
    active: bool = True,
) -> AiConnection:
    price = ProviderModelPrice(
        model=RAW_MODEL,
        input=Decimal(2),
        output=Decimal(10),
        cache_read=Decimal("0.2"),
        cache_write_5m=Decimal("2.5"),
    )
    config = ProviderSettings(
        parse_model=RAW_MODEL,
        news_model=RAW_MODEL,
        analysis_model=RAW_MODEL,
        news_enabled=False,
        prices=[price],
    )
    owner = user.id if scope == "own" else 0
    ciphertext, version = crypto.encrypt_str(
        key,
        crypto.aad_for("ai_connections.key", f"{scope}:{owner}:{provider}"),
    )
    row = AiConnection(
        scope=scope,
        user_id=user.id if scope == "own" else None,
        provider=provider,
        ciphertext=ciphertext,
        key_version=version,
        last4=key[-4:],
        verified_at=utcnow(),
        config=config.model_dump(mode="json"),
        active=active,
    )
    db.add(row)
    db.add(
        ModelPrice(
            model=f"{provider}:{RAW_MODEL}",
            valid_from=utcnow(),
            input=price.input,
            output=price.output,
            cache_read=price.cache_read,
            cache_write_5m=price.cache_write_5m,
            cache_write_1h=price.cache_write_1h,
            search_price=price.search_price,
            long_input_threshold=None,
            long_multiplier=None,
        )
    )
    await db.commit()
    return row


async def queued(db: AsyncSession, redis: Redis, user: User, world: dict[str, int]) -> Analysis:
    parsed = await analyses.create_from_text(db, redis, user, TEXT)
    assert parsed.status == "needs_confirmation"

    async def enqueue(analysis_id: int, attempt: int, job_id: str) -> None:
        return None

    return await analyses.start_run(
        db,
        redis,
        user,
        parsed.id,
        ConfirmIn(events=[event_in(world, "sinner", "rune")], bank=Decimal(10000)),
        enqueue=enqueue,
    )


@pytest.mark.parametrize("provider", ["openai", "deepseek", "kimi", "qwen", "gemini"])
@pytest.mark.parametrize("scope", ["admin", "own"])
async def test_external_provider_text_and_worker_use_correct_scope(
    db: AsyncSession,
    engine: AsyncEngine,
    redis: Redis,
    make_user: UserFactory,
    fake: FakeClaude,
    provider: ProviderId,
    scope: ProviderScope,
) -> None:
    world = await seed_world(db, engine)
    member = await make_user(ai_mode="own" if scope == "own" else "shared")
    await connection(db, provider=provider, scope=scope, user=member.user)
    started = await queued(db, redis, member.user, world)
    assert started.provider == provider and started.key_source == scope
    assert await run(engine, redis, started.id) == "done"
    rows = list(await db.scalars(select(AgentRun).where(AgentRun.analysis_id == started.id)))
    assert {row.kind for row in rows} == {"parse", "analysis"}
    assert {row.provider for row in rows} == {provider}
    assert {row.model for row in rows} == {f"{provider}:{RAW_MODEL}"}
    assert {row.key_source for row in rows} == {scope}
    assert all(row.cost_usd > 0 and not row.batch for row in rows)
    assert fake.keys and set(fake.keys) == {OTHER_KEY}
    final = await db.get_one(Analysis, started.id, populate_existing=True)
    assert final.cost_usd == sum((row.cost_usd for row in rows), Decimal(0))
    assert final.checkpoint["provider_config"]["provider"] == provider


@pytest.mark.parametrize("scope", ["admin", "own"])
async def test_queued_analysis_keeps_provider_after_active_switch(
    db: AsyncSession,
    engine: AsyncEngine,
    redis: Redis,
    make_user: UserFactory,
    fake: FakeClaude,
    scope: ProviderScope,
) -> None:
    world = await seed_world(db, engine)
    member = await make_user(ai_mode="own" if scope == "own" else "shared")
    old = await connection(db, provider="openai", scope=scope, user=member.user, key=KEY)
    new = await connection(
        db,
        provider="deepseek",
        scope=scope,
        user=member.user,
        active=False,
    )
    started = await queued(db, redis, member.user, world)
    await db.execute(update(AiConnection).where(AiConnection.id == old.id).values(active=False))
    await db.execute(update(AiConnection).where(AiConnection.id == new.id).values(active=True))
    await db.commit()
    assert await run(engine, redis, started.id) == "done"
    rows = list(await db.scalars(select(AgentRun).where(AgentRun.analysis_id == started.id)))
    assert {row.provider for row in rows} == {"openai"}
    assert {row.model for row in rows} == {f"openai:{RAW_MODEL}"}
    assert set(fake.keys) == {KEY}
    assert len(fake.calls("analysis")) == 1


async def test_assessment_cache_isolated_by_provider(
    db: AsyncSession,
    engine: AsyncEngine,
    redis: Redis,
    make_user: UserFactory,
    fake: FakeClaude,
) -> None:
    world = await seed_world(db, engine)
    member = await make_user(ai_mode="own")
    first = await connection(db, provider="openai", scope="own", user=member.user)
    second = await connection(
        db,
        provider="deepseek",
        scope="own",
        user=member.user,
        active=False,
    )
    one = await make_analysis(db, redis, member.user, world, ("sinner", "rune"))
    assert await run(engine, redis, one) == "done"
    await db.execute(update(AiConnection).where(AiConnection.id == first.id).values(active=False))
    await db.execute(update(AiConnection).where(AiConnection.id == second.id).values(active=True))
    await db.commit()
    two = await make_analysis(db, redis, member.user, world, ("sinner", "rune"))
    assert await run(engine, redis, two) == "done"
    assert {call["model"] for call in fake.calls("analysis")} == {
        f"openai:{RAW_MODEL}",
        f"deepseek:{RAW_MODEL}",
    }
    cached = list(await db.scalars(select(MatchAssessment)))
    assert {row.model for row in cached} == {f"openai:{RAW_MODEL}", f"deepseek:{RAW_MODEL}"}


async def test_legacy_anthropic_still_runs_without_new_connection(
    db: AsyncSession,
    engine: AsyncEngine,
    redis: Redis,
    make_user: UserFactory,
    fake: FakeClaude,
) -> None:
    world = await seed_world(db, engine)
    await set_admin_key(db)
    await seed_prices(db)
    member = await make_user()
    started = await make_analysis(db, redis, member.user, world, ("sinner", "rune"))
    assert await run(engine, redis, started) == "done"
    rows = list(await db.scalars(select(AgentRun).where(AgentRun.analysis_id == started)))
    assert {row.provider for row in rows} == {"anthropic"}
    assert {row.model for row in rows} == {"claude-sonnet-5-5", "claude-opus-5-5"}
    assert set(fake.keys) == {KEY}
