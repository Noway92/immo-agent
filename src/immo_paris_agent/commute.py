from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .config import AppConfig, CommuteDestination
from .models import AnalyzedListing, CommuteInfo, Listing

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo

    _PARIS_TZ = ZoneInfo("Europe/Paris")
except Exception:
    _PARIS_TZ = timezone(timedelta(hours=1))

GOOGLE_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
IDFM_JOURNEYS_URL = "https://prim.iledefrance-mobilites.fr/marketplace/v2/navitia/journeys"
BAN_GEOCODE_URL = "https://api-adresse.data.gouv.fr/search/"

_URL_ARR_RE = re.compile(r"paris-(?:(\d{1,2})(?:er|e|eme|ème)|750(\d{2}))", re.IGNORECASE)
_URL_ZIP_RE = re.compile(r"/[a-z0-9-]+-(\d{5})(?:/|$)", re.IGNORECASE)


@dataclass(slots=True)
class CommuteEvaluation:
    commutes: list[CommuteInfo] = field(default_factory=list)
    rejected: bool = False
    reject_reason: str | None = None
    needs_check: list[str] = field(default_factory=list)
    limit_warnings: list[str] = field(default_factory=list)


# « Paris », « Paris 15e » : une ville ou un arrondissement, pas un quartier
_CITY_ONLY_RE = re.compile(
    r"^\s*(?:paris\b)?[\s,(-]*"
    r"(?:(?:75\d{3}|(?:\d{1,2}|[ivx]+)(?:\s*(?:er|e|ème|eme))?)(?:\s*arrondissement|\s*arr\.?)?)?[\s)]*$",
    re.IGNORECASE,
)


def next_weekday_morning(hour: int = 10, minute: int = 0, now: datetime | None = None) -> datetime:
    """Retourne le prochain jour ouvré à HH:MM heure de Paris (évite les horaires de nuit)."""
    ref = (now or datetime.now(_PARIS_TZ)).astimezone(_PARIS_TZ)
    candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= ref:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:  # 5=samedi, 6=dimanche
        candidate += timedelta(days=1)
    return candidate


def extract_location_from_url(url: str) -> tuple[str | None, str | None]:
    """Tente de déduire (zipcode, city) depuis une URL d'annonce (ex. SeLoger)."""
    if not url:
        return None, None
    m_arr = _URL_ARR_RE.search(url)
    if m_arr:
        num = int(m_arr.group(1) or m_arr.group(2))
        if 1 <= num <= 20:
            return f"750{num:02d}", f"Paris {num}e"
    m_zip = _URL_ZIP_RE.search(url)
    if m_zip:
        z = m_zip.group(1)
        if z != "75000":
            return z, ("Paris" if z.startswith("75") else None)
    return None, None


def build_origin_query(item: AnalyzedListing | Listing) -> str | None:
    parts: list[str] = []
    neighborhood = getattr(item, "neighborhood", None)
    city = getattr(item, "city", None)
    zipcode = getattr(item, "zipcode", None)
    url = getattr(item, "url", "")

    if not zipcode:
        url_zip, url_city = extract_location_from_url(url)
        zipcode = url_zip
        if not city and url_city:
            city = url_city

    if neighborhood:
        parts.append(neighborhood.strip())
    if zipcode:
        z = zipcode.strip()
        if z != "75000":
            parts.append(z)
    if city and all(city.strip().lower() not in p.lower() for p in parts):
        parts.append(city.strip())

    if not parts:
        return None
    joined = ", ".join(parts)
    if "paris" not in joined.lower() and (zipcode or "").startswith("75"):
        joined = f"{joined} Paris"
    return f"{joined}, France"


def item_coords(item: AnalyzedListing | Listing) -> tuple[float, float] | None:
    lat, lon = getattr(item, "lat", None), getattr(item, "lon", None)
    return (lat, lon) if lat is not None and lon is not None else None


def location_precision(item: AnalyzedListing | Listing) -> str:
    """'precise' (coordonnées ou quartier), 'imprecise' (code postal seul) ou 'none'."""
    if item_coords(item):
        return "precise"
    neighborhood = (getattr(item, "neighborhood", None) or "").strip()
    if neighborhood and not _CITY_ONLY_RE.match(neighborhood):
        return "precise"
    zipcode = (getattr(item, "zipcode", None) or "").strip() or extract_location_from_url(item.url)[0]
    return "imprecise" if zipcode and zipcode != "75000" else "none"


def commute_status(info: CommuteInfo, cfg: AppConfig) -> str:
    """'OK', 'LIMITE', 'ESTIME' (au-delà du maximum mais position floue) ou 'TROP_LOIN'."""
    limit, reject = cfg.commute.thresholds(info.destination_name)
    if info.duration_minutes > reject:
        return "ESTIME" if info.estimated else "TROP_LOIN"
    return "LIMITE" if info.duration_minutes > limit else "OK"


def parse_google_routes_response(
    data: dict[str, Any], destination_name: str, limit_minutes: int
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
        within_limit=minutes <= limit_minutes,
        provider="google",
    )


def parse_idfm_journeys_response(
    data: dict[str, Any], destination_name: str, limit_minutes: int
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
        within_limit=minutes <= limit_minutes,
        provider="idfm",
    )


class CommuteCalculator:
    """Calcule les temps de trajet en transports en commun via Google Routes API ou IDFM PRIM."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._origin_cache: dict[str, list[CommuteInfo]] = {}
        self._dest_coords_cache: dict[str, tuple[float, float]] = {}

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
        if self.cfg.secrets.google_maps_api_key:
            return "google"
        if self.cfg.secrets.idfm_api_key:
            return "idfm"
        return None

    def compute_for_origin(
        self, origin_query: str, coords: tuple[float, float] | None = None
    ) -> list[CommuteInfo]:
        provider = self.active_provider()
        if not provider:
            return []

        cache_key = f"{provider}|{origin_query.strip().lower()}|{coords or ''}"
        if cache_key in self._origin_cache:
            return list(self._origin_cache[cache_key])

        departure = next_weekday_morning(
            self.cfg.commute.departure_hour,
            self.cfg.commute.departure_minute,
        )
        results: list[CommuteInfo] = []
        with httpx.Client(timeout=15.0) as client:
            if provider == "google":
                for dest in self.cfg.commute.destinations:
                    info = self._query_google(client, origin_query, dest, departure, coords)
                    if info:
                        results.append(info)
            elif provider == "idfm":
                origin_coords = coords or self._geocode_ban(client, origin_query)
                if not origin_coords:
                    logger.warning("Géocodage BAN sans résultat pour '%s'", origin_query)
                    return []
                for dest in self.cfg.commute.destinations:
                    info = self._query_idfm(client, origin_coords, dest, departure)
                    if info:
                        results.append(info)

        if len(results) == len(self.cfg.commute.destinations):
            self._origin_cache[cache_key] = list(results)
        return results

    def evaluate_item(self, item: Listing | AnalyzedListing) -> CommuteEvaluation:
        """Évalue le trajet selon les seuils de chaque destination.

        > rejet = annonce écartée ; limite..rejet = « trajet limite » ; échec de calcul = à vérifier.
        Avec le seul code postal, le rejet n'intervient qu'au-delà de rejet + marge.
        """
        if not self.cfg.commute.enabled or not self.cfg.commute.destinations:
            return CommuteEvaluation()

        provider = self.active_provider()
        if not provider:
            return CommuteEvaluation(needs_check=["trajet non calculé (aucune clé IDFM/Google)"])

        precision = location_precision(item)
        coords = item_coords(item)
        origin = build_origin_query(item) or (f"{coords[0]},{coords[1]}" if coords else None)
        if not origin or precision == "none":
            return CommuteEvaluation(needs_check=["trajet non calculé (localisation inconnue)"])

        try:
            commutes = self.compute_for_origin(origin, coords)
        except Exception as exc:
            logger.warning("Erreur de calcul des trajets pour '%s' : %s", origin, exc)
            return CommuteEvaluation(needs_check=["trajet non calculé (erreur API)"])

        if not commutes:
            return CommuteEvaluation(needs_check=["trajet non calculé (réponse vide)"])

        imprecise = precision == "imprecise"
        margin = self.cfg.commute.imprecise_margin_minutes if imprecise else 0
        commutes = [replace(c, estimated=imprecise) for c in commutes]
        thresholds = {c.destination_name: self.cfg.commute.thresholds(c.destination_name) for c in commutes}

        too_far = [c for c in commutes if c.duration_minutes > thresholds[c.destination_name][1] + margin]
        if too_far:
            worst = max(too_far, key=lambda c: c.duration_minutes - thresholds[c.destination_name][1])
            reject_min = thresholds[worst.destination_name][1]
            return CommuteEvaluation(
                commutes=commutes,
                rejected=True,
                reject_reason=f"trajet_trop_long ({worst.destination_name}: {worst.duration_minutes} min > {reject_min} min)",
            )

        limit_warnings: list[str] = []
        for c in commutes:
            limit_min, reject_min = thresholds[c.destination_name]
            status = commute_status(c, self.cfg)
            if status == "LIMITE":
                limit_warnings.append(
                    f"trajet limite vers {c.destination_name} ({c.duration_minutes} min, seuil {limit_min}-{reject_min} min)"
                )
            elif status == "ESTIME":
                limit_warnings.append(
                    f"trajet vers {c.destination_name} peut-être trop long ({c.duration_minutes} min estimées, max {reject_min})"
                )
        needs_check = list(limit_warnings)
        if imprecise:
            needs_check.append("trajets estimés depuis le code postal seul")
        if len(commutes) < len(self.cfg.commute.destinations):
            needs_check.append("trajet partiellement calculé")
        return CommuteEvaluation(
            commutes=commutes,
            rejected=False,
            needs_check=needs_check,
            limit_warnings=limit_warnings,
        )

    def enrich_listing(self, listing: AnalyzedListing) -> CommuteEvaluation:
        ev = self.evaluate_item(listing)
        if ev.commutes:
            listing.commutes = ev.commutes
        for warn in ev.limit_warnings:
            if warn not in listing.red_flags:
                listing.red_flags.append(warn)
        for chk in ev.needs_check:
            if chk not in listing.needs_check:
                listing.needs_check.append(chk)
        return ev

    def _query_google(
        self,
        client: httpx.Client,
        origin_query: str,
        dest: CommuteDestination,
        departure: datetime,
        coords: tuple[float, float] | None = None,
    ) -> CommuteInfo | None:
        dest_obj: dict[str, Any]
        if dest.lat is not None and dest.lon is not None:
            dest_obj = {"location": {"latLng": {"latitude": dest.lat, "longitude": dest.lon}}}
        else:
            dest_obj = {"address": dest.address}

        body = {
            "origin": (
                {"location": {"latLng": {"latitude": coords[0], "longitude": coords[1]}}}
                if coords
                else {"address": origin_query}
            ),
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
        return parse_google_routes_response(resp.json(), dest.name, self.cfg.commute.thresholds(dest.name)[0])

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

    def _resolve_dest_coords(self, client: httpx.Client, dest: CommuteDestination) -> tuple[float, float] | None:
        if dest.lat is not None and dest.lon is not None:
            return dest.lat, dest.lon
        key = dest.address.strip().lower()
        if key in self._dest_coords_cache:
            return self._dest_coords_cache[key]
        coords = self._geocode_ban(client, dest.address)
        if coords:
            self._dest_coords_cache[key] = coords
        return coords

    def _query_idfm(
        self,
        client: httpx.Client,
        origin_coords: tuple[float, float],
        dest: CommuteDestination,
        departure: datetime,
    ) -> CommuteInfo | None:
        dest_coords = self._resolve_dest_coords(client, dest)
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
        return parse_idfm_journeys_response(resp.json(), dest.name, self.cfg.commute.thresholds(dest.name)[0])
