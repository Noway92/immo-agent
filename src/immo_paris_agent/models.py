from __future__ import annotations

from dataclasses import dataclass, field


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


@dataclass(slots=True)
class RawListing:
    """Annonce brute issue d'une API directe (Jinka, Leboncoin) ou d'un e-mail."""

    source: str
    url: str
    title: str
    description: str
    price: int | None = None
    surface: float | None = None
    rooms: int | None = None
    bedrooms: int | None = None
    zipcode: str | None = None
    city: str | None = None
    furnished: bool | None = None
    published_at: str | None = None
    external_id: str | None = None


@dataclass(slots=True)
class CommuteInfo:
    """Temps de trajet calculé en transports en commun vers une destination."""

    destination_name: str
    duration_minutes: int
    lines: list[str] = field(default_factory=list)
    within_limit: bool = True
    provider: str = ""


@dataclass(slots=True)
class AnalyzedListing:
    """Annonce structurée, notée et enrichie par l'IA."""

    source: str
    title: str
    url: str
    price: int | None = None
    surface: float | None = None
    rooms: int | None = None
    bedrooms: int | None = None
    zipcode: str | None = None
    neighborhood: str | None = None
    two_real_bedrooms: str = "inconnu"  # "oui" | "non" | "a_verifier" | "inconnu"
    colocation_ok: str = "inconnu"  # "oui" | "non" | "a_verifier" | "inconnu"
    score: int = 5  # 0..10
    summary: str = ""
    pros: list[str] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)
    draft_message: str = ""
    duplicate_hint: str | None = None
    commutes: list[CommuteInfo] = field(default_factory=list)
