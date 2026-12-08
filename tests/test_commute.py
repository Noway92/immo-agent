from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from immo_paris_agent.commute import (
    CommuteCalculator,
    build_origin_query,
    next_weekday_morning,
    parse_google_routes_response,
    parse_idfm_journeys_response,
)
from immo_paris_agent.config import AppConfig, CommuteConfig, CommuteDestination, SecretsConfig
from immo_paris_agent.discord import build_discord_payload
from immo_paris_agent.models import AnalyzedListing, CommuteInfo


def test_next_weekday_morning_skips_weekend():
    # Samedi 5 déc 2026 à 14h UTC -> doit viser lundi 7 déc 2026 à 08h30
    sat = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
    nxt = next_weekday_morning(8, 30, now=sat)
    assert nxt.weekday() == 0  # Lundi
    assert nxt.hour == 8 and nxt.minute == 30


def test_build_origin_query():
    listing = AnalyzedListing(
        source="seloger",
        title="T3 Pernety",
        url="https://www.seloger.com/1",
        neighborhood="Pernety",
        zipcode="75014",
    )
    assert build_origin_query(listing) == "Pernety, 75014 Paris, France"


def test_parse_google_routes_response():
    payload = {
        "routes": [
            {
                "duration": "2220s",
                "legs": [
                    {
                        "steps": [
                            {"transitDetails": {"transitLine": {"nameShort": "13"}}},
                            {"transitDetails": {"transitLine": {"nameShort": "T6"}}},
                        ]
                    }
                ],
            }
        ]
    }
    info = parse_google_routes_response(payload, "Technopôle Bouygues", limit_minutes=60)
    assert info is not None
    assert info.duration_minutes == 37
    assert info.lines == ["13", "T6"]
    assert info.within_limit is True


def test_parse_idfm_journeys_response():
    payload = {
        "journeys": [
            {
                "duration": 3900,
                "sections": [
                    {
                        "type": "public_transport",
                        "display_informations": {"commercial_mode": "RER", "code": "B"},
                    }
                ],
            },
            {
                "duration": 1800,
                "sections": [
                    {
                        "type": "public_transport",
                        "display_informations": {"commercial_mode": "Métro", "code": "4"},
                    }
                ],
            },
        ]
    }
    info = parse_idfm_journeys_response(payload, "Jardin du Luxembourg", limit_minutes=60)
    assert info is not None
    assert info.duration_minutes == 30
    assert info.lines == ["Métro 4"]
    assert info.within_limit is True


def test_commute_penalizes_over_max_and_renders_in_discord(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        commute=CommuteConfig(
            enabled=True,
            provider="google",
            limit_minutes=60,
            reject_minutes=70,
            destinations=[
                CommuteDestination(name="Jardin du Luxembourg", address="Jardin du Luxembourg, 75006 Paris"),
                CommuteDestination(name="Technopôle Bouygues", address="13 Avenue du Maréchal Juin, 92360 Meudon"),
            ],
        ),
        secrets=SecretsConfig(google_maps_api_key="fake-key"),
    )
    calc = CommuteCalculator(cfg)
    calc.compute_for_origin = MagicMock(
        return_value=[
            CommuteInfo("Jardin du Luxembourg", 25, ["4"], True, "google"),
            CommuteInfo("Technopôle Bouygues", 65, ["4", "13", "T6"], False, "google"),
        ]
    )
    listing = AnalyzedListing(
        source="seloger",
        title="T3 Nord",
        url="https://www.seloger.com/2",
        neighborhood="Barbès",
        zipcode="75018",
        score=8,
    )
    ev = calc.enrich_listing(listing)
    assert ev.rejected is False
    assert any("trajet limite" in rf for rf in listing.red_flags)

    embed = build_discord_payload(listing, cfg)["embeds"][0]
    commute_fields = [f for f in embed["fields"] if "Temps de trajet" in f["name"]]
    assert len(commute_fields) == 1
    assert "25 min" in commute_fields[0]["value"]
    assert "TRAJET LIMITE" in commute_fields[0]["value"]
