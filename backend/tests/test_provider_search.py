"""Поиск провайдеров: реальные метаданные, домены, учет и границы запросов."""

import json
from typing import Any

import httpx2
import pytest

from app.agent.provider_search import (
    SEARCH_MAX_OUTPUT_TOKENS,
    SEARCH_SOURCE_BYTES,
    SEARCH_TEXT_BYTES,
    search_sources,
)

KEY = "test-provider-key"
URL = "https://www.atptour.com/en/news/sinner"


async def test_source_payload_bounded_before_model_input() -> None:
    rows = [{"url": URL + f"/{i}", "title": "News", "text": "матч" * 4000} for i in range(50)]
    # Слишком длинный адрес пропускается: обрезанный адрес был бы новым источником.
    rows.insert(0, {"url": URL + "/" + "x" * 2100, "title": "Bad", "text": "bad"})

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        assert "Sinner" in body["text_query"]
        return httpx2.Response(200, json={"search_results": rows})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        result = await search_sources(
            provider="kimi",
            key=KEY,
            model="kimi-k3.1-pro",
            endpoint="https://api.moonshot.ai/v1",
            query="Дата 2026-11-05.\nИгроки:\n1. Jannik Sinner\n2. Carlos Alcaraz\nНайди новости.",
            max_uses=1,
            allowed_domains=["atptour.com"],
            client=client,
        )
    assert result.sources
    assert len(json.dumps(result.sources, ensure_ascii=False).encode()) <= SEARCH_SOURCE_BYTES
    assert len(result.text.encode()) <= SEARCH_TEXT_BYTES
    assert all(row["url"] in {source["url"] for source in rows[1:]} for row in result.sources)


async def test_source_paths_and_empty_username_password_are_filtered() -> None:
    urls = [
        "https://www.atptour.com/news",
        "https://www.atptour.com/news/sinner",
        "https://www.atptour.com/newsfoo",
        "https://:secret@www.atptour.com/news",
    ]
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(
                200, json={"search_results": [{"url": url} for url in urls]}
            )
        )
    ) as client:
        result = await search_sources(
            provider="kimi",
            key=KEY,
            model="m",
            endpoint="https://api.moonshot.ai/v1",
            query="news",
            max_uses=1,
            allowed_domains=["atptour.com/news"],
            client=client,
        )
    assert [row["url"] for row in result.sources] == urls[:2]


def _response(*, calls: int = 1) -> dict[str, Any]:
    return {
        "output": [
            {
                "type": "web_search_call",
                "action": {
                    "queries": ["tennis news"] * calls,
                    "sources": [{"url": URL, "title": "ATP"}],
                },
            },
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Синнер готовится к матчу. https://invented.invalid/news",
                        "annotations": [{"type": "url_citation", "url": URL, "title": "ATP"}],
                    }
                ],
            },
        ],
        "usage": {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 20},
            "output_tokens": 50,
            "output_tokens_details": {"reasoning_tokens": 10},
        },
    }


@pytest.mark.parametrize(
    ("provider", "endpoint"),
    [
        ("openai", "https://api.openai.com/v1"),
        ("qwen", "https://workspace.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"),
    ],
)
async def test_native_responses_sources_and_usage(provider: str, endpoint: str) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_response(calls=2))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        result = await search_sources(
            provider=provider,
            key=KEY,
            model="search-model",
            endpoint=endpoint,
            query="Sinner injury news",
            max_uses=2,
            allowed_domains=["atptour.com"],
            client=client,
        )
    assert [row["url"] for row in result.sources] == [URL]
    assert result.calls == 2
    assert (result.input_tokens, result.cache_read_tokens, result.output_tokens) == (80, 20, 50)
    assert result.thinking_tokens == 10
    [request] = seen
    assert str(request.url) == endpoint + "/responses"
    assert request.headers["authorization"] == "Bearer " + KEY
    body = json.loads(request.content)
    assert body["store"] is False
    assert body["max_output_tokens"] == SEARCH_MAX_OUTPUT_TOKENS
    assert "site:atptour.com" in body["input"]
    if provider == "openai":
        assert body["max_tool_calls"] == 2
        assert body["include"] == ["web_search_call.action.sources"]
    else:
        assert "max_tool_calls" not in body


@pytest.mark.parametrize(
    ("provider", "endpoint", "field_name", "path"),
    [
        ("deepseek", "https://api.deepseek.com/v1", "results", "/v1/tools/search"),
        ("kimi", "https://api.moonshot.ai/v1", "search_results", "/v1/tools/search_pro"),
    ],
)
async def test_search_tools(provider: str, endpoint: str, field_name: str, path: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == path
        body = json.loads(request.content)
        if provider == "deepseek":
            assert len(body["query"]) <= 128
            assert body["need_content"] is True
        assert request.headers["authorization"] == "Bearer " + KEY
        return httpx2.Response(
            200,
            json={
                field_name: [
                    {"url": URL, "title": "ATP", "content": "Игрок тренируется."},
                    {"url": "https://atptour.com.attacker.invalid/news"},
                    {"url": "https://attacker.invalid/atptour.com"},
                    {"url": "file:///etc/passwd"},
                    {"url": URL},
                ]
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        result = await search_sources(
            provider=provider,
            key=KEY,
            model="unused",
            endpoint=endpoint,
            query="теннис " * 100,
            max_uses=1,
            allowed_domains=["atptour.com/en/news/"],
            client=client,
        )
    assert [row["url"] for row in result.sources] == [URL]
    assert result.calls == 1 and result.output_tokens == 0
    assert "Игрок тренируется." in result.text


async def test_google_grounding_annotations() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/interactions"
        assert request.headers["x-goog-api-key"] == KEY
        assert "authorization" not in request.headers
        assert request.headers["api-revision"] == "2026-05-20"
        return httpx2.Response(
            200,
            json={
                "steps": [
                    {"type": "google_search_call", "arguments": {"queries": ["Sinner news"]}},
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": "Новости игрока.",
                                "annotations": [
                                    {"type": "url_citation", "url": URL, "title": "ATP"}
                                ],
                            }
                        ],
                    },
                ],
                "usage": {
                    "total_input_tokens": 42,
                    "total_cached_tokens": 12,
                    "total_output_tokens": 7,
                    "total_thought_tokens": 5,
                    "total_tool_use_tokens": 3,
                    "grounding_tool_count": [{"type": "google_search", "count": 2}],
                },
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        result = await search_sources(
            provider="gemini",
            key=KEY,
            model="gemini-3.8-flash",
            endpoint="https://generativelanguage.googleapis.com/v1beta/openai/",
            query="Sinner news",
            max_uses=1,
            allowed_domains=["atptour.com"],
            client=client,
        )
    assert result.calls == 2
    assert [row["url"] for row in result.sources] == [URL]
    assert result.input_tokens == 33 and result.output_tokens == 12
    assert result.thinking_tokens == 5 and result.cache_read_tokens == 12


@pytest.mark.parametrize("body", [{"output": []}, {"output": [{"type": "message"}]}])
async def test_no_search_is_not_success(body: dict[str, Any]) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda request: httpx2.Response(200, json=body))
    ) as client:
        with pytest.raises(ValueError, match="did not execute"):
            await search_sources(
                provider="openai",
                key=KEY,
                model="m",
                endpoint="https://api.openai.com/v1",
                query="news",
                max_uses=1,
                allowed_domains=[],
                client=client,
            )


@pytest.mark.parametrize("status", [302, 401, 429, 503])
async def test_upstream_error_and_redirect_are_not_silent(status: int) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(status, headers={"location": "https://other.invalid"})
        )
    ) as client:
        with pytest.raises(httpx2.HTTPStatusError):
            await search_sources(
                provider="kimi",
                key=KEY,
                model="m",
                endpoint="https://api.moonshot.ai/v1",
                query="news",
                max_uses=1,
                allowed_domains=[],
                client=client,
            )
