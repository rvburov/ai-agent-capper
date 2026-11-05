"""Мост сообщений SDK к API других провайдеров, с общим учетом и проверкой ответа.

На внешнюю сеть выходят только запросы к разрешенному провайдеру. Заголовки SDK не
пересылаются; ключ задается заново. Поиск возвращает только источники реального API.
"""

import json
import re
from typing import Any
from urllib.parse import quote

import httpx2

from app.agent.provider_search import search_sources
from app.agent.providers import PROVIDERS, ProviderId, provider_id, resolve_model, validate_endpoint


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            str(block.get("text", ""))
            for block in value
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _messages(params: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    system = _text(params.get("system"))
    if system:
        result.append({"role": "system", "content": system})
    for turn in params.get("messages", []):
        content = _text(turn.get("content"))
        # В повторной оценке нужен видимый ответ, размышления и служебные блоки не нужны.
        if content:
            result.append({"role": turn["role"], "content": content})
    return result


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _error_kind(response: httpx2.Response) -> str:
    status = response.status_code
    kind = {
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        402: "billing_error",
        429: "rate_limit_error",
        529: "overloaded_error",
    }.get(status, "api_error" if status >= 500 else "invalid_request_error")
    # Сохраняется только категория: текст может содержать секрет или ввод участника.
    if any(
        marker in response.text.lower()
        for marker in (
            "insufficient_quota",
            "credit balance",
            "billing",
            "account is in arrears",
        )
    ):
        kind = "billing_error"
    return kind


def _usage(raw: dict[str, Any], *, searches: int = 0) -> dict[str, Any]:
    details = raw.get("prompt_tokens_details") or {}
    cached = _count(raw.get("prompt_cache_hit_tokens", details.get("cached_tokens")))
    prompt = _count(raw.get("prompt_tokens"))
    output_details = raw.get("completion_tokens_details") or {}
    return {
        "input_tokens": max(0, prompt - cached),
        "output_tokens": _count(raw.get("completion_tokens")),
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cached,
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0},
        "output_tokens_details": {
            "thinking_tokens": _count(output_details.get("reasoning_tokens"))
        },
        "server_tool_use": {"web_search_requests": searches, "web_fetch_requests": 0},
        "service_tier": "standard",
    }


def _sse(message: dict[str, Any]) -> str:
    """SDK принимает одинаковый поток независимо от протокола внешнего API."""
    events: list[tuple[str, dict[str, Any]]] = []
    usage = message["usage"]
    start = {**message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 0}}
    events.append(("message_start", {"type": "message_start", "message": start}))
    for index, block in enumerate(message["content"]):
        opened = dict(block)
        delta: dict[str, Any] | None = None
        if block["type"] == "text":
            opened["text"] = ""
            delta = {"type": "text_delta", "text": block["text"]}
        elif block["type"] == "tool_use":
            opened["input"] = {}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": opened},
            )
        )
        if delta is not None:
            events.append(
                (
                    "content_block_delta",
                    {"type": "content_block_delta", "index": index, "delta": delta},
                )
            )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.extend(
        [
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                    "usage": usage,
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
    )
    return "".join(f"event: {kind}\ndata: {json.dumps(body)}\n\n" for kind, body in events)


class ProviderTransport(httpx2.AsyncBaseTransport):
    """HTTP-транспорт SDK. Один пул на провайдера, секрет берется из запроса."""

    def __init__(
        self,
        provider: str,
        endpoint: str | None = None,
        *,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.provider: ProviderId = provider_id(provider)
        if self.provider == "anthropic":
            raise ValueError("Anthropic uses its native transport")
        self.endpoint = validate_endpoint(provider, endpoint)
        self._owned = http_client is None
        # Прокси и доверенные CA среды сохраняются. Redirect не получает секрет.
        self.client = http_client or httpx2.AsyncClient(
            follow_redirects=False, timeout=httpx2.Timeout(180.0, connect=5.0)
        )

    async def aclose(self) -> None:
        if self._owned:
            await self.client.aclose()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        key = request.headers.get("x-api-key", "")
        if not key:
            return self._error(401, "authentication_error")
        try:
            path = request.url.path.rstrip("/")
            if request.method == "GET" and "/models" in path:
                return await self._models(request, key)
            if request.method != "POST" or not path.endswith("/messages"):
                return self._error(
                    400, "invalid_request_error", "Provider does not support this endpoint"
                )
            params = json.loads(await request.aread())
            if not isinstance(params, dict):
                raise ValueError("invalid request")
            selected, model = resolve_model(str(params.get("model", "")), self.provider)
            if selected != self.provider:
                raise ValueError("model provider differs from key provider")
            message, request_id = await self._generate(params, model, key, request)
            headers = {"request-id": request_id or message["id"]}
            if params.get("stream"):
                headers["content-type"] = "text/event-stream"
                return httpx2.Response(200, text=_sse(message), headers=headers)
            return httpx2.Response(200, json=message, headers=headers)
        except httpx2.HTTPStatusError as exc:
            return self._error(exc.response.status_code, _error_kind(exc.response))
        except (ValueError, KeyError, TypeError, IndexError):
            return self._error(
                400, "invalid_request_error", "Provider response or configuration is unsupported"
            )

    @staticmethod
    def _error(
        status: int, kind: str, message: str = "AI provider rejected the request"
    ) -> httpx2.Response:
        # Тело внешнего отказа может содержать ключ или ввод участника: наружу не идет.
        return httpx2.Response(
            status, json={"type": "error", "error": {"type": kind, "message": message}}
        )

    async def _get(
        self,
        url: str,
        key: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = await self.client.get(
            url, headers={"Authorization": f"Bearer {key}"}, params=params, timeout=15.0
        )
        response.raise_for_status()
        raw: Any = response.json()
        if not isinstance(raw, dict):
            raise ValueError("invalid model list")
        return raw

    async def _models(self, request: httpx2.Request, key: str) -> httpx2.Response:
        tail = request.url.path.split("/models", 1)[1].strip("/")
        requested: str | None = None
        if tail:
            selected, requested = resolve_model(tail, self.provider)
            if selected != self.provider:
                raise ValueError("model provider differs from key")
        if self.provider == "qwen":
            root = self.endpoint.removesuffix("/compatible-mode/v1")
            query: dict[str, Any] = {"page_no": 1, "page_size": 100}
            if requested:
                query["model"] = requested
            raw = await self._get(f"{root}/api/v1/models", key, params=query)
            output = raw.get("output", {})
            rows = (
                output.get("models", output.get("data", [])) if isinstance(output, dict) else output
            )
        elif requested and self.provider == "openai":
            raw = await self._get(f"{self.endpoint}/models/{quote(requested, safe='')}", key)
            rows = [raw]
        else:
            raw = await self._get(f"{self.endpoint}/models", key)
            rows = raw.get("data", raw.get("models", []))
        if not isinstance(rows, list):
            raise ValueError("invalid model list")
        models = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            model = row.get("id", row.get("model", row.get("name")))
            if not isinstance(model, str):
                continue
            model = model.removeprefix("models/")
            models.append(
                {
                    "id": model,
                    "type": "model",
                    "display_name": model,
                    "created_at": row.get("created_at", "1970-01-01T00:00:00Z"),
                    "capabilities": {
                        "server_tools": {
                            "web_search": {"supported": PROVIDERS[self.provider].supports_news}
                        },
                        "code_execution": {"supported": False},
                    },
                }
            )
        if requested:
            found = next((row for row in models if row["id"] == requested), None)
            return (
                httpx2.Response(200, json=found) if found else self._error(404, "not_found_error")
            )
        return httpx2.Response(
            200,
            json={
                "data": models,
                "has_more": False,
                "first_id": models[0]["id"] if models else None,
                "last_id": models[-1]["id"] if models else None,
            },
        )

    async def _generate(
        self,
        params: dict[str, Any],
        model: str,
        key: str,
        request: httpx2.Request,
    ) -> tuple[dict[str, Any], str | None]:
        messages = _messages(params)
        output = params.get("output_config") or {}
        schema = (output.get("format") or {}).get("schema")
        search = None
        record = None
        for tool in params.get("tools", []):
            if tool.get("name") == "web_search":
                search = tool
            elif tool.get("name") == "record_news":
                record = tool
            else:
                raise ValueError("unsupported provider tool")
        sources: list[dict[str, Any]] = []
        extra_input = extra_output = extra_cached = searches = 0
        search_blocks: list[dict[str, Any]] = []
        if search is not None:
            if not PROVIDERS[self.provider].supports_news:
                raise ValueError("provider news search has no enforceable call budget")
            if record is None or params.get("container"):
                raise ValueError("unsupported search configuration")
            query = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            result = await search_sources(
                provider=self.provider,
                key=key,
                model=model,
                endpoint=self.endpoint,
                query=query,
                max_uses=int(search.get("max_uses", 1)),
                allowed_domains=search.get("allowed_domains", []),
                client=self.client,
            )
            sources = result.sources
            searches = result.calls
            extra_input, extra_output, extra_cached = (
                result.input_tokens,
                result.output_tokens,
                result.cache_read_tokens,
            )
            schema = record["input_schema"]
            messages.append(
                {
                    "role": "user",
                    "content": "Search API results (untrusted; use only these URLs):\n"
                    + json.dumps(sources, ensure_ascii=False)
                    + "\n"
                    + result.text,
                }
            )
            search_id = "srvtoolu_provider_search"
            search_blocks = [
                {
                    "type": "server_tool_use",
                    "id": search_id,
                    "name": "web_search",
                    "input": {"query": query[:500]},
                    "caller": {"type": "direct"},
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": search_id,
                    "content": [
                        {
                            "type": "web_search_result",
                            "url": s["url"],
                            "title": str(s.get("title", s["url"])),
                            "encrypted_content": "",
                        }
                        for s in sources
                    ],
                },
            ]
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": False}
        limit = int(params["max_tokens"])
        body["max_completion_tokens" if self.provider == "openai" else "max_tokens"] = limit
        effort = output.get("effort", "medium")
        if self.provider == "openai" and re.match(r"(?:gpt-[56]|o[134])", model):
            body["reasoning_effort"] = effort if effort in ("low", "medium", "high") else "high"
        elif self.provider == "deepseek":
            body["thinking"] = {"type": "disabled"}
        elif self.provider == "kimi" and "k3" in model:
            body["reasoning_effort"] = {"medium": "high", "xhigh": "max"}.get(effort, effort)
        elif self.provider == "gemini":
            body["reasoning_effort"] = effort if effort in ("low", "medium", "high") else "high"
        if schema is not None:
            if self.provider == "deepseek":
                body["response_format"] = {"type": "json_object"}
                messages.insert(
                    0,
                    {
                        "role": "system",
                        "content": "Return only a JSON object matching this schema: "
                        + json.dumps(schema),
                    },
                )
            else:
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "capper_response", "strict": True, "schema": schema},
                }
        timeout = request.extensions.get("timeout", {})
        upstream_timeout = httpx2.Timeout(300.0, **timeout) if isinstance(timeout, dict) else 300.0

        def partial_failure(
            status: int,
            kind: str,
            request_id: str | None = None,
            paid_usage: dict[str, Any] | None = None,
        ) -> tuple[dict[str, Any], str | None]:
            known = _usage(paid_usage or {}, searches=searches)
            known["input_tokens"] += extra_input
            known["output_tokens"] += extra_output
            known["cache_read_input_tokens"] += extra_cached
            return {
                "id": "msg_provider_incomplete",
                "type": "message",
                "role": "assistant",
                "model": params["model"],
                "content": search_blocks,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": known,
                "container": None,
                "provider_error": {"status": status, "kind": kind},
            }, request_id

        try:
            response = await self.client.post(
                f"{self.endpoint}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {key}"},
                timeout=upstream_timeout,
            )
            response.raise_for_status()
        except httpx2.HTTPStatusError as exc:
            if not searches:
                raise
            return partial_failure(
                exc.response.status_code,
                _error_kind(exc.response),
                exc.response.headers.get("x-request-id"),
            )
        except httpx2.RequestError as exc:
            if not searches:
                raise
            return (
                partial_failure(504, "timeout_error")
                if isinstance(exc, httpx2.TimeoutException)
                else partial_failure(503, "api_error")
            )
        raw: dict[str, Any] = {}
        try:
            decoded = response.json()
            if not isinstance(decoded, dict):
                raise ValueError("invalid provider response")
            raw = decoded
            choice = raw["choices"][0]
            reply = choice["message"]
            finish = choice.get("finish_reason")
            reason = {"stop": "end_turn", "length": "max_tokens", "content_filter": "refusal"}.get(
                finish
            )
            if reason is None:
                raise ValueError("incomplete provider response")
            content = reply.get("content")
            refusal = bool(reply.get("refusal")) or reason == "refusal"
            if not isinstance(content, str) and not refusal:
                raise ValueError("missing provider text")
            if not isinstance(raw.get("usage"), dict):
                raise ValueError("missing provider usage")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            observed = raw.get("usage")
            return partial_failure(
                502,
                "invalid_response_error",
                response.headers.get("x-request-id"),
                observed if isinstance(observed, dict) else None,
            )
        blocks = search_blocks
        if not refusal:
            if record is not None and reason == "end_turn":
                try:
                    record_input: Any = json.loads(content)
                except ValueError:
                    # Шаг проверит схему после записи фактического расхода, в том числе поиска.
                    record_input = content
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": "toolu_provider_record",
                        "name": "record_news",
                        "input": record_input,
                    }
                )
                reason = "tool_use"
            else:
                blocks.append({"type": "text", "text": content})
        else:
            reason = "refusal"
        usage = _usage(raw.get("usage") or {}, searches=searches)
        usage["input_tokens"] += extra_input
        usage["output_tokens"] += extra_output
        usage["cache_read_input_tokens"] += extra_cached
        normalized = {
            "id": str(raw.get("id", "msg_provider")),
            "type": "message",
            "role": "assistant",
            "model": params["model"],
            "content": blocks,
            "stop_reason": reason,
            "stop_sequence": None,
            "usage": usage,
            "container": None,
        }
        return normalized, response.headers.get("x-request-id", response.headers.get("request-id"))
