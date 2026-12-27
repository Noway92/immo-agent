from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from ..config import JinkaSourceConfig, SecretsConfig
from ..models import Listing, SourceBatch, SourceEvent
from ..storage import Storage

logger = logging.getLogger(__name__)

_MIN_FLOOR_SECONDS = 300
_AUTH_EXPIRED_COOLDOWN_SECONDS = 1800
_CATCHUP_OUTAGE_HOURS = 6.0
_CATCHUP_PAGES = 3

_AUTH_EXPIRED_HELP = (
    "Jeton Jinka expiré ou refusé (HTTP {status}). "
    "Pour le renouveler : ouvre jinka.fr connecté -> F12 -> Application -> Cookies -> "
    "https://www.jinka.fr -> copie la valeur de LA_API_TOKEN dans JINKA_ACCESS_TOKEN (.env)."
)


def normalize_jinka_token(raw: str) -> str:
    tok = (raw or "").strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    return tok


def validate_jinka_base_url(base_url: str) -> str:
    """Exige HTTPS et un domaine jinka.fr pour ne jamais envoyer le jeton vers un hôte tiers."""
    url = (base_url or "").strip().rstrip("/")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not (host == "jinka.fr" or host.endswith(".jinka.fr")):
        raise ValueError(
            f"api_base_url Jinka refusée (HTTPS sur *.jinka.fr requis) : {parsed.scheme}://{host}"
        )
    return url


def _mask_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in {"true", "1", "yes"}
    return False


def _is_expired_or_deleted(ad: dict[str, Any]) -> bool:
    if ad.get("expired_at"):
        return True
    if ad.get("deleted_at") or ad.get("deletedAt"):
        return True
    if _is_truthy_flag(ad.get("deleted")):
        return True
    return False


def parse_jinka_ad(ad: dict[str, Any]) -> tuple[Listing | None, str | None]:
    """Convertit une annonce brute Jinka en `Listing`. Retourne `(listing, skip_reason)`."""
    if _is_expired_or_deleted(ad):
        return None, "expired_or_deleted"

    ad_id = str(ad.get("id") or "").strip()
    ad_uuid = str(ad.get("uuid") or "").strip()
    webview_link = str(ad.get("webview_link") or "").strip()
    if webview_link.startswith(("http://", "https://")):
        url = webview_link
    elif ad_uuid:
        # URL canonique officielle Jinka (vérifiée en live : /ad/{id} -> 308 /ad/{uuid})
        url = f"https://www.jinka.fr/ad/{ad_uuid}"
    else:
        logger.warning("Annonce Jinka %s abandonnée : ni webview_link ni uuid présent.", ad_id or "?")
        return None, "missing_webview_link"

    price = ad.get("rent") if ad.get("rent") is not None else ad.get("price")
    surface = ad.get("area") if ad.get("area") is not None else ad.get("surface")
    rooms = ad.get("room") if ad.get("room") is not None else ad.get("rooms")
    bedrooms = ad.get("bedroom") if ad.get("bedroom") is not None else ad.get("bedrooms")
    zipcode = str(ad.get("postal_code") or ad.get("zipcode") or "").strip() or None
    city = str(ad.get("city") or "").strip() or None
    neighborhood = str(ad.get("quartier_name") or ad.get("quartier") or "").strip() or None
    source_label = str(ad.get("source_label") or ad.get("source") or "").strip() or None
    prop_type = str(ad.get("type") or "Appartement").strip()
    default_title_parts = [prop_type]
    r_int = _safe_int(rooms)
    s_flt = _safe_float(surface)
    if r_int:
        default_title_parts.append(f"{r_int}p")
    if s_flt:
        default_title_parts.append(f"{int(s_flt) if s_flt.is_integer() else s_flt}m²")
    if city:
        default_title_parts.append(city)
    title = str(ad.get("title") or " - ".join(default_title_parts)).strip()
    description = str(ad.get("description") or "").strip()

    # Une position « estimated_zone » est un centre de quartier déduit : pas assez fiable
    lat, lon = _safe_float(ad.get("lat")), _safe_float(ad.get("lng"))
    if ad.get("estimated_zone") or lat is None or lon is None:
        lat = lon = None

    return (
        Listing(
            site="jinka",
            site_id=ad_id or None,
            source_label=source_label,
            url=url,
            title=title,
            description=description or f"Source d'origine : {source_label or 'Jinka'}. {title}",
            price=_safe_int(price),
            surface=s_flt,
            rooms=r_int,
            bedrooms=_safe_int(bedrooms),
            zipcode=zipcode,
            city=city,
            neighborhood=neighborhood,
            furnished=ad.get("furnished") if isinstance(ad.get("furnished"), bool) else None,
            published_at=str(ad.get("created_at") or "").strip() or None,
            lat=lat,
            lon=lon,
        ),
        None,
    )


class JinkaAPISource:
    """Adaptateur API privée Jinka avec validation d'hôte, masquage du jeton et gestion 401/403."""

    name = "jinka"

    def __init__(
        self,
        cfg: JinkaSourceConfig,
        secrets: SecretsConfig,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.cfg = cfg
        self.secrets = secrets
        self._injected_client = http_client
        self.last_raw_sample_keys: list[str] = []

    def fetch(self, storage: Storage, *, include_seen: bool = False) -> SourceBatch:
        self.last_raw_sample_keys = []
        if not self.cfg.enabled:
            return SourceBatch()

        token = normalize_jinka_token(self.secrets.jinka_access_token)
        if not token:
            msg = "sources.jinka_api.enabled = true mais JINKA_ACCESS_TOKEN est vide dans .env."
            logger.warning(msg)
            return SourceBatch(events=[SourceEvent(source=self.name, kind="auth_expired", message=msg)])

        try:
            base = validate_jinka_base_url(self.cfg.api_base_url)
        except ValueError as exc:
            logger.error("%s", exc)
            return SourceBatch(events=[SourceEvent(source=self.name, kind="error", message=str(exc))])

        min_interval = max(_MIN_FLOOR_SECONDS, self.cfg.min_interval_seconds)
        ready, reason = storage.is_source_ready(self.name, min_interval)
        if not ready:
            logger.info("Jinka ignoré pour ce cycle (%s).", reason)
            return SourceBatch()

        hours_down = storage.hours_since_last_success(self.name)
        max_pages = _CATCHUP_PAGES if (hours_down is not None and hours_down > _CATCHUP_OUTAGE_HOURS) else 1

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Origin": "https://www.jinka.fr",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }

        listings: list[Listing] = []
        seen_batch_ids: set[str] = set()
        events: list[SourceEvent] = []
        missing_link_count = 0

        def _run_with_client(client: httpx.Client) -> None:
            nonlocal missing_link_count
            alerts_resp = client.get(f"{base}/alert", headers=headers)
            if alerts_resp.status_code in (401, 403):
                msg = _AUTH_EXPIRED_HELP.format(status=alerts_resp.status_code)
                logger.error("%s", msg)
                events.append(
                    SourceEvent(
                        source=self.name,
                        kind="auth_expired",
                        message=msg,
                        cooldown_seconds=_AUTH_EXPIRED_COOLDOWN_SECONDS,
                    )
                )
                return
            if alerts_resp.status_code >= 400:
                msg = _mask_secret(f"Jinka /alert HTTP {alerts_resp.status_code}", token)
                logger.warning("%s", msg)
                events.append(SourceEvent(source=self.name, kind="error", message=msg))
                return

            alerts_payload = alerts_resp.json()
            if isinstance(alerts_payload, list):
                alerts = alerts_payload
            elif isinstance(alerts_payload, dict):
                alerts = alerts_payload.get("alerts") or []
            else:
                alerts = []
            for alert in alerts:
                if not isinstance(alert, dict):
                    continue
                alert_id = str(alert.get("id") or alert.get("token") or "").strip()
                if not alert_id:
                    continue

                for page in range(1, max_pages + 1):
                    if page > 1:
                        time.sleep(0.25)
                    dash_resp = client.get(
                        f"{base}/alert/{alert_id}/dashboard",
                        headers=headers,
                        params={"filter": "all", "page": str(page)},
                    )
                    if dash_resp.status_code in (401, 403):
                        msg = _AUTH_EXPIRED_HELP.format(status=dash_resp.status_code)
                        logger.error("%s", msg)
                        events.append(
                            SourceEvent(
                                source=self.name,
                                kind="auth_expired",
                                message=msg,
                                cooldown_seconds=_AUTH_EXPIRED_COOLDOWN_SECONDS,
                            )
                        )
                        return
                    if dash_resp.status_code >= 400:
                        msg = _mask_secret(
                            f"Jinka dashboard {alert_id} page {page} HTTP {dash_resp.status_code}",
                            token,
                        )
                        logger.warning("%s", msg)
                        events.append(SourceEvent(source=self.name, kind="error", message=msg))
                        break

                    dash = dash_resp.json()
                    if not isinstance(dash, dict):
                        events.append(SourceEvent(source=self.name, kind="error", message="Réponse Jinka dashboard invalide"))
                        break
                    ads = dash.get("ads") or dash.get("listings") or []
                    if not isinstance(ads, list) or not ads:
                        break
                    for ad in ads:
                        if not isinstance(ad, dict):
                            continue
                        if not self.last_raw_sample_keys:
                            self.last_raw_sample_keys = sorted(str(k) for k in ad.keys())
                        parsed, skip_reason = parse_jinka_ad(ad)
                        if skip_reason == "missing_webview_link":
                            missing_link_count += 1
                            continue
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

                    # Si pagination indique 1 seule page, inutile de demander page 2/3
                    pagination = dash.get("pagination") if isinstance(dash, dict) else None
                    if isinstance(pagination, dict):
                        nb_pages = _safe_int(pagination.get("nbPages") or pagination.get("nb_pages"))
                        if nb_pages is not None and page >= nb_pages:
                            break

        try:
            if self._injected_client is not None:
                _run_with_client(self._injected_client)
            else:
                with httpx.Client(timeout=20.0, follow_redirects=False) as client:
                    _run_with_client(client)
        except Exception as exc:
            safe_msg = _mask_secret(f"Erreur réseau Jinka : {exc}", token)
            logger.error("%s", safe_msg)
            events.append(SourceEvent(source=self.name, kind="error", message=safe_msg))

        if not events:
            events.append(
                SourceEvent(
                    source=self.name,
                    kind="ok",
                    items_count=len(listings),
                    counters={"jinka_missing_link": missing_link_count},
                )
            )
        return SourceBatch(listings=listings, events=events)


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(float(str(val).replace(" ", "").replace("\u202f", "").replace("\xa0", "").replace("€", "")))
    except (ValueError, TypeError):
        return None


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(str(val).replace(",", ".").replace(" ", "").replace("\u202f", "").replace("\xa0", ""))
    except (ValueError, TypeError):
        return None
