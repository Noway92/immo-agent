from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from ..config import LeboncoinSourceConfig
from ..models import Listing, SourceBatch, SourceEvent
from ..storage import Storage

logger = logging.getLogger(__name__)

_MIN_FLOOR_SECONDS = 600
_DATADOME_COOLDOWN_SECONDS = 1800
_CATCHUP_OUTAGE_HOURS = 6.0
_CATCHUP_PAGES = 3


def _normalize_city_locations(raw_locations: str) -> str:
    """Corrige le bug de `lbc` : une ville `Paris__lat_lng_9370` (3 valeurs) omet `radius` et renvoie toute la France."""
    fixed: list[str] = []
    for loc in raw_locations.split(","):
        if "__" in loc and not loc.startswith(("d_", "r_")):
            head, tail = loc.split("__", 1)
            parts = tail.split("_")
            if len(parts) == 3:
                tail = f"{tail}_{parts[2]}"
            fixed.append(f"{head}__{tail}")
        else:
            fixed.append(loc)
    return ",".join(fixed)


def _ensure_newest_sort(url: str) -> str:
    parsed = urlparse(url)
    params: list[tuple[str, str]] = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        kl = k.lower()
        if kl in ("sort", "order"):
            continue
        if kl == "locations":
            v = _normalize_city_locations(v)
        params.append((k, v))
    params.extend([("sort", "time"), ("order", "desc")])
    return urlunparse(parsed._replace(query=urlencode(params, safe=",")))


def _extract_attr_map(ad: Any) -> dict[str, Any]:
    raw_attrs = getattr(ad, "attributes", None)
    if isinstance(raw_attrs, dict):
        return {str(k): getattr(v, "value", v) for k, v in raw_attrs.items()}
    if isinstance(raw_attrs, (list, tuple)):
        return {str(getattr(a, "key", "")): getattr(a, "value", None) for a in raw_attrs}
    return {}


def _lbc_client_class() -> type:
    """`lbc.Client` qui envoie toujours le User-Agent de l'application mobile."""
    import lbc  # type: ignore[import-not-found]

    class Client(lbc.Client):
        # shortcut: contourne un bug de lbc 1.2.4, à retirer quand sa branche iOS retournera une valeur
        def _generate_user_agent(self) -> str:
            # La bibliothèque ne renvoie rien une fois sur deux : Leboncoin répond alors 403
            for _ in range(50):
                if user_agent := super()._generate_user_agent():
                    return user_agent
            raise RuntimeError("lbc ne fournit aucun User-Agent")

    return Client


def parse_lbc_ad(ad: Any) -> Listing | None:
    url = str(getattr(ad, "url", "") or "").strip()
    ad_id = str(getattr(ad, "id", "") or "").strip() or None
    if not url and not ad_id:
        return None
    attrs = _extract_attr_map(ad)
    loc = getattr(ad, "location", None)
    zipcode = str(getattr(loc, "zipcode", "") or "").strip() or None
    city = str(getattr(loc, "city", "") or "").strip() or None
    # Coordonnées retenues seulement pour une adresse : sinon c'est le centre d'une zone
    lat = lon = None
    if getattr(loc, "source", None) == "address" and not getattr(loc, "is_shape", True):
        lat, lon = _to_float(getattr(loc, "lat", None)), _to_float(getattr(loc, "lng", None))
        if lat is None or lon is None:
            lat = lon = None

    return Listing(
        site="leboncoin",
        site_id=ad_id,
        url=url,
        title=str(getattr(ad, "subject", "") or "Annonce Leboncoin").strip(),
        description=str(getattr(ad, "body", "") or "").strip(),
        price=_to_int(getattr(ad, "price", None)),
        surface=_to_float(attrs.get("square")),
        rooms=_to_int(attrs.get("rooms")),
        bedrooms=_to_int(attrs.get("bedrooms")),
        zipcode=zipcode,
        city=city,
        published_at=str(getattr(ad, "first_publication_date", "") or "").strip() or None,
        lat=lat,
        lon=lon,
    )


class LeboncoinAPISource:
    """Adaptateur Leboncoin via `lbc` avec intervalles et pauses DataDome persistés en SQLite."""

    name = "leboncoin"

    def __init__(self, cfg: LeboncoinSourceConfig, client_factory=None) -> None:
        self.cfg = cfg
        self._client_factory = client_factory

    def _build_client(self):
        if self._client_factory is not None:
            return self._client_factory()
        # Une seule relance : le défaut (5) envoie 6 requêtes par refus et entretient le blocage DataDome
        return _lbc_client_class()(max_retries=1)

    def fetch(self, storage: Storage, *, include_seen: bool = False) -> SourceBatch:
        if not self.cfg.enabled or not self.cfg.search_urls:
            return SourceBatch()

        min_interval = max(_MIN_FLOOR_SECONDS, self.cfg.min_interval_seconds)
        ready, reason = storage.is_source_ready(self.name, min_interval)
        if not ready:
            logger.info("Leboncoin ignoré pour ce cycle (%s).", reason)
            return SourceBatch()

        try:
            client = self._build_client()
        except ImportError:
            msg = "Paquet 'lbc' non installé. Lance `uv sync`."
            logger.warning(msg)
            return SourceBatch(events=[SourceEvent(source=self.name, kind="error", message=msg)])
        except Exception as exc:
            msg = f"Initialisation client lbc échouée : {exc}"
            logger.warning(msg)
            return SourceBatch(events=[SourceEvent(source=self.name, kind="error", message=msg)])

        hours_down = storage.hours_since_last_success(self.name)
        max_pages = _CATCHUP_PAGES if (hours_down is not None and hours_down > _CATCHUP_OUTAGE_HOURS) else 1

        listings: list[Listing] = []
        seen_batch_ids: set[str] = set()
        events: list[SourceEvent] = []
        blocked = False

        for url_idx, raw_url in enumerate(self.cfg.search_urls):
            if blocked:
                break
            search_url = _ensure_newest_sort(raw_url.strip())
            for page in range(1, max_pages + 1):
                if url_idx > 0 or page > 1:
                    time.sleep(2.0)
                try:
                    result = client.search(url=search_url, page=page, limit=35)
                except Exception as exc:
                    msg = str(exc)
                    exc_sig = f"{type(exc).__name__} {msg}".lower()
                    if "403" in exc_sig or "datadome" in exc_sig:
                        logger.warning(
                            "Leboncoin bloqué (DataDome/403). Pause persistée de 30 minutes."
                        )
                        events.append(
                            SourceEvent(
                                source=self.name,
                                kind="blocked",
                                message=msg[:200],
                                cooldown_seconds=_DATADOME_COOLDOWN_SECONDS,
                            )
                        )
                        blocked = True
                        break
                    logger.warning("Erreur Leboncoin page %d : %s", page, msg[:200])
                    events.append(SourceEvent(source=self.name, kind="error", message=msg[:200]))
                    break

                ads = getattr(result, "ads", None) or []
                if not ads:
                    break
                for ad in ads:
                    parsed = parse_lbc_ad(ad)
                    if not parsed:
                        continue
                    dedup_key = parsed.site_id or parsed.url
                    if dedup_key in seen_batch_ids:
                        continue
                    seen_batch_ids.add(dedup_key)
                    if not include_seen and storage.is_listing_seen(
                        parsed.url, parsed.site, parsed.title, parsed.price, site_id=parsed.site_id
                    ):
                        continue
                    listings.append(parsed)

        if not blocked and not any(e.kind == "error" for e in events):
            events.append(SourceEvent(source=self.name, kind="ok", items_count=len(listings)))

        return SourceBatch(listings=listings, events=events)


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (list, tuple)) and value:
            value = value[0]
        return int(float(str(value).replace("\u202f", "").replace("\xa0", "").replace(" ", "").replace("€", "")))
    except (ValueError, TypeError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (list, tuple)) and value:
            value = value[0]
        return float(str(value).replace("\u202f", "").replace("\xa0", "").replace(",", ".").replace(" ", ""))
    except (ValueError, TypeError):
        return None
