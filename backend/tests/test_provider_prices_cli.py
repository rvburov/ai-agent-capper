"""Публикация тарифов без ключа провайдера и платных вызовов."""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import cli
from app.db.models import AdminAuditLog, ModelPrice
from app.services.provider_connections import published_prices


@pytest.fixture(autouse=True)
def no_provider_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("publishing a tariff must not call a provider or ask for a key")

    monkeypatch.setattr(cli, "_ask_secret", forbidden)
    monkeypatch.setattr(cli, "_confirmed", forbidden)
    monkeypatch.setattr("app.agent.client.client_for", forbidden)


async def run(*args: str) -> int:
    return await asyncio.to_thread(cli.main, ["set-model-price", *args])


@pytest.mark.parametrize("provider", ["openai", "deepseek", "kimi", "qwen", "gemini"])
async def test_publish_without_any_provider_key(
    db: AsyncSession,
    capsys: pytest.CaptureFixture[str],
    provider: str,
) -> None:
    model = f"{provider}:test-model"
    assert (
        await run(
            model,
            "--input",
            "1.2345",
            "--output",
            "10",
            "--cache-read",
            "0.1234",
            "--search-price",
            "0.0123",
        )
        == 0
    )
    out = capsys.readouterr()
    assert model in out.out and "API не выполнялись" in out.out and not out.err
    row = await db.scalar(select(ModelPrice).where(ModelPrice.model == model))
    assert row is not None
    assert (row.input, row.output, row.cache_read, row.search_price) == (
        Decimal("1.2345"),
        Decimal(10),
        Decimal("0.1234"),
        Decimal("0.0123"),
    )
    audit = await db.scalar(select(AdminAuditLog))
    assert audit is not None and audit.actor_id is None
    assert audit.action == "agent_config_change"
    assert audit.details["provider"] == provider and audit.details["source"] == "terminal"
    assert audit.details["model"] == model


async def test_legacy_claude_identity_and_optional_prices_preserved(
    db: AsyncSession,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        await run(
            "claude-test-model",
            "--input",
            "2",
            "--output",
            "10",
            "--cache-read",
            "0.2",
            "--cache-write-5m",
            "2.5",
            "--cache-write-1h",
            "4",
            "--search-price",
            "0.01",
            "--long-input-threshold",
            "100000",
            "--long-multiplier",
            "2.5",
        )
        == 0
    )
    assert await run("anthropic:claude-test-model", "--input", "3", "--output", "12") == 0
    rows = list(await db.scalars(select(ModelPrice).order_by(ModelPrice.valid_from)))
    assert len(rows) == 2 and {row.model for row in rows} == {"claude-test-model"}
    latest = rows[-1]
    assert latest.input == 3 and latest.output == 12
    assert latest.cache_read == Decimal("0.2") and latest.cache_write_5m == Decimal("2.5")
    assert latest.cache_write_1h == 4 and latest.search_price == Decimal("0.01")
    assert latest.long_input_threshold == 100000 and latest.long_multiplier == Decimal("2.5")
    assert await asyncio.to_thread(cli.main, ["prices"]) == 0
    assert "claude-test-model" in capsys.readouterr().out


async def test_explicit_zero_prices_are_published(db: AsyncSession) -> None:
    assert await run("openai:free-test", "--input", "0", "--output", "0") == 0
    prices = await published_prices(db, "openai")
    assert len(prices) == 1 and prices[0].input == 0 and prices[0].output == 0


@pytest.mark.parametrize(
    "args",
    [
        ["gpt-5.5", "--input", "1", "--output", "2"],
        ["untrusted:test-model", "--input", "1", "--output", "2"],
        ["openai:test-model", "--input", "-1", "--output", "2"],
        ["openai:test-model", "--input", "1.23456", "--output", "2"],
        ["openai:test-model", "--input", "NaN", "--output", "2"],
        ["openai:test-model", "--input", "Infinity", "--output", "2"],
        ["openai:test-model", "--input", "1", "--output", "2", "--search-price", "-0.01"],
        ["openai:test-model", "--input", "1", "--output", "2", "--long-multiplier", "2"],
        [
            "openai:test-model",
            "--input",
            "1",
            "--output",
            "2",
            "--long-input-threshold",
            "1000",
            "--long-multiplier",
            "100",
        ],
    ],
)
async def test_invalid_tariffs_do_not_write(
    db: AsyncSession,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    assert await run(*args) == 1
    assert capsys.readouterr().err
    assert await db.scalar(select(func.count()).select_from(ModelPrice)) == 0
    assert await db.scalar(select(func.count()).select_from(AdminAuditLog)) == 0
