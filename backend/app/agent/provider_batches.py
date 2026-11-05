"""Надежная очередь обычных вызовов для API без адаптера пакетной обработки.

Один опрос выполняет не больше одного запроса. Запросы и ответы живут в PostgreSQL,
ключи — только в клиенте. Сеансовая advisory-блокировка защищает обработчик между
фиксацией начала запроса и фиксацией ответа. Если процесс оборвался после отправки,
пакет отмечается потерянным: неизвестный оплаченный вызов повторять нельзя, а резерв
худшего случая сохраняет обычный механизм batch_jobs.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import anthropic
from anthropic.types import Message
from anthropic.types.messages import MessageBatch
from anthropic.types.messages.batch_create_params import Request
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.batches import (
    BATCH_NOT_FOUND,
    CANCELED,
    ERRORED,
    FIND_SKEW,
    RESULTS_DAYS,
    RESULTS_EXPIRED,
    SUCCEEDED,
    BatchItem,
    BatchLost,
    _provider,
    unsure_created,
)
from app.agent.errors import ClaudeStepError, claude_errors
from app.agent.runs import Usage, usage_from
from app.db.models import BatchJob, ProviderBatch
from app.db.session import create_engine, create_sessionmaker, get_session
from app.services.sessions import utcnow

INTERRUPTED = "local_request_interrupted"
_ERROR_TYPES = {
    "ai.key_rejected": "authentication_error",
    "ai.billing": "billing_error",
    "ai.rate_limited": "rate_limit_error",
    "ai.overloaded": "overloaded_error",
    "ai.unavailable": "api_error",
    "ai.timeout": "timeout_error",
    "ai.bad_request": "invalid_request_error",
}


def _entries(state: dict[str, Any]) -> list[dict[str, Any]]:
    return list(state.get("entries") or [])


def summary(row: ProviderBatch) -> MessageBatch:
    """Метаданные совместимы с существующим механизмом ожидания и сбора."""
    entries = _entries(row.state)
    counts = {"processing": 0, "succeeded": 0, "errored": 0, "canceled": 0, "expired": 0}
    for entry in entries:
        status = entry.get("status")
        counts[status if status in counts else "processing"] += 1
    ended = counts["processing"] == 0
    return MessageBatch.model_validate(
        {
            "id": row.id,
            "type": "message_batch",
            "processing_status": "ended" if ended else "in_progress",
            "request_counts": counts,
            "created_at": row.created_at,
            "ended_at": row.state.get("ended_at") if ended else None,
            "expires_at": row.created_at + timedelta(days=RESULTS_DAYS),
            "cancel_initiated_at": row.state.get("cancel_initiated_at"),
            "results_url": f"local://{row.id}" if ended else None,
        }
    )


def _check_owner(client: anthropic.AsyncAnthropic, row: ProviderBatch | None) -> ProviderBatch:
    if row is None:
        raise BatchLost(BATCH_NOT_FOUND)
    if row.provider != _provider(client):
        raise ClaudeStepError("ai.no_key", detail="batch_provider_mismatch")
    if row.created_at < utcnow() - timedelta(days=RESULTS_DAYS):
        raise BatchLost(RESULTS_EXPIRED)
    if row.state.get("lost"):
        raise BatchLost(INTERRUPTED)
    return row


async def create(
    client: anthropic.AsyncAnthropic,
    requests: Sequence[Request],
    *,
    eval_run_id: int | None = None,
) -> MessageBatch:
    """Создает только сохраненную очередь: до первого опроса платных запросов нет."""
    row = ProviderBatch(
        id=f"local_{uuid4().hex}",
        provider=_provider(client),
        eval_run_id=eval_run_id,
        state={
            "entries": [
                {
                    "custom_id": request["custom_id"],
                    "params": request["params"],
                    "status": "pending",
                }
                for request in requests
            ]
        },
    )
    async with get_session() as db:
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return summary(row)


@asynccontextmanager
async def _session_with_lock(batch_id: str) -> AsyncIterator[tuple[AsyncSession, bool]]:
    """Блокировка переживает commit маркера, но освобождается при падении процесса."""
    engine = create_engine()
    try:
        async with engine.connect() as connection:
            locked = bool(
                await connection.scalar(
                    text("SELECT pg_try_advisory_lock(hashtextextended(:id, 0))"), {"id": batch_id}
                )
            )
            try:
                async with create_sessionmaker(engine)() as db:
                    yield db, locked
            finally:
                if locked:
                    await connection.execute(
                        text("SELECT pg_advisory_unlock(hashtextextended(:id, 0))"),
                        {"id": batch_id},
                    )
    finally:
        await engine.dispose()


def _cancel_pending(state: dict[str, Any]) -> None:
    if state.get("cancel_requested"):
        for entry in _entries(state):
            if entry["status"] == "pending":
                entry["status"] = CANCELED
                entry.pop("params", None)


def _finish_if_ready(state: dict[str, Any]) -> None:
    if all(entry["status"] not in ("pending", "inflight") for entry in _entries(state)):
        state["ended_at"] = utcnow().isoformat()


async def retrieve(client: anthropic.AsyncAnthropic, batch_id: str) -> MessageBatch:
    """Выполняет один ожидающий запрос; параллельный опрос платный вызов не повторяет."""
    async with _session_with_lock(batch_id) as (db, locked):
        row = _check_owner(client, await db.get(ProviderBatch, batch_id))
        if not locked:
            return summary(row)
        state = deepcopy(row.state)
        entries = _entries(state)
        if any(entry["status"] == "inflight" for entry in entries):
            state["lost"] = True
            row.state = state
            await db.commit()
            raise BatchLost(INTERRUPTED)
        _cancel_pending(state)
        selected = next(
            (i for i, entry in enumerate(entries) if entry["status"] == "pending"), None
        )
        if selected is None:
            _finish_if_ready(state)
            row.state = state
            await db.commit()
            return summary(row)
        entry = entries[selected]
        entry["status"] = "inflight"
        row.state = state
        await db.commit()
        # После этого commit падение сохраняет неизвестный оплаченный вызов в резерве.
        result: dict[str, Any]
        try:
            with claude_errors():
                async with client.with_options(max_retries=0).messages.stream(
                    **entry["params"]
                ) as running:
                    message = await running.get_final_message()
                    result = {
                        "status": SUCCEEDED,
                        "message": message.model_dump(mode="json"),
                        "request_id": running.request_id,
                    }
        except ClaudeStepError as exc:
            if unsure_created(exc):
                await db.refresh(row)
                state = deepcopy(row.state)
                state["lost"] = True
                state["error"] = exc.journal_detail
                row.state = state
                await db.commit()
                raise BatchLost(INTERRUPTED) from exc
            result = {
                "status": ERRORED,
                "error_type": _ERROR_TYPES.get(exc.code, "invalid_request_error"),
                "detail": exc.journal_detail,
            }
        # Отмена могла прийти во время вызова; обновление результата ее не затирает.
        await db.refresh(row)
        state = deepcopy(row.state)
        state["entries"][selected].update(result)
        state["entries"][selected].pop("params", None)
        _cancel_pending(state)
        _finish_if_ready(state)
        row.state = state
        await db.commit()
        return summary(row)


async def cancel(client: anthropic.AsyncAnthropic, batch_id: str) -> MessageBatch:
    """Снятие еще не отправленных запросов; уже оплаченный вызов сохраняет результат."""
    async with get_session() as db:
        row = _check_owner(client, await db.get(ProviderBatch, batch_id, with_for_update=True))
        state = deepcopy(row.state)
        state["cancel_requested"] = True
        state["cancel_initiated_at"] = utcnow().isoformat()
        _cancel_pending(state)
        _finish_if_ready(state)
        row.state = state
        await db.commit()
        return summary(row)


async def results(client: anthropic.AsyncAnthropic, batch_id: str) -> AsyncIterator[BatchItem]:
    """Сохраненные результаты: обычная цена, повторное чтение не вызывает API."""
    async with get_session() as db:
        row = _check_owner(client, await db.get(ProviderBatch, batch_id))
        if summary(row).processing_status != "ended":
            raise ClaudeStepError("ai.unavailable", detail="local_batch_not_ready")
        entries = deepcopy(_entries(row.state))
    for entry in entries:
        status, custom_id = entry["status"], str(entry["custom_id"])
        if status == SUCCEEDED:
            message = Message.model_validate(entry["message"])
            yield BatchItem(
                custom_id, SUCCEEDED, message, usage_from(message), message.stop_reason, None, None
            )
        elif status == CANCELED:
            yield BatchItem(custom_id, CANCELED, None, Usage(), None, None, "local:canceled")
        else:
            yield BatchItem(
                custom_id,
                ERRORED,
                None,
                Usage(),
                None,
                str(entry.get("error_type") or "invalid_request_error"),
                str(entry.get("detail") or "local:errored"),
            )


async def find(
    db: AsyncSession, client: anthropic.AsyncAnthropic, job: BatchJob
) -> MessageBatch | None:
    """Восстановление связи после сбоя между созданием очереди и записью ее id."""
    expected = {str(value) for value in (job.params or {}).get("custom_ids") or []}
    if not expected:
        return None
    taken = set(await db.scalars(select(BatchJob.batch_id).where(BatchJob.batch_id.is_not(None))))
    candidates = await db.scalars(
        select(ProviderBatch).where(
            ProviderBatch.provider == _provider(client),
            ProviderBatch.created_at >= job.created_at - FIND_SKEW,
            ProviderBatch.created_at >= utcnow() - timedelta(days=RESULTS_DAYS),
        )
    )
    for row in candidates:
        if (
            row.id not in taken
            and {entry["custom_id"] for entry in _entries(row.state)} == expected
        ):
            return summary(row)
    return None


async def prune(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Удаляет тела запросов и ответов старше срока хранения; активный вызов не трогает.

    Полные результаты нужны для повторного сбора и восстановления, но не должны
    храниться бессрочно. Advisory-блокировка совпадает с блокировкой обработчика.
    Метаданные и суммы agent_runs/batch_jobs остаются. commit.
    """
    cutoff = (now or utcnow()) - timedelta(days=RESULTS_DAYS)
    ids = list(await db.scalars(select(ProviderBatch.id).where(ProviderBatch.created_at < cutoff)))
    removed = 0
    for batch_id in ids:
        locked = await db.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:id, 0))"), {"id": batch_id}
        )
        if locked:
            await db.execute(delete(ProviderBatch).where(ProviderBatch.id == batch_id))
            removed += 1
    await db.commit()
    return removed
