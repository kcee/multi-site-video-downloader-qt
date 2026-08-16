from __future__ import annotations

import importlib
import inspect
import pkgutil
from dataclasses import dataclass

from .base import BaseProvider


@dataclass(slots=True)
class ProviderLoadError:
    module: str
    message: str


class ProviderRegistry:
    def __init__(self) -> None:
        self.providers: dict[str, BaseProvider] = {}
        self.errors: list[ProviderLoadError] = []

    def discover(self) -> None:
        self.providers.clear()
        self.errors.clear()
        package = importlib.import_module(__package__)
        for info in pkgutil.iter_modules(package.__path__):
            if info.name in {"base", "registry"} or info.name.startswith("_"):
                continue
            full_name = f"{__package__}.{info.name}"
            try:
                module = importlib.import_module(full_name)
                found = False
                for _, candidate in inspect.getmembers(module, inspect.isclass):
                    if (
                        candidate is not BaseProvider
                        and issubclass(candidate, BaseProvider)
                        and candidate.__module__ == module.__name__
                    ):
                        provider = candidate()
                        self._register(provider)
                        found = True
                if not found:
                    self.errors.append(
                        ProviderLoadError(full_name, "找不到 BaseProvider 實作")
                    )
            except Exception as exc:
                self.errors.append(ProviderLoadError(full_name, str(exc)))

    def _register(self, provider: BaseProvider) -> None:
        if provider.api_version != 1:
            raise RuntimeError(
                f"{provider.provider_id} API 版本 {provider.api_version} 不相容"
            )
        if not provider.provider_id or not provider.display_name:
            raise RuntimeError("Provider 缺少 provider_id 或 display_name")
        if provider.provider_id in self.providers:
            raise RuntimeError(f"重複的 Provider ID：{provider.provider_id}")
        self.providers[provider.provider_id] = provider

    def match(self, url: str) -> BaseProvider | None:
        ranked = sorted(
            ((p.match(url), p) for p in self.providers.values()),
            key=lambda item: item[0],
            reverse=True,
        )
        return ranked[0][1] if ranked and ranked[0][0] > 0 else None

    def get(self, provider_id: str) -> BaseProvider:
        try:
            return self.providers[provider_id]
        except KeyError as exc:
            raise RuntimeError(f"找不到網站模組：{provider_id}") from exc
