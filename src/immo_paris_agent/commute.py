from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .config import AppConfig, CommuteDestination
from .models import AnalyzedListing, CommuteInfo

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo

    _PARIS_TZ = ZoneInfo("Europe/Paris")
except Exception:
    # Fallback CET (+01:00) si tzdata n'est pas installé sous Windows
    _PARIS_TZ = timezone(timedelta(hours=1))

GOOGLE_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
IDFM_JOURNEYS_URL = "https://prim.iledefrance-mobilites.fr/marketplace/v2/navitia/journeys"
BAN_GEOCODE_URL = "https://api-adresse.data.gouv.fr/search/"


def next_weekday_morning(hour: int = 10, minute: int = 0, now: datetime | None = None) -> datetime:
    """Retourne le prochain jour ouvré à HH:MM heure de Paris (évite les horaires de nuit)."""
    ref = (now or datetime.now(_PARIS_TZ)).astimezone(_PARIS_TZ)
    candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= ref:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:  # 5=samedi, 6=dimanche
        candidate += timedelta(days=1)
    return candidate


def build_origin_query(listing: AnalyzedListing) -> str | None:
    parts: list[str] = []
    if listing.neighborhood:
        parts.append(listing.neighborhood.strip())
    if listing.zipcode:
        parts.append(listing.zipcode.strip())
    if not parts:
        return None
    joined = ", ".join(parts)
    if "paris" not in joined.lower() and (listing.zipcode or "").startswith("75"):
        joined = f"{joined} Paris"
    return f"{joined}, France"


def parse_google_routes_response(
    data: dict[str, Any], destination_name: str, max_minutes: int
) -> CommuteInfo | None:
    routes = data.get("routes") or []
    if not routes:
        return None
    route = routes[0]
    dur_str = str(route.get("duration") or "")
    if not dur_str.endswith("s"):
        return None
    try:
        seconds = int(float(dur_str[:-1]))
    except ValueError:
        return None
    minutes = max(1, round(seconds / 60))

    lines: list[str] = []
    for leg in route.get("legs") or []:
        for step in leg.get("steps") or []:
            td = step.get("transitDetails") or {}
            line = td.get("transitLine") or {}
            short_name = str(line.get("nameShort") or line.get("name") or "").strip()
            if short_name and short_name not in lines:
                lines.append(short_name)

    return CommuteInfo(
        destination_name=destination_name,
        duration_minutes=minutes,
        lines=lines[:4],
        within_limit=minutes <= max_minutes,
        provider="google",
    )


def parse_idfm_journeys_response(
    data: dict[str, Any], destination_name: str, max_minutes: int
) -> CommuteInfo | None:
    journeys = data.get("journeys") or []
    if not journeys:
        return None
    valid = [j for j in journeys if isinstance(j.get("duration"), (int, float)) and j["duration"] > 0]
    if not valid:
        return None
    best = min(valid, key=lambda j: j["duration"])
    seconds = best["duration"]
    minutes = max(1, round(seconds / 60))

    lines: list[str] = []
    for sec in best.get("sections") or []:
        if sec.get("type") != "public_transport":
            continue
        disp = sec.get("display_informations") or {}
        mode = str(disp.get("commercial_mode") or "").strip()
        code = str(disp.get("code") or disp.get("label") or "").strip()
        label = f"{mode} {code}".strip() if code else mode
        if label and label not in lines:
            lines.append(label)

    return CommuteInfo(
        destination_name=destination_name,
        duration_minutes=minutes,
        lines=lines[:4],
        within_limit=minutes <= max_minutes,
        provider="idfm",
    )


class CommuteCalculator:
    """Calcule les temps de trajet en transports en commun via Google Routes API ou IDFM PRIM."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    def active_provider(self) -> str | None:
        if not self.cfg.commute.enabled or not self.cfg.commute.destinations:
            return None
        pref = self.cfg.commute.provider.lower()
        if pref == "none":
            return None
        if pref == "google":
            return "google" if self.cfg.secrets.google_maps_api_key else None
        if pref == "idfm":
            return "idfm" if self.cfg.secrets.idfm_api_key else None
        # Mode "auto"
        if self.cfg.secrets.google_maps_api_key:
            return "google"
        if self.cfg.secrets.idfm_api_key:
            return "idfm"
        return None

    def compute_for_origin(self, origin_query: str) -> list[CommuteInfo]:
        provider = self.active_provider()
        if not provider:
            return []

        departure = next_weekday_morning(
            self.cfg.commute.departure_hour,
            self.cfg.commute.departure_minute,
        )
        results: list[CommuteInfo] = []
        with httpx.Client(timeout=15.0) as client:
            if provider == "google":
                for dest in self.cfg.commute.destinations:
                    info = self._query_google(client, origin_query, dest, departure)
                    if info:
                        results.append(info)
            elif provider == "idfm":
                origin_coords = self._geocode_ban(client, origin_query)
                if not origin_coords:
                    logger.warning("Géocodage BAN sans résultat pour '%s'", origin_query)
                    return []
                for dest in self.cfg.commute.destinations:
                    info = self._query_idfm(client, origin_coords, dest, departure)
                    if info:
                        results.append(info)
        return results

    def enrich_listing(self, listing: AnalyzedListing) -> None:
        origin = build_origin_query(listing)
        if not origin:
            return
        try:
            commutes = self.compute_for_origin(origin)
        except Exception as exc:
            logger.warning("Erreur de calcul des trajets pour '%s' : %s", origin, exc)
            return

        if not commutes:
            return
        listing.commutes = commutes
        over = [c for c in commutes if not c.within_limit]
        if over:
            for c in over:
                listing.red_flags.append(
                    f"Trajet > {self.cfg.commute.max_minutes} min vers {c.destination_name} ({c.duration_minutes} min)"
                )
            if self.cfg.commute.reject_over_max:
                listing.score = min(listing.score, 2)
            else:
                listing.score = max(0, listing.score - 3)

    def _query_google(
        self,
        client: httpx.Client,
        origin_query: str,
        dest: CommuteDestination,
        departure: datetime,
    ) -> CommuteInfo | None:
        dest_obj: dict[str, Any]
        if dest.lat is not None and dest.lon is not None:
            dest_obj = {"location": {"latLng": {"latitude": dest.lat, "longitude": dest.lon}}}
        else:
            dest_obj = {"address": dest.address}

        body = {
            "origin": {"address": origin_query},
            "destination": dest_obj,
            "travelMode": "TRANSIT",
            "departureTime": departure.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "languageCode": "fr-FR",
        }
        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": self.cfg.secrets.google_maps_api_key,
            "X-Goog-FieldMask": (
                "routes.duration,"
                "routes.legs.steps.transitDetails.transitLine.nameShort,"
                "routes.legs.steps.transitDetails.transitLine.name"
            ),
        }
        resp = client.post(GOOGLE_ROUTES_URL, headers=headers, json=body)
        if resp.status_code >= 400:
            logger.warning(
                "Google Routes API HTTP %s pour %s -> %s : %s",
                resp.status_code,
                origin_query,
                dest.name,
                resp.text[:200],
            )
            return None
        return parse_google_routes_response(resp.json(), dest.name, self.cfg.commute.max_minutes)

    def _geocode_ban(self, client: httpx.Client, query: str) -> tuple[float, float] | None:
        resp = client.get(BAN_GEOCODE_URL, params={"q": query, "limit": 1})
        if resp.status_code != 200:
            return None
        features = resp.json().get("features") or []
        if not features:
            return None
        coords = (features[0].get("geometry") or {}).get("coordinates")
        if isinstance(coords, list) and len(coords) >= 2:
            lon, lat = float(coords[0]), float(coords[1])
            return lat, lon
        return None

    def _query_idfm(
        self,
        client: httpx.Client,
        origin_coords: tuple[float, float],
        dest: CommuteDestination,
        departure: datetime,
    ) -> CommuteInfo | None:
        if dest.lat is not None and dest.lon is not None:
            dest_coords = (dest.lat, dest.lon)
        else:
            dest_coords = self._geocode_ban(client, dest.address)
            if not dest_coords:
                return None

        params = {
            "from": f"{origin_coords[1]:.6f};{origin_coords[0]:.6f}",
            "to": f"{dest_coords[1]:.6f};{dest_coords[0]:.6f}",
            "datetime": departure.strftime("%Y%m%dT%H%M%S"),
            "datetime_represents": "departure",
            "count": 3,
        }
        headers = {"apikey": self.cfg.secrets.idfm_api_key, "Accept": "application/json"}
        resp = client.get(IDFM_JOURNEYS_URL, headers=headers, params=params)
        if resp.status_code >= 400:
            logger.warning("IDFM PRIM API HTTP %s vers %s : %s", resp.status_code, dest.name, resp.text[:200])
            return None
        return parse_idfm_journeys_response(resp.json(), dest.name, self.cfg.commute.max_minutes)
