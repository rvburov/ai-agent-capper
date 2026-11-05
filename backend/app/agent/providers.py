"""Каталог провайдеров ИИ и адресов API. Секрет не определяет провайдера по префиксу."""

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

ProviderId = Literal["anthropic", "openai", "deepseek", "kimi", "qwen", "gemini"]


@dataclass(frozen=True)
class ProviderSpec:
    id: ProviderId
    label: str
    base_url: str
    default_parse_model: str
    default_news_model: str
    default_analysis_model: str
    supports_batch: bool = False
    supports_news: bool = True


PROVIDERS: dict[ProviderId, ProviderSpec] = {
    "anthropic": ProviderSpec(
        "anthropic",
        "Anthropic (Claude)",
        "https://api.anthropic.com",
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5-5",
        True,
    ),
    "openai": ProviderSpec(
        "openai",
        "OpenAI (ChatGPT)",
        "https://api.openai.com/v1",
        "gpt-5.5",
        "gpt-5.5",
        "gpt-5.5",
    ),
    "deepseek": ProviderSpec(
        "deepseek",
        "DeepSeek",
        "https://api.deepseek.com/v1",
        "deepseek-flash",
        "deepseek-v4-pro",
        "deepseek-v4-pro",
    ),
    "kimi": ProviderSpec(
        "kimi",
        "Kimi",
        "https://api.moonshot.ai/v1",
        "kimi-k3.1-pro",
        "kimi-k3.1-pro",
        "kimi-k3.1-pro",
    ),
    "qwen": ProviderSpec(
        "qwen",
        "Qwen",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "qwen3.8-max",
        "qwen3.8-max",
        "qwen3.8-max",
        supports_news=False,
    ),
    "gemini": ProviderSpec(
        "gemini",
        "Gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-3.8-flash",
        "gemini-3.8-flash",
        "gemini-3.8-flash",
        supports_news=False,
    ),
}


def provider_id(value: str) -> ProviderId:
    if value not in PROVIDERS:
        raise ValueError("unknown AI provider")
    return value


def validate_endpoint(provider: str, endpoint: str | None = None) -> str:
    """Адрес задается сервером: ключ нельзя отправить на произвольный хост."""
    spec = PROVIDERS[provider_id(provider)]
    value = (endpoint or spec.base_url).rstrip("/")
    parsed = urlsplit(value)
    expected = urlsplit(spec.base_url)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
    ):
        raise ValueError("invalid AI provider endpoint")
    if provider == "qwen":
        host = parsed.hostname or ""
        legacy = {
            "dashscope-intl.aliyuncs.com",
            "dashscope.aliyuncs.com",
            "dashscope-us.aliyuncs.com",
            "cn-hongkong.dashscope.aliyuncs.com",
        }
        workspace = re.fullmatch(
            r"[a-zA-Z0-9-]+\.(?:ap-southeast-1|cn-beijing|cn-hongkong|us-east-1|"
            r"eu-central-1|ap-northeast-1)\.maas\.aliyuncs\.com",
            host,
        )
        if (host not in legacy and not workspace) or parsed.path != "/compatible-mode/v1":
            raise ValueError("invalid Qwen endpoint")
    elif parsed.hostname != expected.hostname or parsed.path != expected.path:
        raise ValueError("invalid AI provider endpoint")
    return value


class ProviderKey(str):
    """Ключ и его назначение. Значение остается строкой для совместимости SDK."""

    provider: ProviderId
    endpoint: str | None

    def __new__(
        cls, value: str, *, provider: str = "anthropic", endpoint: str | None = None
    ) -> "ProviderKey":
        obj = super().__new__(cls, value)
        obj.provider = provider_id(provider)
        obj.endpoint = validate_endpoint(provider, endpoint) if endpoint else None
        return obj


def resolve_model(model: str, provider: str = "anthropic") -> tuple[ProviderId, str]:
    """Префикс хранит провайдера в журнале, наружу API получает исходный id модели."""
    selected = provider_id(provider)
    if ":" in model:
        prefix, model = model.split(":", 1)
        selected = provider_id(prefix)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", model):
        raise ValueError("invalid AI model identifier")
    return selected, model
