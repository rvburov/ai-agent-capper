"""Подключения провайдеров ИИ: ключи принимаются, но никогда не возвращаются."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.agent.providers import ProviderId
from app.schemas.me import TotpCodeStr

ModelId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$",
    ),
]
Price = Annotated[Decimal, Field(ge=0, le=10000, max_digits=10, decimal_places=4)]
ProviderScope = Literal["admin", "own"]


class ProviderModelPrice(BaseModel):
    """Тариф конкретной модели: доллары за миллион токенов и за один поиск."""

    model_config = ConfigDict(extra="forbid")

    model: ModelId
    input: Price
    output: Price
    cache_read: Price = Decimal(0)
    cache_write_5m: Price = Decimal(0)
    cache_write_1h: Price = Decimal(0)
    search_price: Price = Decimal(0)
    long_input_threshold: Annotated[int, Field(ge=1, le=10_000_000)] | None = None
    long_multiplier: (
        Annotated[Decimal, Field(ge=1, le=Decimal("99.99"), decimal_places=2)] | None
    ) = None

    @model_validator(mode="after")
    def complete_tier(self) -> "ProviderModelPrice":
        if (self.long_input_threshold is None) != (self.long_multiplier is None):
            raise ValueError("long-context price requires threshold and multiplier")
        return self


class ProviderModels(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parse_model: ModelId
    news_model: ModelId
    analysis_model: ModelId
    postmortem_model: ModelId | None = None

    @model_validator(mode="after")
    def default_postmortem(self) -> "ProviderModels":
        if self.postmortem_model is None:
            self.postmortem_model = self.analysis_model
        return self


class ProviderSettings(ProviderModels):
    """Модели и явно заданные тарифы; неизвестный тариф не считается бесплатным."""

    news_enabled: bool = True
    prices: list[ProviderModelPrice] = Field(default_factory=list, max_length=16)

    def models(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                model
                for model in (
                    self.parse_model,
                    self.news_model if self.news_enabled else None,
                    self.analysis_model,
                    self.postmortem_model,
                )
                if model is not None
            )
        )


class ProviderSaveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: (
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True, min_length=16, max_length=512, pattern=r"^[!-~]+$"
            ),
        ]
        | None
    ) = None
    settings: ProviderSettings
    totp_code: TotpCodeStr | None = None

    @model_validator(mode="after")
    def complete_prices(self) -> "ProviderSaveIn":
        names = [price.model for price in self.settings.prices]
        if len(names) != len(set(names)) or not set(self.settings.models()).issubset(names):
            raise ValueError("each configured model requires one explicit price")
        return self


class ProviderConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    totp_code: TotpCodeStr | None = None


class ProviderStateOut(BaseModel):
    provider: ProviderId
    label: str
    has_key: bool
    last4: str | None
    verified_at: datetime | None
    active: bool
    settings: ProviderSettings | None
    defaults: ProviderModels
    legacy: bool = False
    ready: bool
    prices_ready: bool
    news_supported: bool = True
    structured_output_supported: bool = True
    published_prices: list[ProviderModelPrice] = Field(default_factory=list)


class ProviderConnectionsOut(BaseModel):
    scope: ProviderScope
    mode: Literal["shared", "own"]
    active_provider: ProviderId
    connections: list[ProviderStateOut]
