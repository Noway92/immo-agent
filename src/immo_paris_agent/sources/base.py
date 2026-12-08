from __future__ import annotations

from typing import Protocol

from ..models import SourceBatch
from ..storage import Storage


class SourceAdapter(Protocol):
    """Protocole commun à tous les adaptateurs de sources d'annonces."""

    name: str

    def fetch(self, storage: Storage, *, include_seen: bool = False) -> SourceBatch:
        ...
