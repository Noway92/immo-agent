import json
from pathlib import Path
from unittest.mock import MagicMock

from immo_paris_agent.analyzer import ListingAnalyzer
from immo_paris_agent.config import AIConfig, AppConfig, DiscordConfig, SecretsConfig
from immo_paris_agent.discord import DiscordNotifier, build_discord_payload
from immo_paris_agent.models import AnalyzedListing, Listing


def _make_listings(n: int) -> list[Listing]:
    return [
        Listing(
            site="leboncoin",
            site_id=str(i),
            url=f"https://lbc/{i}",
            title=f"T3 #{i}",
            price=2000 + i * 10,
            surface=55.0,
            rooms=3,
            bedrooms=2,
            zipcode="75014",
        )
        for i in range(n)
    ]


def test_batching_7_listings_makes_2_ai_calls(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="openai", batch_size=5))
    analyzer = ListingAnalyzer(cfg)

    def fake_llm(prompt: str) -> str:
        # Compte le nombre d'index dans le prompt
        count = prompt.count('"index":')
        return json.dumps(
            {
                "results": [
                    {
                        "index": i,
                        "score": 8,
                        "two_real_bedrooms": "oui",
                        "colocation_ok": "oui",
                        "summary": f"OK {i}",
                        "pros": [],
                        "red_flags": [],
                        "draft_message": "Bonjour",
                    }
                    for i in range(count)
                ]
            }
        )

    analyzer._call_llm = MagicMock(side_effect=fake_llm)
    out = analyzer.analyze_listings_batch(_make_listings(7))
    assert len(out) == 7
    assert analyzer.last_ai_calls == 2
    assert analyzer._call_llm.call_count == 2
    assert [x.site_id for x in out] == [str(i) for i in range(7)]


def test_batch_failure_falls_back_to_single_items_without_loss(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="openai", batch_size=5))
    analyzer = ListingAnalyzer(cfg)
    calls = 0

    def flaky_llm(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "PAS DU JSON VALIDE"
        return json.dumps(
            {
                "results": [
                    {
                        "index": 0,
                        "score": 7,
                        "two_real_bedrooms": "oui",
                        "colocation_ok": "a_verifier",
                        "summary": "Repris unitairement",
                        "pros": [],
                        "red_flags": [],
                        "draft_message": "",
                    }
                ]
            }
        )

    analyzer._call_llm = MagicMock(side_effect=flaky_llm)
    out = analyzer.analyze_listings_batch(_make_listings(3))
    assert len(out) == 3
    assert calls == 4  # 1 lot raté + 3 reprises unitaires
    assert [x.site_id for x in out] == ["0", "1", "2"]
    assert all(x.score == 7 for x in out)


def test_discord_routing_with_and_without_secondary_channel(tmp_path: Path):
    # Avec salon secondaire
    cfg_sec = AppConfig(
        base_dir=tmp_path,
        discord=DiscordConfig(min_score_primary=6, min_score_secondary=3),
        secrets=SecretsConfig(discord_webhook_url="https://w1", discord_secondary_webhook_url="https://w2"),
    )
    n_sec = DiscordNotifier(cfg_sec)
    assert n_sec.route_target(AnalyzedListing(source="seloger", title="A", url="https://x", score=7)) == "primary"
    assert n_sec.route_target(AnalyzedListing(source="seloger", title="B", url="https://x", score=4, needs_check=["loyer"])) == "secondary"
    assert n_sec.route_target(AnalyzedListing(source="seloger", title="C", url="https://x", score=2, needs_check=["loyer"])) is None

    # Sans salon secondaire : une annonce "à vérifier" >= 3 part sur primary au lieu d'être perdue
    cfg_nosec = AppConfig(
        base_dir=tmp_path,
        discord=DiscordConfig(min_score_primary=6, min_score_secondary=3),
        secrets=SecretsConfig(discord_webhook_url="https://w1"),
    )
    n_nosec = DiscordNotifier(cfg_nosec)
    item_check = AnalyzedListing(source="seloger", title="D", url="https://x", score=4, needs_check=["chambres à vérifier"])
    assert n_nosec.route_target(item_check) == "primary"
    assert n_nosec.route_target(AnalyzedListing(source="seloger", title="E", url="https://x", score=4)) is None
    assert n_nosec.route_target(AnalyzedListing(source="seloger", title="F", url="https://x", score=2, needs_check=["x"])) is None

    embed = build_discord_payload(item_check, cfg_nosec)["embeds"][0]
    assert any(f["name"] == "À vérifier" and "chambres à vérifier" in f["value"] for f in embed["fields"])
