from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..models import Provider


@dataclass(frozen=True)
class ProviderView:
    """Detached, thread-safe snapshot of the Provider fields used during invocation."""

    id: str
    name: str
    kind: str
    base_url: str | None
    api_key_ciphertext: str | None
    models: tuple[str, ...]
    options: dict[str, Any]
    input_cost_per_1m: float
    output_cost_per_1m: float

    @classmethod
    def from_provider(cls, provider: Provider) -> ProviderView:
        return cls(
            id=provider.id,
            name=provider.name,
            kind=provider.kind or "openai",
            base_url=provider.base_url,
            api_key_ciphertext=provider.api_key_ciphertext,
            models=tuple(provider.models or ()),
            options=dict(provider.options or {}),
            input_cost_per_1m=float(provider.input_cost_per_1m or 0.0),
            output_cost_per_1m=float(provider.output_cost_per_1m or 0.0),
        )


def as_provider_view(provider: Provider | ProviderView) -> ProviderView:
    if isinstance(provider, ProviderView):
        return provider
    return ProviderView.from_provider(provider)
