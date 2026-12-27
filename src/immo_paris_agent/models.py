from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass(slots=True)
class RawEmail:
    """E-mail d'alerte brut récupéré via IMAP."""

    uid: str
    message_id: str
    sender: str
    subject: str
    date: str
    source: str  # "seloger" | "gensdeconfiance" | "jinka" | "leboncoin" | "autre"
    text_body: str
    candidate_urls: list[str] = field(default_factory=list)
    text_plain: str = ""
    html: str = ""


@dataclass(slots=True)
class Listing:
    """Annonce normalisée produite par un adaptateur de source."""

    site: str  # "seloger" | "leboncoin" | "jinka" | "gensdeconfiance" | "autre"
    url: str
    title: str
    description: str = ""
    site_id: str | None = None
    source_label: str | None = None
    price: int | None = None
    surface: float | None = None
    rooms: int | None = None
    bedrooms: int | None = None
    zipcode: str | None = None
    city: str | None = None
    neighborhood: str | None = None
    furnished: bool | None = None
    published_at: str | None = None
    lat: float | None = None  # renseignées seulement si la source donne une position fiable
    lon: float | None = None

    @property
    def source(self) -> str:
        return self.site


@dataclass(slots=True)
class CommuteInfo:
    """Temps de trajet calculé en transports en commun vers une destination."""

    destination_name: str
    duration_minutes: int
    lines: list[str] = field(default_factory=list)
    within_limit: bool = True
    provider: str = ""
    estimated: bool = False  # calculé depuis le seul code postal


@dataclass(slots=True)
class AnalyzedListing:
    """Annonce structurée, notée et enrichie par les règles, trajets et l'IA."""

    source: str
    title: str
    url: str
    site_id: str | None = None
    source_label: str | None = None
    price: int | None = None
    surface: float | None = None
    rooms: int | None = None
    bedrooms: int | None = None
    zipcode: str | None = None
    neighborhood: str | None = None
    real_bedrooms_ok: str = "inconnu"  # "oui" | "non" | "a_verifier" | "inconnu"
    colocation_ok: str = "inconnu"  # "oui" | "non" | "a_verifier" | "inconnu"
    score: int = 5  # 0..10
    summary: str = ""
    pros: list[str] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)
    draft_message: str = ""
    duplicate_hint: str | None = None
    commutes: list[CommuteInfo] = field(default_factory=list)
    needs_check: list[str] = field(default_factory=list)
    # washing_machine / dishwasher / full_kitchen / separate_wc -> "oui" | "branchement" | "non" | "inconnu"
    equipments: dict[str, str] = field(default_factory=dict)


SourceEventKind = Literal["ok", "blocked", "auth_expired", "error", "parse_failed"]


@dataclass(slots=True)
class SourceEvent:
    """Événement d'état émis par un adaptateur de source."""

    source: str
    kind: SourceEventKind
    message: str = ""
    items_count: int = 0
    cooldown_seconds: int = 0
    counters: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class SourceBatch:
    """Résultat d'un passage d'adaptateur : annonces normalisées et événements."""

    listings: list[Listing] = field(default_factory=list)
    events: list[SourceEvent] = field(default_factory=list)
