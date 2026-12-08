"""Registre et connecteurs de sources d'annonces (Gmail IMAP, SeLoger, Jinka API, Leboncoin API)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .base import SourceAdapter

if TYPE_CHECKING:
    from ..config import AppConfig

AdapterFactory = Callable[["AppConfig"], SourceAdapter]

SOURCE_REGISTRY: dict[str, AdapterFactory] = {}


def register_source(name: str, factory: AdapterFactory) -> None:
    SOURCE_REGISTRY[name.lower()] = factory


def get_source_adapter(name: str, cfg: AppConfig) -> SourceAdapter:
    key = name.lower()
    if key not in SOURCE_REGISTRY:
        available = ", ".join(sorted(SOURCE_REGISTRY.keys())) or "(aucune)"
        raise KeyError(f"Source inconnue '{name}'. Sources enregistrées : {available}")
    return SOURCE_REGISTRY[key](cfg)


def list_registered_sources() -> list[str]:
    return sorted(SOURCE_REGISTRY.keys())


def _register_builtin_sources() -> None:
    from .jinka_api import JinkaAPISource
    from .leboncoin_api import LeboncoinAPISource
    from .seloger_mail import SeLogerMailAdapter

    register_source("seloger", lambda cfg: SeLogerMailAdapter(cfg))
    register_source("leboncoin", lambda cfg: LeboncoinAPISource(cfg.leboncoin_api))
    register_source("jinka", lambda cfg: JinkaAPISource(cfg.jinka_api, cfg.secrets))


_register_builtin_sources()
