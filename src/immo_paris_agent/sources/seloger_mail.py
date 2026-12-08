from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from ..models import RawEmail
from .gmail_imap import sender_matches_domains

_SELOGER_DOMAINS = ["seloger.com", "logic-immo.com"]
_TRACKING_URL_RE = re.compile(r"^https://click\.by\.seloger\.com/\S+$", re.IGNORECASE)
_PRICE_LINE_RE = re.compile(
    r"(\d[\d\s\u202f\xa0]{2,6})\s*€\s*/\s*mois(?:\s+(.*))?$",
    re.IGNORECASE,
)
_ROOMS_RE = re.compile(r"(\d+)\s*pi[eè]ces?", re.IGNORECASE)
_BEDROOMS_RE = re.compile(r"(\d+)\s*chambres?", re.IGNORECASE)
_SURFACE_RE = re.compile(r"(\d{1,3}(?:[.,]\d{1,2})?)\s*m[²2]", re.IGNORECASE)
_ZIP_PARENS_RE = re.compile(r"\((\d{5})\)")
_ZIP_PLAIN_RE = re.compile(r"\b(\d{5})\b")


@dataclass(slots=True)
class SeLogerBlock:
    """Bloc d'annonce extrait d'un e-mail d'alerte SeLoger avant résolution du lien."""

    tracking_url: str
    tracking_hash: str
    price: int
    charges_note: str = ""
    title: str = ""
    rooms: int | None = None
    bedrooms: int | None = None
    surface: float | None = None
    neighborhood: str | None = None
    city: str | None = None
    zipcode: str | None = None
    different_location: bool = False
    snippet: str = ""


@dataclass(slots=True)
class SeLogerParseResult:
    is_newsletter: bool = False
    blocks: list[SeLogerBlock] = field(default_factory=list)
    parse_failed: bool = False


def is_seloger_sender(sender: str) -> bool:
    """Aiguillage strict sur le domaine de l'expéditeur (jamais sur l'objet ou le corps)."""
    return sender_matches_domains(sender, _SELOGER_DOMAINS)


def is_seloger_newsletter(subject: str, ignore_patterns: list[str]) -> bool:
    sub_low = (subject or "").lower()
    return any(p.lower() in sub_low for p in ignore_patterns if p and p.strip())


def tracker_hash(url: str) -> str:
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:20]


def _clean_int(raw: str) -> int:
    cleaned = raw.replace("\u202f", "").replace("\xa0", "").replace(" ", "")
    return int(cleaned)


def parse_seloger_email(
    mail: RawEmail,
    newsletter_patterns: list[str] | None = None,
) -> SeLogerParseResult:
    """Parseur pur sur le `text/plain` ordonné d'un e-mail SeLoger."""
    patterns = newsletter_patterns if newsletter_patterns is not None else [
        "vous adresse ses dernières exclusivités",
        "dernières exclusivités",
    ]
    if is_seloger_newsletter(mail.subject, patterns):
        return SeLogerParseResult(is_newsletter=True, blocks=[], parse_failed=False)

    raw_plain = mail.text_plain or ""
    lines = [line.strip() for line in raw_plain.splitlines() if line.strip()]
    if not lines:
        return SeLogerParseResult(is_newsletter=False, blocks=[], parse_failed=True)

    price_indices: list[int] = []
    for idx, line in enumerate(lines):
        if _PRICE_LINE_RE.search(line):
            price_indices.append(idx)

    blocks: list[SeLogerBlock] = []
    for pos, p_idx in enumerate(price_indices):
        # Cherche le lien de tracking qui précède immédiatement la ligne de prix (1 à 2 lignes au-dessus)
        tracking_url = ""
        for back in range(1, 3):
            if p_idx - back >= 0 and _TRACKING_URL_RE.match(lines[p_idx - back]):
                tracking_url = lines[p_idx - back]
                break
        if not tracking_url:
            continue

        # Détecte la bannière "Localisation différente" au-dessus du bloc
        different_loc = False
        for back in range(1, 5):
            if p_idx - back >= 0 and "localisation différente" in lines[p_idx - back].lower():
                different_loc = True
                break

        price_match = _PRICE_LINE_RE.search(lines[p_idx])
        assert price_match is not None
        price = _clean_int(price_match.group(1))
        charges_note = (price_match.group(2) or "").strip()

        next_p_idx = price_indices[pos + 1] if pos + 1 < len(price_indices) else len(lines)
        block_end = min(next_p_idx, p_idx + 16)

        # Collecte les lignes textuelles (hors URLs) jusqu'à "Voir l'annonce"
        info_lines: list[str] = []
        for j in range(p_idx + 1, block_end):
            line_j = lines[j]
            if _TRACKING_URL_RE.match(line_j):
                continue
            low_j = line_j.lower()
            if "voir l'annonce" in low_j or "voir l’annonce" in low_j:
                break
            if "gérer mes alertes" in low_j or "se désabonner" in low_j:
                break
            info_lines.append(line_j)

        title = info_lines[0] if info_lines else f"Annonce SeLoger {price} €"
        spec_info = "\n".join(info_lines[1:])
        joined_info = "\n".join(info_lines)

        rooms: int | None = None
        bedrooms: int | None = None
        surface: float | None = None
        zipcode: str | None = None
        neighborhood: str | None = None
        city: str | None = None

        m_rooms = _ROOMS_RE.search(spec_info) or _ROOMS_RE.search(joined_info)
        if m_rooms:
            rooms = int(m_rooms.group(1))
        m_bed = _BEDROOMS_RE.search(spec_info) or _BEDROOMS_RE.search(joined_info)
        if m_bed:
            bedrooms = int(m_bed.group(1))
        m_surf = _SURFACE_RE.search(spec_info) or _SURFACE_RE.search(joined_info)
        if m_surf:
            surface = float(m_surf.group(1).replace(",", "."))

        zip_line_idx: int | None = None
        for k, iline in enumerate(info_lines):
            m_zp = _ZIP_PARENS_RE.search(iline)
            if m_zp:
                zipcode = m_zp.group(1)
                zip_line_idx = k
                break
        if zipcode is None:
            m_z = _ZIP_PLAIN_RE.search(joined_info)
            if m_z:
                zipcode = m_z.group(1)

        if zip_line_idx is not None:
            # Format typique SeLoger :
            #   k-2 : "Dupleix-Motte Picquet,"
            #   k-1 : "Paris 15ème arrondissement"
            #   k   : "(75015)"
            loc_candidates: list[str] = []
            for back in range(1, 3):
                idx_c = zip_line_idx - back
                if idx_c >= 1:
                    cand = info_lines[idx_c].rstrip(",").strip()
                    if not _ROOMS_RE.search(cand) and not _SURFACE_RE.search(cand):
                        loc_candidates.insert(0, cand)
            if len(loc_candidates) == 2:
                neighborhood, city = loc_candidates[0], loc_candidates[1]
            elif len(loc_candidates) == 1:
                city = loc_candidates[0]

        snippet = f"{lines[p_idx]}\n{joined_info}".strip()
        blocks.append(
            SeLogerBlock(
                tracking_url=tracking_url,
                tracking_hash=tracker_hash(tracking_url),
                price=price,
                charges_note=charges_note,
                title=title,
                rooms=rooms,
                bedrooms=bedrooms,
                surface=surface,
                neighborhood=neighborhood,
                city=city,
                zipcode=zipcode,
                different_location=different_loc,
                snippet=snippet,
            )
        )

    return SeLogerParseResult(
        is_newsletter=False,
        blocks=blocks,
        parse_failed=(len(blocks) == 0),
    )
