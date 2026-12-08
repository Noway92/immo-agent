from __future__ import annotations

import logging
import time

from ..config import LeboncoinSourceConfig
from ..models import RawListing

logger = logging.getLogger(__name__)


class LeboncoinAPISource:
    """Connecteur optionnel vers Leboncoin via la lib `lbc` (avec backoff DataDome)."""

    def __init__(self, cfg: LeboncoinSourceConfig) -> None:
        self.cfg = cfg
        self._last_run_ts: float = 0.0
        self._cooldown_until: float = 0.0

    def fetch_listings(self) -> list[RawListing]:
        if not self.cfg.enabled or not self.cfg.search_urls:
            return []

        now = time.monotonic()
        if now < self._cooldown_until:
            remaining = int(self._cooldown_until - now)
            logger.info("Leboncoin en pause anti-blocage DataDome (%ss restantes).", remaining)
            return []
        if self._last_run_ts and (now - self._last_run_ts) < self.cfg.min_interval_seconds:
            return []

        try:
            import lbc  # type: ignore[import-not-found]
        except ImportError:
            logger.warning(
                "sources.leboncoin_api.enabled = true mais le paquet 'lbc' n'est pas installé. "
                "Lance `uv sync --extra leboncoin` ou utilise les alertes Gmail Leboncoin."
            )
            return []

        self._last_run_ts = now
        listings: list[RawListing] = []
        try:
            client = lbc.Client()
        except Exception as exc:
            logger.warning("Impossible d'initialiser le client lbc : %s", exc)
            return []

        for idx, search_url in enumerate(self.cfg.search_urls):
            if idx > 0:
                time.sleep(2.5)
            try:
                result = client.search(url=search_url, page=1, limit=25)
            except Exception as exc:
                msg = str(exc)
                if "403" in msg or "datadome" in msg.lower():
                    logger.warning(
                        "Leboncoin a déclenché un blocage DataDome (%s). Pause de 30 minutes.", msg
                    )
                    self._cooldown_until = time.monotonic() + 1800
                    break
                logger.warning("Erreur Leboncoin pour %s : %s", search_url, exc)
                continue

            for ad in getattr(result, "ads", []) or []:
                attrs = {
                    getattr(a, "key", ""): getattr(a, "value", None)
                    for a in (getattr(ad, "attributes", None) or [])
                }
                surface = _to_float(attrs.get("square"))
                rooms = _to_int(attrs.get("rooms"))
                bedrooms = _to_int(attrs.get("bedrooms"))
                loc = getattr(ad, "location", None)
                zipcode = getattr(loc, "zipcode", None) if loc else None
                city = getattr(loc, "city", None) if loc else None
                listings.append(
                    RawListing(
                        source="leboncoin",
                        url=str(getattr(ad, "url", "") or ""),
                        title=str(getattr(ad, "subject", "") or "Annonce Leboncoin"),
                        description=str(getattr(ad, "body", "") or ""),
                        price=_to_int(getattr(ad, "price", None)),
                        surface=surface,
                        rooms=rooms,
                        bedrooms=bedrooms,
                        zipcode=str(zipcode) if zipcode else None,
                        city=str(city) if city else None,
                        published_at=str(getattr(ad, "first_publication_date", "") or "") or None,
                        external_id=str(getattr(ad, "id", "") or "") or None,
                    )
                )
        return listings


def _to_int(value) -> int | None:
    if value is None:
        return None
    try:
        if isinstance(value, (list, tuple)) and value:
            value = value[0]
        return int(float(str(value).replace(" ", "").replace("€", "")))
    except (ValueError, TypeError):
        return None


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        if isinstance(value, (list, tuple)) and value:
            value = value[0]
        return float(str(value).replace(",", ".").replace(" ", ""))
    except (ValueError, TypeError):
        return None
