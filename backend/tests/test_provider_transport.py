"""Реальный SDK получает ответы внешних API через транспорт без платных запросов."""

import json
from datetime import date
from typing import Any

import anthropic
import httpx2
import pytest

from app.agent.calls import CallInfo
from app.agent.config import AgentConfig, Effort
from app.agent.errors import ClaudeStepError
from app.agent.news import NewsTarget, fetch_news
from app.agent.postmortem import postmortem_schema
from app.agent.provider_search import (
    SEARCH_EXTRA_INPUT_TOKENS,
    SEARCH_MAX_OUTPUT_TOKENS,
    SearchResult,
)
from app.agent.provider_transport import ProviderTransport
from app.agent.providers import PROVIDERS, ProviderKey, resolve_model, validate_endpoint
from app.agent.runs import usage_from
from app.agent.schemas import assessment_schema, news_schema, parse_schema

KEY = "synthetic-provider-secret"
SCHEMA = {
    "type": "object",
    "properties": {"value": {"type": "number"}},
    "required": ["value"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    "schema", [parse_schema(), assessment_schema(), news_schema(), postmortem_schema()]
)
def test_generated_schemas_satisfy_strict_provider_contract(schema: dict[str, Any]) -> None:
    def check(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("type") == "object":
                assert value.get("additionalProperties") is False
                assert set(value.get("required", [])) == set(value.get("properties", {}))
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    check(schema)


@pytest.mark.parametrize(
    ("effort", "native"),
    [("low", "low"), ("medium", "high"), ("high", "high"), ("xhigh", "max"), ("max", "max")],
)
async def test_kimi_k3_effort_matches_supported_native_values(effort: Effort, native: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert json.loads(request.content)["reasoning_effort"] == native
        return httpx2.Response(200, json=reply())

    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream,
        anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=ProviderTransport("kimi", http_client=upstream)
            ),
        ) as sdk,
    ):
        await sdk.messages.create(
            model="kimi-k3.1-pro",
            max_tokens=100,
            messages=[{"role": "user", "content": "Example"}],
            output_config={"effort": effort},
        )


def reply(*, content: str = '{"value": 0.7}', finish: str = "stop") -> dict[str, Any]:
    return {
        "id": "response_1",
        "model": "native-model",
        "choices": [
            {"finish_reason": finish, "message": {"role": "assistant", "content": content}}
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 30},
            "completion_tokens_details": {"reasoning_tokens": 5},
        },
    }


@pytest.mark.parametrize("provider", ["openai", "deepseek", "kimi", "qwen", "gemini"])
@pytest.mark.parametrize("stream", [False, True])
async def test_real_sdk_generation(provider: str, stream: bool) -> None:
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json=reply(), headers={"x-request-id": "req_real"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream:
        gateway = ProviderTransport(provider, http_client=upstream)
        async with anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(transport=gateway),
        ) as sdk:
            params: dict[str, Any] = {
                "model": f"{provider}:native-model",
                "max_tokens": 100,
                "system": [
                    {"type": "text", "text": "Rules", "cache_control": {"type": "ephemeral"}}
                ],
                "messages": [{"role": "user", "content": "Example"}],
                "output_config": {
                    "effort": "medium",
                    "format": {"type": "json_schema", "schema": SCHEMA},
                },
            }
            if stream:
                async with sdk.messages.stream(**params) as running:
                    message = await running.get_final_message()
            else:
                message = await sdk.messages.create(**params)
    [request] = calls
    assert request.url.host != "api.anthropic.com"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert "x-api-key" not in request.headers
    body = json.loads(request.content)
    assert body["model"] == "native-model" and body["stream"] is False
    assert body["response_format"]["type"] == (
        "json_object" if provider == "deepseek" else "json_schema"
    )
    assert message.content[0].type == "text"
    assert message.content[0].text == '{"value": 0.7}'
    used = usage_from(message)
    assert (used.input_tokens, used.cache_read_tokens, used.output_tokens) == (70, 30, 20)
    assert used.thinking_tokens == 5
    if not stream:
        assert message._request_id == "req_real"


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, "authentication_error"),
        (403, "permission_error"),
        (429, "rate_limit_error"),
        (503, "api_error"),
    ],
)
async def test_safe_errors(status: int, kind: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": {"message": KEY}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        gateway = ProviderTransport("openai", http_client=client)
        response = await gateway.handle_async_request(
            httpx2.Request(
                "POST",
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": KEY},
                json={"model": "gpt-5.5", "max_tokens": 100, "messages": []},
            )
        )
    assert response.status_code == status
    assert response.json()["error"]["type"] == kind
    assert KEY not in response.text


@pytest.mark.parametrize("provider", ["openai", "deepseek", "kimi", "qwen", "gemini"])
async def test_models(provider: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        row = {"id": "example-model"}
        if provider == "qwen":
            assert request.url.path == "/api/v1/models"
            return httpx2.Response(200, json={"output": {"models": [row]}})
        if request.url.path.endswith("/example-model"):
            return httpx2.Response(200, json=row)
        return httpx2.Response(200, json={"data": [row]})

    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream,
        anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=ProviderTransport(provider, http_client=upstream)
            ),
        ) as sdk,
    ):
        rows = await sdk.models.list(limit=1)
        assert rows.data[0].id == "example-model"
        row = await sdk.models.retrieve("example-model")
        assert row.id == "example-model"
        with pytest.raises(anthropic.NotFoundError):
            await sdk.models.retrieve("missing-model")


async def test_news_preserves_real_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    async def search(**kwargs: Any) -> SearchResult:
        return SearchResult(
            sources=[{"url": "https://www.atptour.com/news/test", "title": "News"}],
            text="Fact",
            calls=1,
            input_tokens=10,
            output_tokens=5,
        )

    monkeypatch.setattr("app.agent.provider_transport.search_sources", search)

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        assert "https://www.atptour.com/news/test" in json.dumps(body)
        return httpx2.Response(200, json=reply(content='{"players": []}'))

    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream,
        anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=ProviderTransport("openai", http_client=upstream)
            ),
        ) as sdk,
    ):
        message = await sdk.messages.create(
            model="gpt-5.5",
            max_tokens=100,
            messages=[{"role": "user", "content": "Match news"}],
            tools=[
                {"name": "web_search", "type": "web_search_20260209", "max_uses": 1},
                {"name": "record_news", "input_schema": {"type": "object"}},
            ],
        )

    assert message.stop_reason == "tool_use"
    assert message.content[1].type == "web_search_tool_result"
    assert isinstance(message.content[1].content, list)
    assert message.content[1].content[0].url == "https://www.atptour.com/news/test"
    assert message.content[2].type == "tool_use" and message.content[2].input == {"players": []}
    used = usage_from(message)
    assert used.web_searches == 1 and used.input_tokens == 80 and used.output_tokens == 25


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://api.openai.com/v1",
        "https://evil.test/v1",
        "https://api.openai.com.evil.test/v1",
        "https://key@api.openai.com/v1",
        "https://api.openai.com/v1?key=secret",
        "https://api.openai.com:8443/v1",
    ],
)
def test_endpoint_rejects_key_exfiltration(endpoint: str) -> None:
    with pytest.raises(ValueError):
        validate_endpoint("openai", endpoint)


def test_catalog_and_keys() -> None:
    for name, spec in PROVIDERS.items():
        key = ProviderKey(KEY, provider=name)
        assert key == KEY and key.provider == name
        assert validate_endpoint(name) == spec.base_url
    assert resolve_model("qwen:deployment/model") == ("qwen", "deployment/model")
    assert validate_endpoint(
        "qwen", "https://workspace.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"
    )
    with pytest.raises(ValueError):
        validate_endpoint("qwen", "https://evil.maas.aliyuncs.com/compatible-mode/v1")


class NewsHooks:
    def __init__(self) -> None:
        self.before: list[dict[str, Any]] = []
        self.after: list[CallInfo] = []

    async def before_call(self, **kwargs: Any) -> int | None:
        self.before.append(kwargs)
        return None

    async def after_call(self, info: CallInfo) -> int | None:
        self.after.append(info)
        return None


async def test_news_reserves_both_native_calls_and_records_usage() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/responses"):
            return httpx2.Response(
                200,
                json={
                    "output": [{"type": "web_search_call", "action": {"sources": []}}],
                    "usage": {"input_tokens": 80, "output_tokens": 50},
                },
            )
        return httpx2.Response(200, json=reply(content='{"players": [{"player": 1, "items": []}]}'))

    hooks = NewsHooks()
    config = AgentConfig(provider="openai", news_model="openai:gpt-5.5")
    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream,
        anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=ProviderTransport("openai", http_client=upstream)
            ),
        ) as sdk,
    ):
        result = await fetch_news(
            sdk,
            targets=[NewsTarget(1, 1, "Jannik Sinner")],
            match_label="Sinner vs Alcaraz",
            today=date(2026, 11, 5),
            config=config,
            hooks=hooks,
            max_uses=1,
        )
    assert seen == ["/v1/responses", "/v1/chat/completions"]
    [reserved] = hooks.before
    assert reserved["input_tokens"] > SEARCH_EXTRA_INPUT_TOKENS
    assert reserved["max_tokens"] == config.news_max_tokens + SEARCH_MAX_OUTPUT_TOKENS
    assert reserved["searches"] == 1
    [recorded] = hooks.after
    assert recorded.usage.input_tokens == 150
    assert recorded.usage.output_tokens == 70
    assert recorded.usage.web_searches == 1
    assert result.searched and result.reported == frozenset({1})


@pytest.mark.parametrize("provider", ["qwen", "gemini"])
async def test_unsupported_news_budget_stops_before_paid_call(provider: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        pytest.fail("unsupported news must not make any paid request")

    config = AgentConfig.model_validate({"provider": provider, "news_model": f"{provider}:example"})
    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream,
        anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=ProviderTransport(provider, http_client=upstream)
            ),
        ) as sdk,
    ):
        with pytest.raises(ClaudeStepError, match=r"provider\.news_budget_unsupported"):
            await fetch_news(
                sdk,
                targets=[NewsTarget(1, 1, "Jannik Sinner")],
                match_label="Sinner",
                today=date(2026, 11, 5),
                config=config,
                hooks=NewsHooks(),
                max_uses=1,
            )


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "ai.key_rejected"), (500, "ai.unavailable"), (200, "ai.bad_output")],
)
async def test_failed_summary_keeps_paid_search_usage(status: int, expected: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/responses"):
            return httpx2.Response(
                200,
                json={
                    "output": [{"type": "web_search_call", "action": {"sources": []}}],
                    "usage": {"input_tokens": 80, "output_tokens": 50},
                },
            )
        if status != 200:
            return httpx2.Response(status, json={"error": {"message": KEY}})
        return httpx2.Response(200, json=reply(content="invalid JSON from provider"))

    hooks = NewsHooks()
    config = AgentConfig(provider="openai", news_model="openai:gpt-5.5")
    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream,
        anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=ProviderTransport("openai", http_client=upstream)
            ),
        ) as sdk,
    ):
        with pytest.raises(ClaudeStepError) as caught:
            await fetch_news(
                sdk,
                targets=[NewsTarget(1, 1, "Jannik Sinner")],
                match_label="Sinner",
                today=date(2026, 11, 5),
                config=config,
                hooks=hooks,
                max_uses=1,
            )
    assert caught.value.code == expected
    assert KEY not in str(caught.value)
    [recorded] = hooks.after
    assert recorded.error is not None
    assert recorded.usage.web_searches == 1
    assert recorded.usage.input_tokens == (150 if status == 200 else 80)
    assert recorded.usage.output_tokens == (70 if status == 200 else 50)


@pytest.mark.parametrize("invalid", ["body", "choices", "finish"])
async def test_invalid_upstream_reply_keeps_observed_usage(invalid: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/responses"):
            return httpx2.Response(
                200,
                json={
                    "output": [{"type": "web_search_call", "action": {"sources": []}}],
                    "usage": {"input_tokens": 80, "output_tokens": 50},
                },
            )
        if invalid == "body":
            return httpx2.Response(200, text="upstream returned no JSON")
        data = reply(finish="new-unknown-stop" if invalid == "finish" else "stop")
        if invalid == "choices":
            data["choices"] = []
        return httpx2.Response(200, json=data)

    hooks = NewsHooks()
    config = AgentConfig(provider="openai", news_model="openai:gpt-5.5")
    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as upstream,
        anthropic.AsyncAnthropic(
            api_key=KEY,
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(
                transport=ProviderTransport("openai", http_client=upstream)
            ),
        ) as sdk,
    ):
        with pytest.raises(ClaudeStepError) as caught:
            await fetch_news(
                sdk,
                targets=[NewsTarget(1, 1, "Jannik Sinner")],
                match_label="Sinner",
                today=date(2026, 11, 5),
                config=config,
                hooks=hooks,
                max_uses=1,
            )
    assert caught.value.code == "ai.bad_output"
    [recorded] = hooks.after
    assert recorded.usage.web_searches == 1
    assert recorded.usage.input_tokens == (80 if invalid == "body" else 150)
    assert recorded.usage.output_tokens == (50 if invalid == "body" else 70)
