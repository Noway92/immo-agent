import json
from pathlib import Path
from unittest.mock import MagicMock

from immo_paris_agent.commute import CommuteCalculator
from immo_paris_agent.config import (
    AIConfig,
    AppConfig,
    ApplicantsConfig,
    CommuteConfig,
    CommuteDestination,
    PollingConfig,
    SearchConfig,
    SecretsConfig,
)
from immo_paris_agent.discord import build_discord_payload
from immo_paris_agent.models import AnalyzedListing, CommuteInfo, Listing, RawEmail
from immo_paris_agent.pipeline import AgentPipeline, CycleReport
from immo_paris_agent.rules import evaluate_hard_rules


def test_hard_rules_budget_rooms_and_paris_only():
    s = SearchConfig(budget_min=1500, budget_max=2500, min_bedrooms=2, paris_only=True)

    # Hors budget haut (> 2750) et bas (< 1350)
    assert not evaluate_hard_rules(price=2900, surface=60, rooms=3, bedrooms=2, zipcode="75014", cfg=s).accepted
    assert not evaluate_hard_rules(price=1200, surface=60, rooms=3, bedrooms=2, zipcode="75014", cfg=s).accepted
    # Dans la tolérance ±10 %
    assert evaluate_hard_rules(price=2700, surface=60, rooms=3, bedrooms=2, zipcode="75014", cfg=s).accepted
    assert evaluate_hard_rules(price=1400, surface=60, rooms=3, bedrooms=2, zipcode="75014", cfg=s).accepted

    # Chambres et pièces dérivés de min_bedrooms
    assert not evaluate_hard_rules(price=2000, surface=50, rooms=3, bedrooms=1, zipcode="75014", cfg=s).accepted
    assert not evaluate_hard_rules(price=2000, surface=50, rooms=2, bedrooms=None, zipcode="75014", cfg=s).accepted
    v_rooms = evaluate_hard_rules(price=2000, surface=50, rooms=3, bedrooms=None, zipcode="75014", cfg=s)
    assert v_rooms.accepted and any("chambres" in x for x in v_rooms.needs_check)

    # Paris uniquement : 92120 rejeté, inconnu transmis et marqué à vérifier
    assert not evaluate_hard_rules(price=2000, surface=60, rooms=3, bedrooms=2, zipcode="92120", cfg=s).accepted
    v_unknown_zip = evaluate_hard_rules(price=2000, surface=60, rooms=3, bedrooms=2, zipcode=None, cfg=s)
    assert v_unknown_zip.accepted and any("code postal" in x for x in v_unknown_zip.needs_check)


def test_rejected_listing_skips_ai_completely(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="opencode"), commute=CommuteConfig(enabled=False))
    pipeline = AgentPipeline(cfg)
    pipeline.analyzer._call_llm = MagicMock(side_effect=AssertionError("L'IA ne doit jamais être appelée !"))
    pipeline.discord.send_listing = MagicMock(return_value="primary")

    bad_listings = [
        Listing(site="leboncoin", site_id="1", url="https://lbc/1", title="Trop cher", price=3200, rooms=3, bedrooms=2, zipcode="75014"),
        Listing(site="leboncoin", site_id="2", url="https://lbc/2", title="Banlieue", price=2000, rooms=3, bedrooms=2, zipcode="92120"),
        Listing(site="leboncoin", site_id="3", url="https://lbc/3", title="T2", price=2000, rooms=2, bedrooms=1, zipcode="75014"),
    ]
    report = CycleReport()
    pipeline.process_structured_listings(bad_listings, report)

    assert report.listings_rejected == 3
    assert report.ai_calls == 0
    assert report.discord_sent == 0
    pipeline.analyzer._call_llm.assert_not_called()


def test_ai_cannot_overwrite_structured_fields_and_suppresses_placeholder_draft(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        ai=AIConfig(backend="openai"),
        applicants=ApplicantsConfig(names="Noé et [Prénom de ton pote]"),
        commute=CommuteConfig(enabled=False),
    )
    pipeline = AgentPipeline(cfg)
    # L'IA tente de mentir sur le prix et d'écrire un brouillon malgré les crochets
    fake_llm = json.dumps(
        {
            "results": [
                {
                    "index": 0,
                    "price": 9999,
                    "surface": 10.0,
                    "zipcode": "75001",
                    "score": 8,
                    "real_bedrooms_ok": "oui",
                    "colocation_ok": "oui",
                    "summary": "Bon T3",
                    "pros": ["Lumineux"],
                    "red_flags": [],
                    "draft_message": "Bonjour [Prénom]",
                }
            ]
        }
    )
    pipeline.analyzer._call_llm = MagicMock(return_value=fake_llm)
    sent_items: list[AnalyzedListing] = []
    pipeline.discord.send_listing = MagicMock(side_effect=lambda x: (sent_items.append(x), "primary")[1])

    listing = Listing(
        site="leboncoin",
        site_id="42",
        url="https://lbc/42",
        title="T3 Paris 14e",
        price=2150,
        surface=58.0,
        rooms=3,
        bedrooms=2,
        zipcode="75014",
        city="Paris",
    )
    pipeline.process_structured_listings([listing], CycleReport())
    assert len(sent_items) == 1
    out = sent_items[0]
    assert out.price == 2150
    assert out.surface == 58.0
    assert out.zipcode == "75014"
    assert out.draft_message == ""

    embed = build_discord_payload(out, cfg)["embeds"][0]
    assert any("Brouillon indisponible" in f["value"] for f in embed["fields"])


def test_commute_reject_over_70_limit_60_70_cache_and_failure_fallback(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        commute=CommuteConfig(
            enabled=True,
            provider="idfm",
            limit_minutes=60,
            reject_minutes=70,
            destinations=[
                CommuteDestination(name="Luxembourg", address="Jardin du Luxembourg, 75006 Paris"),
                CommuteDestination(name="Bouygues", address="13 Avenue du Maréchal Juin, 92360 Meudon"),
            ],
        ),
        secrets=SecretsConfig(idfm_api_key="tok"),
    )
    calc = CommuteCalculator(cfg)

    # 1. Cache origine + cache géocodage destination
    geocode_calls = 0
    idfm_calls = 0

    def fake_geocode(_client, query):
        nonlocal geocode_calls
        geocode_calls += 1
        return (48.83, 2.32)

    def fake_idfm(client, origin_coords, dest, dep):
        nonlocal idfm_calls
        idfm_calls += 1
        calc._resolve_dest_coords(client, dest)
        return CommuteInfo(dest.name, 45 if dest.name == "Luxembourg" else 65, ["13", "T6"], False, "idfm")

    calc._geocode_ban = fake_geocode  # type: ignore[method-assign]
    calc._query_idfm = fake_idfm  # type: ignore[method-assign]

    l1 = Listing(site="seloger", site_id="a", url="https://sl/a", title="A", zipcode="75014", city="Paris")
    l2 = Listing(site="seloger", site_id="b", url="https://sl/b", title="B", zipcode="75014", city="Paris")
    ev1 = calc.evaluate_item(l1)
    ev2 = calc.evaluate_item(l2)
    assert ev1.rejected is False and any("trajet limite" in w for w in ev1.limit_warnings)
    assert ev2.rejected is False
    # Deuxième annonce même secteur -> servie depuis le cache d'origine !
    assert idfm_calls == 2
    # 1 géocodage origine + 2 destinations (jamais refait au 2e appel)
    assert geocode_calls == 3

    # 2. > 70 min -> rejeté
    calc._origin_cache.clear()
    calc._query_idfm = lambda _c, _o, d, _dep: CommuteInfo(d.name, 75, ["4"], False, "idfm")  # type: ignore[method-assign]
    ev_far = calc.evaluate_item(Listing(site="seloger", site_id="c", url="https://sl/c", title="C", zipcode="75019", neighborhood="Flandre"))
    assert ev_far.rejected is True

    # 3. Échec API -> à vérifier, jamais rejeté
    calc._origin_cache.clear()
    calc._query_idfm = MagicMock(side_effect=RuntimeError("429 quota"))  # type: ignore[method-assign]
    ev_err = calc.evaluate_item(Listing(site="seloger", site_id="d", url="https://sl/d", title="D", zipcode="75015"))
    assert ev_err.rejected is False
    assert any("trajet non calculé" in x for x in ev_err.needs_check)

    # 4. Aucune clé -> à vérifier, jamais rejeté
    cfg_nokey = AppConfig(base_dir=tmp_path, commute=cfg.commute, secrets=SecretsConfig())
    ev_nokey = CommuteCalculator(cfg_nokey).evaluate_item(l1)
    assert ev_nokey.rejected is False
    assert any("aucune clé" in x for x in ev_nokey.needs_check)


def test_cross_site_duplicate_hint_and_fallback_email_rules_and_cap(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        ai=AIConfig(backend="none"),
        commute=CommuteConfig(enabled=False),
        polling=PollingConfig(max_cards_per_cycle=2),
    )
    pipeline = AgentPipeline(cfg)
    sent: list[AnalyzedListing] = []
    pipeline.discord.send_listing = MagicMock(side_effect=lambda x: (sent.append(x), "primary")[1])

    # Déjà une annonce postée sur SeLoger (75014, 2100€, 58m²)
    pipeline.storage.save_listing(
        AnalyzedListing(source="seloger", site_id="S1", url="https://sl/S1", title="T3", price=2100, surface=58.0, zipcode="75014", score=8),
        discord_channel="primary",
    )

    # 3 nouvelles annonces Leboncoin valides -> plafond max_cards_per_cycle=2 : 2 envoyées, 1 reportée
    items = [
        Listing(site="leboncoin", site_id="L1", url="https://lbc/L1", title="T3 identique", price=2100, surface=58.0, rooms=3, bedrooms=2, zipcode="75014"),
        Listing(site="leboncoin", site_id="L2", url="https://lbc/L2", title="T3 autre", price=2200, surface=60.0, rooms=3, bedrooms=2, zipcode="75015"),
        Listing(site="leboncoin", site_id="L3", url="https://lbc/L3", title="T3 reporté", price=2300, surface=62.0, rooms=3, bedrooms=2, zipcode="75013"),
    ]
    r1 = CycleReport()
    pipeline.process_structured_listings(items, r1)
    assert r1.discord_sent == 2
    assert sent[0].duplicate_hint is not None and "seloger" in sent[0].duplicate_hint
    assert not pipeline.storage.is_listing_seen("https://lbc/L3", source="leboncoin", site_id="L3")

    # Au cycle suivant, L3 est reprise et envoyée
    r2 = CycleReport()
    pipeline.process_structured_listings(items, r2)
    assert r2.discord_sent == 1
    assert pipeline.storage.is_listing_seen("https://lbc/L3", source="leboncoin", site_id="L3")

    # Chemin IA de secours : mail GDC hors budget rejeté après extraction
    pipeline.gmail.fetch_recent_emails = MagicMock(
        return_value=[
            RawEmail(
                uid="9",
                message_id="<gdc9@gensdeconfiance.com>",
                sender="alertes@gensdeconfiance.com",
                subject="T3 Paris 75014 - 4500 €",
                date="Tue, 08 Dec 2026 10:00:00 +0100",
                source="gensdeconfiance",
                text_body="Bel appartement 3 pièces 80 m² 75014 Paris pour 4500 € CC.",
                candidate_urls=["https://gensdeconfiance.com/fr/annonce/99"],
            )
        ]
    )
    r3 = pipeline.run_once()
    assert r3.listings_rejected == 1
    assert r3.discord_sent == 0
