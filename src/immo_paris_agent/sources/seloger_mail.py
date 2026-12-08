from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlparse, urlunparse

import httpx

from ..commute import extract_location_from_url
from ..models import Listing, RawEmail, SourceBatch, SourceEvent
from .gmail_imap import GmailIMAPSource, sender_matches_domains

if TYPE_CHECKING:
    from ..config import AppConfig
    from ..storage import Storage

logger = logging.getLogger(__name__)

_SELOGER_DOMAINS = ["seloger.com", "logic-immo.com"]
_ALLOWED_TRACKER_HOSTS = {"click.by.seloger.com"}
_ALLOWED_DEST_HOSTS = {"www.seloger.com", "seloger.com"}
_SELOGER_AD_PATH_RE = re.compile(r"^/annonce/location/.+/([A-Za-z0-9]+)/?$", re.IGNORECASE)
_FORBIDDEN_DEST_FRAGMENTS = ("/mes-alertes", "desinscription", "désinscription", "unsubscribe")
_MASK_TRACKER_RE = re.compile(r"https?://click\.by\.seloger\.com/\S+", re.IGNORECASE)


class ResolutionCapReached(Exception):
    """Plafond de résolutions par cycle atteint (report au cycle suivant, pas un échec)."""


class _MaskSeLogerTrackerFilter(logging.Filter):
    """Masque toute URL click.by.seloger.com dans les logs httpx/httpcore."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "click.by.seloger.com" in record.msg:
            record.msg = _MASK_TRACKER_RE.sub("https://click.by.seloger.com/?qs=***", record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _MASK_TRACKER_RE.sub("https://click.by.seloger.com/?qs=***", str(a))
                    if "click.by.seloger.com" in str(a)
                    else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (
                        _MASK_TRACKER_RE.sub("https://click.by.seloger.com/?qs=***", str(v))
                        if "click.by.seloger.com" in str(v)
                        else v
                    )
                    for k, v in record.args.items()
                }
        return True


def _install_tracker_log_filter() -> None:
    flt = _MaskSeLogerTrackerFilter()
    for name in ("httpx", "httpcore"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, _MaskSeLogerTrackerFilter) for f in lg.filters):
            lg.addFilter(flt)


_install_tracker_log_filter()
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


def validate_seloger_destination(location: str) -> tuple[str, str] | None:
    """Valide un en-tête Location SeLoger et retourne `(clean_url, site_id)` ou `None`."""
    if not location:
        return None
    parsed = urlparse(location.strip())
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() not in _ALLOWED_DEST_HOSTS:
        return None
    path_low = parsed.path.lower()
    if any(frag in path_low for frag in _FORBIDDEN_DEST_FRAGMENTS):
        return None
    m = _SELOGER_AD_PATH_RE.match(parsed.path)
    if not m:
        return None
    site_id = m.group(1)
    clean_url = urlunparse(("https", "www.seloger.com", parsed.path.rstrip("/"), "", "", ""))
    return clean_url, site_id


class SeLogerResolver:
    """Résout uniquement les liens d'annonce SeLoger (GET sans suivre la redirection, jamais loggué en clair)."""

    def __init__(
        self,
        *,
        max_resolutions: int = 30,
        delay_seconds: float = 0.25,
        timeout_seconds: float = 5.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.max_resolutions = max(1, max_resolutions)
        self.delay_seconds = max(0.0, delay_seconds)
        self.timeout_seconds = timeout_seconds
        self._injected_client = http_client
        self._mem_cache: dict[str, tuple[str, str]] = {}
        self.resolutions_done: int = 0
        self.forbidden_url_hits: int = 0

    def reset_cycle_counters(self) -> None:
        self.resolutions_done = 0
        self.forbidden_url_hits = 0

    def resolve(self, block: SeLogerBlock, storage: Storage | None = None) -> tuple[str, str] | None:
        """Retourne `(clean_url, site_id)` pour un bloc d'annonce, ou `None` en cas d'échec/rejet."""
        h = block.tracking_hash
        if h in self._mem_cache:
            return self._mem_cache[h]

        if storage is not None:
            cached = storage.get_resolved_tracker(h)
            if cached:
                self._mem_cache[h] = cached
                return cached

        parsed_src = urlparse(block.tracking_url)
        if parsed_src.scheme.lower() != "https" or parsed_src.netloc.lower() not in _ALLOWED_TRACKER_HOSTS:
            logger.warning("Tracker SeLoger ignoré (hôte non autorisé, hash=%s).", h)
            return None

        if self.resolutions_done >= self.max_resolutions:
            logger.warning("Plafond de %d résolutions SeLoger/cycle atteint (hash=%s).", self.max_resolutions, h)
            raise ResolutionCapReached(f"Plafond de {self.max_resolutions} résolutions atteint")

        if self.resolutions_done > 0 and self.delay_seconds > 0:
            time.sleep(self.delay_seconds)

        self.resolutions_done += 1
        try:
            if self._injected_client is not None:
                resp = self._injected_client.get(block.tracking_url, follow_redirects=False)
            else:
                with httpx.Client(follow_redirects=False, timeout=self.timeout_seconds) as client:
                    resp = client.get(block.tracking_url)
        except Exception as exc:
            logger.warning("Échec réseau résolution SeLoger (hash=%s) : %s", h, type(exc).__name__)
            return None

        location = resp.headers.get("location", "")
        if any(frag in location.lower() for frag in _FORBIDDEN_DEST_FRAGMENTS):
            self.forbidden_url_hits += 1
            logger.warning("Destination SeLoger interdite rejetée (hash=%s).", h)
            return None

        validated = validate_seloger_destination(location)
        if not validated:
            logger.warning(
                "Destination SeLoger non retenue (hash=%s, HTTP %s).",
                h,
                resp.status_code,
            )
            return None

        clean_url, site_id = validated
        self._mem_cache[h] = (clean_url, site_id)
        if storage is not None:
            storage.save_resolved_tracker(h, clean_url, site_id)
        return clean_url, site_id


def block_to_listing(block: SeLogerBlock, resolved_url: str, site_id: str, published_at: str = "") -> Listing:
    zipcode = block.zipcode
    city = block.city
    if not zipcode:
        url_zip, url_city = extract_location_from_url(resolved_url)
        if url_zip:
            zipcode = url_zip
        if not city and url_city:
            city = url_city
    desc_parts = [block.snippet]
    if block.different_location:
        desc_parts.append("Note SeLoger : Localisation différente de l'alerte.")
    return Listing(
        site="seloger",
        site_id=site_id,
        url=resolved_url,
        title=block.title,
        description="\n".join(desc_parts).strip(),
        price=block.price,
        surface=block.surface,
        rooms=block.rooms,
        bedrooms=block.bedrooms,
        zipcode=zipcode,
        city=city,
        neighborhood=block.neighborhood,
        published_at=published_at or None,
    )


class SeLogerMailAdapter:
    """Adaptateur `test-source seloger` : lit les alertes SeLoger Gmail, parse et résout sans écrire en base."""

    name = "seloger"

    def __init__(self, cfg: AppConfig, http_client: httpx.Client | None = None) -> None:
        self.cfg = cfg
        self.gmail = GmailIMAPSource(cfg.gmail, cfg.secrets)
        self.resolver = SeLogerResolver(
            max_resolutions=cfg.gmail.seloger_max_resolutions_per_run,
            delay_seconds=cfg.gmail.seloger_resolve_delay_seconds,
            http_client=http_client,
        )

    def fetch(self, storage: Storage, *, include_seen: bool = False) -> SourceBatch:
        already_seen = None if include_seen else storage.is_email_seen
        lookback = storage.gmail_lookback_days(self.cfg.gmail.lookback_days)
        emails = self.gmail.fetch_recent_emails(already_seen_check=already_seen, lookback_days=lookback)
        self.resolver.reset_cycle_counters()

        listings: list[Listing] = []
        events: list[SourceEvent] = []
        seen_ids: set[str] = set()
        for mail in emails:
            if not is_seloger_sender(mail.sender):
                continue
            parsed = parse_seloger_email(mail, self.cfg.gmail.seloger_ignore_subject_patterns)
            if parsed.is_newsletter:
                continue
            if parsed.parse_failed:
                events.append(SourceEvent(source="seloger", kind="parse_failed", message=mail.subject))
                continue
            for block in parsed.blocks:
                # En mode test-source, cache en mémoire uniquement (pas d'écriture DB)
                try:
                    resolved = self.resolver.resolve(block, storage=None)
                except ResolutionCapReached:
                    break
                if not resolved:
                    continue
                clean_url, site_id = resolved
                if site_id in seen_ids:
                    continue
                seen_ids.add(site_id)
                listings.append(block_to_listing(block, clean_url, site_id, published_at=mail.date))

        events.append(
            SourceEvent(
                source="seloger",
                kind="ok",
                items_count=len(listings),
                counters={
                    "seloger_resolutions": self.resolver.resolutions_done,
                    "seloger_forbidden_urls": self.resolver.forbidden_url_hits,
                },
            )
        )
        return SourceBatch(listings=listings, events=events)
