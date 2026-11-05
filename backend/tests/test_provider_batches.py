"""Фоновая очередь других API: сохранение, обычная цена и защита от двойной оплаты."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import anthropic
import httpx2
import pytest
from anthropic.types.messages.batch_create_params import Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import batches, provider_batches
from app.agent.errors import ClaudeStepError
from app.agent.providers import ProviderKey
from app.db.models import AgentRun, BatchJob, EvalRun, ModelPrice, ProviderBatch, StrategyVersion
from app.services.sessions import utcnow
from app.workers import jobs
from tests.claude_mock import KEY, ClaudeMock, stream_body, text_message


def _request(custom_id: str) -> Request:
    return {
        "custom_id": custom_id,
        "params": {
            "model": "openai:gpt-test",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "Досье архива"}],
        },
    }


def _client(mock: ClaudeMock, provider: str = "openai") -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        api_key=ProviderKey(KEY, provider=provider),
        http_client=mock.http_client(),
        max_retries=0,
    )


@pytest.fixture
async def client() -> AsyncIterator[tuple[anthropic.AsyncAnthropic, ClaudeMock]]:
    mock = ClaudeMock()
    api = _client(mock)
    try:
        yield api, mock
    finally:
        await api.close()


def test_full_price_for_ordinary_background_calls() -> None:
    price = ModelPrice(
        model="openai:gpt-test",
        input=Decimal(2),
        output=Decimal(4),
        cache_read=Decimal(1),
        cache_write_5m=Decimal(3),
        cache_write_1h=Decimal(4),
        search_price=Decimal(0),
        long_input_threshold=None,
        long_multiplier=None,
    )
    assert batches.request_estimate_usd(price, input_tokens=1000, output_tokens=1000) == Decimal(
        "0.006"
    )
    assert batches.request_worst_usd(price, input_tokens=1000, max_tokens=1000) == Decimal("0.007")
    price.model = "claude-sonnet-5-5"
    assert batches.request_estimate_usd(price, input_tokens=1000, output_tokens=1000) == Decimal(
        "0.003"
    )


def test_summary_has_real_pending_and_finished_counts() -> None:
    row = ProviderBatch(
        id="local_test",
        provider="openai",
        created_at=datetime(2026, 11, 5, tzinfo=UTC),
        state={"entries": [{"status": "pending"}, {"status": "succeeded"}]},
    )
    pending = provider_batches.summary(row)
    assert pending.processing_status == "in_progress"
    assert pending.request_counts.processing == 1 and pending.request_counts.succeeded == 1
    row.state = {"entries": [{"status": "canceled"}, {"status": "succeeded"}]}
    done = provider_batches.summary(row)
    assert done.processing_status == "ended" and done.results_url == "local://local_test"


async def test_queue_survives_client_restart_and_results_do_not_repeat_api(
    db: AsyncSession, client: tuple[anthropic.AsyncAnthropic, ClaudeMock]
) -> None:
    api, mock = client
    created = await batches.create_batch(api, [_request("first"), _request("second")])
    assert created.id.startswith("local_") and not mock.requests
    mock.add(text_message('{"p":0.6}', model="openai:gpt-test"))
    polled = await batches.retrieve(api, created.id)
    assert polled.processing_status == "in_progress" and len(mock.requests) == 1
    stored = await db.get_one(ProviderBatch, created.id)
    assert "params" not in stored.state["entries"][0]
    assert "params" in stored.state["entries"][1]
    # Новый клиент читает ту же очередь из PostgreSQL, а не из памяти процесса.
    other_mock = ClaudeMock().add(text_message('{"p":0.7}', model="openai:gpt-test"))
    async with _client(other_mock) as other:
        done = await batches.retrieve(other, created.id)
        assert done.processing_status == "ended"
        first_read = [item async for item in batches.iter_results(other, created.id)]
        second_read = [item async for item in batches.iter_results(other, created.id)]
    assert [item.custom_id for item in first_read] == ["first", "second"]
    assert first_read == second_read and len(other_mock.requests) == 1
    assert all(not item.usage.batch and item.usage.output_tokens > 0 for item in first_read)


async def test_cancel_only_pending_and_key_provider_isolation(
    db: AsyncSession, client: tuple[anthropic.AsyncAnthropic, ClaudeMock]
) -> None:
    api, mock = client
    created = await batches.create_batch(api, [_request("first"), _request("second")])
    mock.add(text_message("{}", model="openai:gpt-test"))
    await batches.retrieve(api, created.id)
    async with _client(ClaudeMock(), "gemini") as wrong:
        with pytest.raises(ClaudeStepError, match=r"ai\.no_key"):
            await batches.retrieve(wrong, created.id)
    done = await batches.cancel_batch(api, created.id)
    assert done.processing_status == "ended" and done.request_counts.canceled == 1
    items = [item async for item in batches.iter_results(api, created.id)]
    assert [item.kind for item in items] == [batches.SUCCEEDED, batches.CANCELED]
    assert len(mock.requests) == 1 and items[1].usage.total_tokens == 0


async def test_abandoned_paid_request_is_never_automatically_repeated(
    db: AsyncSession, client: tuple[anthropic.AsyncAnthropic, ClaudeMock]
) -> None:
    api, mock = client
    created = await batches.create_batch(api, [_request("first")])
    row = await db.get_one(ProviderBatch, created.id)
    row.state = {
        "entries": [
            {"custom_id": "first", "params": _request("first")["params"], "status": "inflight"}
        ]
    }
    await db.commit()
    with pytest.raises(batches.BatchLost, match=provider_batches.INTERRUPTED):
        await batches.retrieve(api, created.id)
    assert not mock.requests
    await db.refresh(row)
    assert row.state["lost"] is True
    with pytest.raises(batches.BatchLost, match=provider_batches.INTERRUPTED):
        await batches.retrieve(api, created.id)


async def test_timeout_keeps_uncertain_payment_reserved_instead_of_retrying(
    db: AsyncSession, client: tuple[anthropic.AsyncAnthropic, ClaudeMock]
) -> None:
    api, mock = client
    created = await batches.create_batch(api, [_request("first")])
    mock.add(httpx2.ReadTimeout("response did not arrive"))
    with pytest.raises(batches.BatchLost, match=provider_batches.INTERRUPTED):
        await batches.retrieve(api, created.id)
    with pytest.raises(batches.BatchLost, match=provider_batches.INTERRUPTED):
        await batches.retrieve(api, created.id)
    assert len(mock.requests) == 1


async def test_parallel_polls_do_not_send_same_paid_request_twice(db: AsyncSession) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[httpx2.Request] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        entered.set()
        await release.wait()
        return httpx2.Response(
            200,
            text=stream_body(text_message("{}", model="openai:gpt-test")),
            headers={"content-type": "text/event-stream", "request-id": "req_parallel"},
        )

    async with anthropic.AsyncAnthropic(
        api_key=ProviderKey(KEY, provider="openai"),
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(respond)),
    ) as api:
        created = await batches.create_batch(api, [_request("first")])
        task = asyncio.create_task(batches.retrieve(api, created.id))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            waiting = await batches.retrieve(api, created.id)
            assert waiting.processing_status == "in_progress" and len(calls) == 1
        finally:
            release.set()
            done = await task
        assert done.processing_status == "ended" and len(calls) == 1


async def test_pending_job_can_find_durable_local_queue(
    db: AsyncSession, client: tuple[anthropic.AsyncAnthropic, ClaudeMock]
) -> None:
    api, mock = client
    job = await batches.open_job(
        db,
        kind="postmortem",
        requests=1,
        worst_usd=Decimal(1),
        params={"model": "openai:gpt-test"},
        custom_ids=["first"],
    )
    await db.commit()
    created = await batches.create_batch(api, [_request("first")])
    recovered = await batches.find_batch(db, api, job)
    assert recovered is not None and recovered.id == created.id and not mock.requests


async def test_native_batch_id_cannot_be_sent_to_other_provider(
    client: tuple[anthropic.AsyncAnthropic, ClaudeMock],
) -> None:
    api, mock = client
    with pytest.raises(ClaudeStepError, match=r"ai\.no_key"):
        await batches.retrieve(api, "msgbatch_existing_anthropic")
    assert not mock.requests


async def test_worker_collects_each_queue_with_its_original_provider(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    mocks = {name: ClaudeMock().add(text_message("{}")) for name in ("openai", "gemini")}
    clients = {name: _client(mock, name) for name, mock in mocks.items()}
    chosen: list[str] = []

    async def key_for(
        session: AsyncSession, *, key_source: str, user_id: int, provider: str | None = None
    ) -> str:
        assert provider is not None
        chosen.append(provider)
        return ProviderKey(KEY, provider=provider)

    def client_for(key: str, *, timeout: float) -> anthropic.AsyncAnthropic:
        assert isinstance(key, ProviderKey)
        return clients[key.provider]

    monkeypatch.setattr(jobs, "key_for", key_for)
    monkeypatch.setattr(jobs, "client_for", client_for)
    try:
        for provider, api in clients.items():
            request = _request(provider)
            request["params"]["model"] = f"{provider}:gpt-test"
            created = await batches.create_batch(api, [request])
            meta = batches.RunMeta("shadow", f"{provider}:gpt-test", None, None, None)
            job = await batches.open_job(
                db, kind="shadow", requests=1, worst_usd=Decimal(1), params=meta.to_params()
            )
            job.batch_id = created.id
            job.status = batches.SUBMITTED
            db.add(
                ModelPrice(
                    model=f"{provider}:gpt-test",
                    valid_from=datetime(2026, 1, 1, tzinfo=UTC),
                    input=Decimal(2),
                    output=Decimal(4),
                    cache_read=Decimal(1),
                    cache_write_5m=Decimal(3),
                    cache_write_1h=Decimal(4),
                    search_price=Decimal(0),
                )
            )
        await db.commit()
        found = await jobs.collect_all(db)
        assert found["collected"] == 2 and chosen == ["openai", "gemini"]
        runs = list(await db.scalars(select(AgentRun).order_by(AgentRun.id)))
        assert len(runs) == 2 and all(not run.batch and run.cost_usd > 0 for run in runs)
        assert {run.model for run in runs} == {"openai:gpt-test", "gemini:gpt-test"}
        assert all(len(mock.requests) == 1 for mock in mocks.values())
    finally:
        for api in clients.values():
            await api.close()


async def test_queue_is_attached_to_eval_before_call_and_follows_deletion(
    db: AsyncSession, client: tuple[anthropic.AsyncAnthropic, ClaudeMock]
) -> None:
    api, mock = client
    version = StrategyVersion(user_id=None, code="provider-test", status="active")
    db.add(version)
    await db.flush()
    run = EvalRun(
        version_kind="strategy", strategy_version_id=version.id, eval_set="private", split="test"
    )
    db.add(run)
    await db.commit()
    meta = batches.RunMeta("eval", "openai:gpt-test", None, None, None, eval_run_id=run.id)
    job = await batches.open_job(
        db,
        kind="eval",
        requests=1,
        worst_usd=Decimal(1),
        params=meta.to_params(eval_run_id=run.id),
        custom_ids=["first"],
    )
    await db.commit()
    batch_id = await batches.send_job(db, api, job, [_request("first")])
    linked = await db.get_one(ProviderBatch, batch_id)
    assert linked.eval_run_id == run.id and not mock.requests
    unrelated = await batches.create_batch(api, [_request("shared")])
    await db.execute(delete(EvalRun).where(EvalRun.id == run.id))
    await db.commit()
    assert await db.scalar(select(ProviderBatch).where(ProviderBatch.id == batch_id)) is None
    assert (
        await db.scalar(select(ProviderBatch.id).where(ProviderBatch.id == unrelated.id))
        == unrelated.id
    )


async def test_payload_retention_expires_without_losing_budget_reserve(
    db: AsyncSession, client: tuple[anthropic.AsyncAnthropic, ClaudeMock]
) -> None:
    api, mock = client
    expired = ProviderBatch(
        id="local_expired",
        provider="openai",
        created_at=utcnow() - timedelta(days=30),
        state={
            "entries": [
                {"custom_id": "old", "params": _request("old")["params"], "status": "pending"}
            ]
        },
    )
    db.add(expired)
    job = await batches.open_job(
        db, kind="shadow", requests=1, worst_usd=Decimal(1), params={"model": "openai:gpt-test"}
    )
    job.batch_id = expired.id
    job.status = batches.SUBMITTED
    await db.commit()
    recent = await batches.create_batch(api, [_request("recent")])
    with pytest.raises(batches.BatchLost, match=batches.RESULTS_EXPIRED):
        await batches.retrieve(api, expired.id)
    assert not mock.requests
    assert await provider_batches.prune(db) == 1
    assert await db.scalar(select(ProviderBatch.id).where(ProviderBatch.id == expired.id)) is None
    assert (
        await db.scalar(select(ProviderBatch.id).where(ProviderBatch.id == recent.id)) == recent.id
    )
    assert (
        await db.scalar(select(BatchJob.status).where(BatchJob.id == job.id)) == batches.SUBMITTED
    )
    assert await batches.reserved_usd(db, ("shadow",)) == Decimal(1)


async def test_retention_skips_queue_while_a_processor_holds_its_lock(db: AsyncSession) -> None:
    row = ProviderBatch(
        id="local_active_old",
        provider="openai",
        state={"entries": []},
        created_at=utcnow() - timedelta(days=30),
    )
    db.add(row)
    await db.commit()
    async with provider_batches._session_with_lock(row.id) as (_, locked):
        assert locked
        assert await provider_batches.prune(db) == 0
        assert await db.scalar(select(ProviderBatch.id).where(ProviderBatch.id == row.id)) == row.id
    assert await provider_batches.prune(db) == 1
