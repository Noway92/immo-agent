from __future__ import annotations

import logging
from typing import Any

import httpx

from ..config import JinkaSourceConfig, SecretsConfig
from ..models import RawListing

logger = logging.getLogger(__name__)


class JinkaAPISource:
    """Connecteur optionnel vers l'API Jinka (api.jinka.fr/apiv2)."""

    def __init__(self, cfg: JinkaSourceConfig, secrets: SecretsConfig) -> None:
        self.cfg = cfg
        self.secrets = secrets

    def fetch_listings(self) -> list[RawListing]:
        if not self.cfg.enabled:
            return []
        if not self.secrets.jinka_access_token:
            logger.warning("sources.jinka_api.enabled = true mais JINKA_ACCESS_TOKEN est vide.")
            return []

        base = self.cfg.api_base_url.rstrip("/")
        headers = {
            "Authorization": f"Bearer {self.secrets.jinka_access_token}",
            "Accept": "application/json",
            "User-Agent": "immo-paris-agent/0.1",
        }
        listings: list[RawListing] = []
        with httpx.Client(headers=headers, timeout=20.0) as client:
            alerts_resp = client.get(f"{base}/alert")
            alerts_resp.raise_for_status()
            alerts_payload = alerts_resp.json()
            alerts = alerts_payload if isinstance(alerts_payload, list) else alerts_payload.get("alerts", [])

            for alert in alerts:
                alert_id = alert.get("id") or alert.get("token")
                if not alert_id:
                    continue
                dash_resp = client.get(f"{base}/alert/{alert_id}/dashboard", params={"filter": "all", "page": 1})
                if dash_resp.status_code != 200:
                    logger.warning("Jinka dashboard %s a répondu HTTP %s", alert_id, dash_resp.status_code)
                    continue
                dash = dash_resp.json()
                ads = dash.get("ads") or dash.get("listings") or []
                for ad in ads:
                    parsed = self._parse_ad(ad)
                    if parsed:
                        listings.append(parsed)
        return listings

    def _parse_ad(self, ad: dict[str, Any]) -> RawListing | None:
        ad_id = str(ad.get("id") or "").strip()
        url = str(ad.get("url") or ad.get("source_url") or (f"https://www.jinka.fr/alert_result?ad={ad_id}" if ad_id else "")).strip()
        if not url:
            return None
        price = ad.get("rent") if ad.get("rent") is not None else ad.get("price")
        surface = ad.get("area") if ad.get("area") is not None else ad.get("surface")
        rooms = ad.get("room") if ad.get("room") is not None else ad.get("rooms")
        bedrooms = ad.get("bedroom") if ad.get("bedroom") is not None else ad.get("bedrooms")
        zipcode = str(ad.get("postal_code") or ad.get("zipcode") or "").strip() or None
        city = str(ad.get("city") or "").strip() or None
        origin = str(ad.get("source") or "jinka").strip()
        title = str(ad.get("title") or f"Annonce Jinka ({origin}) - {city or ''} {zipcode or ''}").strip()
        description = str(ad.get("description") or "").strip()
        return RawListing(
            source="jinka",
            url=url,
            title=title,
            description=description or f"Source d'origine: {origin}. {title}",
            price=_safe_int(price),
            surface=_safe_float(surface),
            rooms=_safe_int(rooms),
            bedrooms=_safe_int(bedrooms),
            zipcode=zipcode,
            city=city,
            furnished=ad.get("furnished") if isinstance(ad.get("furnished"), bool) else None,
            published_at=str(ad.get("created_at") or "") or None,
            external_id=ad_id or None,
        )


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(float(str(val).replace(" ", "").replace("\u202f", "").replace("€", "")))
    except (ValueError, TypeError):
        return None


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(str(val).replace(",", ".").replace(" ", "").replace("\u202f", ""))
    except (ValueError, TypeError):
        return None
