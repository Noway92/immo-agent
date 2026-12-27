"""Critères de la coloc à trois : règles dures, trajets par personne, équipements."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from immo_paris_agent.analyzer import ListingAnalyzer, apply_equipment_score
from immo_paris_agent.commute import CommuteCalculator
from immo_paris_agent.config import (
    AIConfig,
    AppConfig,
    CommuteConfig,
    CommuteDestination,
    SearchConfig,
    SecretsConfig,
)
from immo_paris_agent.discord import build_discord_payload
from immo_paris_agent.models import CommuteInfo, Listing, RawEmail
from immo_paris_agent.pipeline import AgentPipeline, CycleReport
from immo_paris_agent.rules import evaluate_hard_rules
from immo_paris_agent.sources.jinka_api import parse_jinka_ad
from immo_paris_agent.sources.leboncoin_api import parse_lbc_ad

SEARCH = SearchConfig(
    budget_min=1800,
    budget_max=3300,
    budget_tolerance_pct=0,
    surface_min=60,
    min_rooms=4,
    max_rooms=7,
    min_bedrooms=3,
    max_bedrooms=4,
)


def _verdict(price=2500, surface=75.0, rooms=4, bedrooms=3, zipcode="75015"):
    return evaluate_hard_rules(
        price=price, surface=surface, rooms=rooms, bedrooms=bedrooms, zipcode=zipcode, cfg=SEARCH
    )


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"price": 1800}, {"price": 3300}, {"rooms": 7, "bedrooms": 4}, {"surface": 60.0}],
)
def test_rules_accept_bounds(kwargs):
    assert _verdict(**kwargs).accepted


@pytest.mark.parametrize(
    "kwargs",
    [
        {"price": 1799},
        {"price": 3301},
        {"rooms": 3, "bedrooms": 3},
        {"rooms": 3, "bedrooms": None},
        {"rooms": 8},
        {"bedrooms": 2},
        {"rooms": 6, "bedrooms": 5},
        {"surface": 59.0},
        {"zipcode": "92120"},
    ],
)
def test_rules_reject_outside_bounds(kwargs):
    assert not _verdict(**kwargs).accepted


@pytest.mark.parametrize("kwargs", [{"bedrooms": None}, {"bedrooms": 0}, {"rooms": 0, "bedrooms": 0}])
def test_rules_unknown_counts_are_checked_not_rejected(kwargs):
    verdict = _verdict(**kwargs)
    assert verdict.accepted and any("chambres" in x for x in verdict.needs_check)


def _commute_cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        base_dir=tmp_path,
        search=SEARCH,
        commute=CommuteConfig(
            provider="idfm",
            destinations=[
                CommuteDestination("A", "a", 48.0, 2.0, 75, 75),
                CommuteDestination("B", "b", 48.1, 2.1, 40, 45),
                CommuteDestination("C", "c", 48.2, 2.2, 60, 65),
            ],
        ),
        secrets=SecretsConfig(idfm_api_key="tok"),
    )


def _evaluate(tmp_path: Path, minutes: dict[str, int], **listing):
    calc = CommuteCalculator(_commute_cfg(tmp_path))
    calc.compute_for_origin = MagicMock(
        return_value=[CommuteInfo(name, m, [], True, "idfm") for name, m in minutes.items()]
    )
    fields = {"site": "jinka", "url": "https://j/1", "title": "T4", "zipcode": "75015", **listing}
    return calc, calc.evaluate_item(Listing(**fields))


BASE = {"A": 70, "B": 30, "C": 50}


@pytest.mark.parametrize(
    ("name", "minutes", "rejected", "limit"),
    [
        ("B", 40, False, False),
        ("B", 43, False, True),
        ("B", 46, True, False),
        ("A", 75, False, False),
        ("A", 76, True, False),
        ("C", 63, False, True),
        ("C", 66, True, False),
    ],
)
def test_commute_thresholds_per_person(tmp_path: Path, name, minutes, rejected, limit):
    _, ev = _evaluate(tmp_path, {**BASE, name: minutes}, neighborhood="Necker")
    assert ev.rejected is rejected
    assert any(name in w for w in ev.limit_warnings) is limit


def test_zipcode_only_gets_margin_and_estimated_status(tmp_path: Path):
    calc, ev = _evaluate(tmp_path, {**BASE, "A": 80})
    assert not ev.rejected
    assert any("peut-être trop long" in w for w in ev.limit_warnings)
    assert all(c.estimated for c in ev.commutes)

    analyzer = ListingAnalyzer(AppConfig(base_dir=tmp_path, ai=AIConfig(backend="none")))
    card = analyzer.analyze_listing(Listing(site="jinka", url="https://j/1", title="T4"))
    card.commutes = ev.commutes
    text = json.dumps(build_discord_payload(card, calc.cfg), ensure_ascii=False)
    assert "ESTIMÉ, à vérifier" in text and "TROP LOIN" not in text

    assert _evaluate(tmp_path, {**BASE, "A": 86})[1].rejected


def test_city_name_is_not_a_neighborhood_and_coords_are_precise(tmp_path: Path):
    assert _evaluate(tmp_path, {**BASE, "A": 76}, neighborhood="Paris 15e")[1].rejected is False
    calc, ev = _evaluate(tmp_path, {**BASE, "A": 76}, lat=48.84, lon=2.3)
    assert ev.rejected
    assert calc.compute_for_origin.call_args.args[1] == (48.84, 2.3)


def test_no_zipcode_nor_neighborhood_is_not_computed(tmp_path: Path):
    calc, ev = _evaluate(tmp_path, BASE, zipcode=None, city="Paris")
    assert not ev.rejected and any("localisation inconnue" in x for x in ev.needs_check)
    calc.compute_for_origin.assert_not_called()


def test_jinka_and_leboncoin_keep_only_reliable_coordinates():
    ad = {"id": 1, "uuid": "u", "rent": 2500, "lat": 48.84, "lng": 2.3}
    listing, _ = parse_jinka_ad(ad)
    assert (listing.lat, listing.lon) == (48.84, 2.3)
    listing, _ = parse_jinka_ad({**ad, "estimated_zone": {"kind": "quartier"}})
    assert listing.lat is None

    def lbc(source, is_shape):
        loc = SimpleNamespace(zipcode="75015", city="Paris", lat=48.84, lng=2.3, source=source, is_shape=is_shape)
        return parse_lbc_ad(SimpleNamespace(url="https://l/1", id=1, location=loc, attributes={}))

    assert lbc("address", False).lat == 48.84
    assert lbc("city", False).lat is None and lbc("address", True).lat is None


@pytest.mark.parametrize(
    ("score", "equipments", "expected"),
    [
        (5, {}, 5),
        (5, {"washing_machine": "oui"}, 7),
        (5, {"washing_machine": "branchement"}, 5),
        (5, {"dishwasher": "oui", "separate_wc": "oui"}, 7),
        (5, dict.fromkeys(["washing_machine", "dishwasher", "full_kitchen", "separate_wc"], "oui"), 8),
        (9, {"washing_machine": "oui"}, 10),
        (9, {"washing_machine": "non", "dishwasher": "oui"}, 2),
    ],
)
def test_equipment_score(score, equipments, expected):
    assert apply_equipment_score(score, equipments) == expected


@pytest.mark.parametrize(("washer", "expected"), [("non", 2), ("oui", 9)])
def test_equipment_score_applies_to_both_ai_paths(tmp_path: Path, washer, expected):
    analyzer = ListingAnalyzer(AppConfig(base_dir=tmp_path, ai=AIConfig(backend="openai")))
    scored = {"index": 0, "title": "T4", "url": "https://x/1", "score": 7, "equipments": {"washing_machine": washer}}

    analyzer._call_llm = MagicMock(return_value=json.dumps({"results": [scored]}))
    structured = analyzer.analyze_listing(Listing(site="jinka", url="https://x/1", title="T4"))

    analyzer._call_llm = MagicMock(return_value=json.dumps({"listings": [scored]}))
    mail = RawEmail("1", "<1>", "a@gensdeconfiance.com", "T4", "", "gensdeconfiance", "texte")
    from_email = analyzer.analyze_email(mail)[0]

    assert structured.score == from_email.score == expected
    assert structured.equipments["washing_machine"] == washer
    assert structured.equipments["dishwasher"] == "inconnu"


def test_prompt_carries_the_three_person_criteria(tmp_path: Path):
    analyzer = ListingAnalyzer(_commute_cfg(tmp_path))
    analyzer._call_llm = MagicMock(return_value='{"results": []}')
    analyzer.analyze_listing(Listing(site="jinka", url="https://x/1", title="T4"))
    prompt = analyzer._call_llm.call_args.args[0]
    for expected in ("BARÈME", "Colocataires : 3", "au moins 3, au plus 4", "maximum 45 min", "washing_machine"):
        assert expected in prompt


@pytest.mark.parametrize(
    "text",
    [
        "PAS DE COLOCATION POSSIBLE",
        "La colocation n'est pas acceptée pour ce bien.",
        "Colocation refusée",
        "Colocations non autorisées",
        "Le propriétaire n’accepte pas la colocation",
        "Colocation : non",
        "Aucune colocation",
        "Colocations s'abstenir",
        "Ne convient pas à la colocation",
        "Le bailleur refuse la colocation",
        "La colocation n'est malheureusement pas acceptée",
        "Colocation non envisageable",
    ],
)
def test_written_colocation_refusal_is_rejected(text):
    verdict = evaluate_hard_rules(
        price=2500, surface=75.0, rooms=4, bedrooms=3, zipcode="75015", cfg=SEARCH, text=text
    )
    assert verdict.reject_reason == "colocation_refusee"


@pytest.mark.parametrize(
    "text",
    [
        "Colocation possible",
        "Idéal famille ou colocation",
        "Pas de frais, colocation acceptée",
        "Colocation non meublée",
        "Pas de colocation à la chambre, bail unique",
        "Aucune colocation à la chambre : un seul bail",
        "Colocation : non meublé possible",
        "Colocation : non-fumeurs de préférence",
        "Pas de colocation de plus de 3 personnes",
        "Le bailleur refuse la colocation à la chambre",
        "Nous n'acceptons pas la colocation à la chambre",
    ],
)
def test_colocation_welcome_is_kept(text):
    assert evaluate_hard_rules(
        price=2500, surface=75.0, rooms=4, bedrooms=3, zipcode="75015", cfg=SEARCH, text=text
    ).accepted


def test_colocation_refusal_seen_by_ai_is_never_posted(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, search=SEARCH, ai=AIConfig(backend="openai"), commute=CommuteConfig(enabled=False))
    pipeline = AgentPipeline(cfg)
    pipeline.analyzer._call_llm = MagicMock(
        return_value=json.dumps({"results": [{"index": 0, "score": 8, "colocation_ok": "non"}]})
    )
    pipeline.discord.send_listing = MagicMock(return_value=None)
    listing = Listing(site="jinka", site_id="1", url="https://j/1", title="T4", price=2500, zipcode="75015")
    pipeline.process_structured_listings([listing], CycleReport())
    assert pipeline.discord.send_listing.call_args.args[0].score == 2


def test_pipeline_rejects_written_refusal_and_treats_zero_as_unknown(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, search=SEARCH, ai=AIConfig(backend="none"), commute=CommuteConfig(enabled=False))
    pipeline = AgentPipeline(cfg)
    sent = []
    pipeline.discord.send_listing = MagicMock(side_effect=lambda x: (sent.append(x), "primary")[1])
    base = {"site": "jinka", "price": 2500, "zipcode": "75015", "title": "T4"}
    report = CycleReport()
    pipeline.process_structured_listings(
        [
            Listing(site_id="1", url="https://j/1", description="PAS DE COLOCATION", **base),
            Listing(site_id="2", url="https://j/2", surface=0.0, rooms=0, bedrooms=0, **base),
        ],
        report,
    )
    assert report.listings_rejected == 1
    assert [(x.site_id, x.surface, x.rooms, x.bedrooms) for x in sent] == [("2", None, None, None)]


@pytest.mark.parametrize("label", ["15e", "15ème arrondissement", "75015", "Paris XVe", "Paris - 15e", "Paris 15e (75015)", "75015 Paris", "15ème arrondissement de Paris"])
def test_arrondissement_alone_is_not_a_neighborhood(tmp_path: Path, label):
    assert not _evaluate(tmp_path, {**BASE, "A": 80}, neighborhood=label)[1].rejected
