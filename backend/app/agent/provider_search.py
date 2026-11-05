"""Поиск внешних провайдеров: источники берутся только из метаданных API.

Текст модели сам по себе не доказывает, что адрес найден поиском. Поэтому обычные
ссылки из текста не разбираются. Ключ никогда не передается на адрес результата.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx2

_MAX_QUERY = 2000
_MAX_SOURCES = 30
_MAX_TEXT = 30_000
SEARCH_MAX_OUTPUT_TOKENS = 1024
SEARCH_SOURCE_BYTES = 12_000
SEARCH_TEXT_BYTES = 4_000
SEARCH_EXTRA_INPUT_TOKENS = SEARCH_SOURCE_BYTES + SEARCH_TEXT_BYTES + 4_000


def news_call_budget(
    provider: str, *, input_tokens: int, max_tokens: int, searches: int
) -> tuple[int, int, int]:
    """Резерв поиска и следующего запроса с источниками до любого платного вызова.

    Для текста берем число байтов, а не средние символы на токен. Родной поиск OpenAI
    дополнительно генерирует до 1024 токенов. Прежний резерв Claude не меняется.
    """
    if provider == "anthropic":
        return input_tokens, max_tokens, searches
    extra_output = SEARCH_MAX_OUTPUT_TOKENS if provider == "openai" else 0
    return input_tokens + SEARCH_EXTRA_INPUT_TOKENS, max_tokens + extra_output, searches


def _bytes_text(value: str, maximum: int) -> str:
    return value.encode("utf-8")[:maximum].decode("utf-8", errors="ignore")


def native_search_query(user_text: str) -> str:
    """Имена идут первыми: короткий запрос DeepSeek не теряет их за датой и инструкцией."""
    names = re.findall(r"^\s*[12]\.\s*(.+)$", user_text, flags=re.MULTILINE)
    if not names:
        return user_text
    players = " ".join(name[:45] for name in names[:2])
    return players + " tennis injuries withdrawals news"


@dataclass(frozen=True)
class SearchResult:
    """Проверяемые источники, текст ответа поиска и фактический расход."""

    sources: list[dict[str, Any]] = field(default_factory=list)
    text: str = ""
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    thinking_tokens: int | None = None


def _number(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _string(value: Any, limit: int = _MAX_TEXT) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _allowed(url: str, domains: list[str]) -> bool:
    """Домен и необязательный путь сверяются по границе, не по подстроке."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
            return False
        if parsed.port not in {None, 80, 443}:
            return False
    except ValueError:
        return False
    if not domains:
        return True
    for domain in domains:
        target, _, path = domain.lower().partition("/")
        if host != target and not host.endswith("." + target):
            continue
        prefix = "/" + path.rstrip("*").rstrip("/")
        if not path or parsed.path == prefix or parsed.path.startswith(prefix + "/"):
            return True
    return False


def _sources(raw: list[Any], domains: list[str]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for value in raw:
        row = _mapping(value)
        url = row.get("url") or row.get("uri")
        if not isinstance(url, str) or len(url) > 2000:
            continue
        if not url or url in seen or not _allowed(url, domains):
            continue
        seen.add(url)
        candidate = {
            "url": url,
            "title": _string(row.get("title"), 500),
            "text": _string(
                row.get("text") or row.get("content") or row.get("summary") or row.get("snippet"),
                4000,
            ),
            "date": _string(row.get("date"), 64),
        }
        # В модель уйдет только ограниченный объем настоящих результатов поиска.
        while (
            len(json.dumps([*result, candidate], ensure_ascii=False).encode()) > SEARCH_SOURCE_BYTES
        ):
            text = str(candidate["text"])
            if not text:
                candidate = {}
                break
            candidate["text"] = text[: len(text) // 2]
        if not candidate:
            continue
        result.append(candidate)
        if len(result) >= _MAX_SOURCES:
            break
    return result


def _query(query: str, domains: list[str]) -> str:
    text = " ".join(query.split())[:_MAX_QUERY]
    if not text:
        raise ValueError("empty provider search query")
    if domains:
        sites = " OR ".join("site:" + domain for domain in domains[:20])
        text = f"{text} ({sites})"
    return text


def _usage(data: dict[str, Any]) -> dict[str, Any]:
    usage = _mapping(data.get("usage"))
    details = _mapping(usage.get("input_tokens_details") or usage.get("prompt_tokens_details"))
    cached = _number(details.get("cached_tokens"))
    prompt = _number(usage.get("input_tokens") or usage.get("total_input_tokens"))
    output = _number(usage.get("output_tokens") or usage.get("total_output_tokens"))
    reasoning = _mapping(usage.get("output_tokens_details")).get("reasoning_tokens")
    if "total_input_tokens" in usage:
        # Interactions отдает размышления и промпты инструментов отдельными счетчиками.
        cached = _number(usage.get("total_cached_tokens"))
        reasoning = usage.get("total_thought_tokens")
        prompt += _number(usage.get("total_tool_use_tokens"))
        output += _number(reasoning)
    return {
        "input_tokens": max(0, prompt - cached),
        "output_tokens": output,
        "cache_read_tokens": cached,
        "thinking_tokens": _number(reasoning) if reasoning is not None else None,
    }


async def _post(
    client: httpx2.AsyncClient, url: str, key: str, body: dict[str, Any], *, google: bool = False
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if google:
        headers.update({"x-goog-api-key": key, "Api-Revision": "2026-05-20"})
    else:
        headers["Authorization"] = "Bearer " + key
    response = await client.post(url, json=body, headers=headers, follow_redirects=False)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("invalid provider search response")
    return data


def _response_result(data: dict[str, Any], domains: list[str]) -> SearchResult:
    raw: list[Any] = []
    texts: list[str] = []
    calls = 0
    for value in _items(data.get("output")):
        item = _mapping(value)
        if item.get("type") == "web_search_call":
            action = _mapping(item.get("action"))
            calls += max(1, len(_items(action.get("queries"))))
            raw.extend(_items(action.get("sources")))
            raw.extend(_items(item.get("results")))
        if item.get("type") == "message":
            for part in _items(item.get("content")):
                block = _mapping(part)
                if block.get("type") != "output_text":
                    continue
                texts.append(_string(block.get("text")))
                raw.extend(
                    row
                    for row in _items(block.get("annotations"))
                    if _mapping(row).get("type") == "url_citation"
                )
    native = _mapping(data.get("tool_usage"))
    reported = _number(native.get("tool_search"))
    qwen_tools = _mapping(_mapping(data.get("usage")).get("x_tools"))
    reported = max(reported, _number(_mapping(qwen_tools.get("web_search")).get("count")))
    calls = max(calls, reported)
    if not calls:
        raise ValueError("provider did not execute web search")
    return SearchResult(
        sources=_sources(raw, domains),
        text=_bytes_text("\n".join(texts), SEARCH_TEXT_BYTES),
        calls=calls,
        **_usage(data),
    )


def _google_result(data: dict[str, Any], domains: list[str]) -> SearchResult:
    raw: list[Any] = []
    texts: list[str] = []
    calls = 0
    for value in _items(data.get("steps")):
        step = _mapping(value)
        if step.get("type") == "google_search_call":
            calls += max(1, len(_items(_mapping(step.get("arguments")).get("queries"))))
        if step.get("type") != "model_output":
            continue
        for part in _items(step.get("content")):
            block = _mapping(part)
            if block.get("type") != "text":
                continue
            texts.append(_string(block.get("text")))
            raw.extend(
                row
                for row in _items(block.get("annotations"))
                if _mapping(row).get("type") == "url_citation"
            )
    for value in _items(_mapping(data.get("usage")).get("grounding_tool_count")):
        count = _mapping(value)
        if count.get("type") == "google_search":
            calls = max(calls, _number(count.get("count")))
    if not calls:
        raise ValueError("provider did not execute Google Search")
    return SearchResult(
        sources=_sources(raw, domains),
        text=_bytes_text("\n".join(texts), SEARCH_TEXT_BYTES),
        calls=calls,
        **_usage(data),
    )


async def search_sources(
    *,
    provider: str,
    key: str,
    model: str,
    endpoint: str,
    query: str,
    max_uses: int,
    allowed_domains: list[str],
    client: httpx2.AsyncClient,
) -> SearchResult:
    """Один запрос поиска с явным ключом. Адрес провайдера проверяет вызывающий код.

    max_uses ограничивает серверные инструменты там, где API умеет это выразить.
    Gemini и Qwen возвращают фактическое число поисков; скрывать превышение нельзя.
    Автоматические повторы здесь не выполняются: это платный шаг общего конвейера.
    """
    if max_uses < 1:
        raise ValueError("provider search budget is empty")
    if not key:
        raise ValueError("provider search key is empty")
    text = _query(native_search_query(query), allowed_domains)
    base = endpoint.rstrip("/")
    if provider in {"deepseek", "kimi"}:
        if provider == "deepseek":
            root = base.removesuffix("/v1").removesuffix("/anthropic")
            url = root + "/v1/tools/search"
            body: dict[str, Any] = {"query": text[:128], "count": 10, "need_content": True}
            field_name = "results"
        else:
            url = base + "/tools/search_pro"
            body = {"text_query": text}
            field_name = "search_results"
        data = await _post(client, url, key, body)
        if not isinstance(data.get(field_name), list):
            raise ValueError("provider search response has no result list")
        found = _sources(data[field_name], allowed_domains)
        return SearchResult(
            sources=found,
            text=_bytes_text(
                "\n".join(_string(row.get("text")) for row in found), SEARCH_TEXT_BYTES
            ),
            calls=1,
        )
    if provider in {"openai", "qwen"}:
        tool: dict[str, Any] = {"type": "web_search"}
        body = {
            "model": model,
            "input": text,
            "tools": [tool],
            "tool_choice": "required",
            "max_output_tokens": SEARCH_MAX_OUTPUT_TOKENS,
            "store": False,
        }
        if provider == "openai":
            body["max_tool_calls"] = max_uses
            body["include"] = ["web_search_call.action.sources"]
            if allowed_domains:
                tool["filters"] = {
                    "allowed_domains": [domain.split("/")[0] for domain in allowed_domains]
                }
        data = await _post(client, base + "/responses", key, body)
        return _response_result(data, allowed_domains)
    if provider == "gemini":
        parsed = urlsplit(base)
        google_url = f"{parsed.scheme}://{parsed.netloc}/v1beta/interactions"
        body = {
            "model": model,
            "input": text,
            "tools": [{"type": "google_search"}],
            "store": False,
            "generation_config": {"max_output_tokens": SEARCH_MAX_OUTPUT_TOKENS},
        }
        data = await _post(client, google_url, key, body, google=True)
        return _google_result(data, allowed_domains)
    raise ValueError("unsupported provider search")
