from pathlib import Path

from immo_paris_agent.analyzer import (
    ListingAnalyzer,
    extract_json_object,
    extract_text_from_opencode_json,
)
from immo_paris_agent.config import AIConfig, AppConfig
from immo_paris_agent.models import RawEmail


def test_extract_json_object_with_fences_and_chatter():
    raw = 'Voici mon analyse :\n```json\n{"listings": [{"title": "T3 11e", "score": 8}]}\n```\nBonne recherche !'
    data = extract_json_object(raw)
    assert data["listings"][0]["title"] == "T3 11e"
    assert data["listings"][0]["score"] == 8


def test_extract_text_from_opencode_json_events():
    stdout = (
        '{"type":"step_start","part":{"type":"step-start"}}\n'
        '{"type":"text","part":{"type":"text","text":"{\\"listings\\": []}"}}\n'
        '{"type":"step_finish","part":{"type":"step-finish"}}\n'
    )
    assert extract_text_from_opencode_json(stdout) == '{"listings": []}'


def test_heuristic_backend_scores_email_with_nbsp_price(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="none"))
    analyzer = ListingAnalyzer(cfg)
    mail = RawEmail(
        uid="1",
        message_id="<1@seloger.com>",
        sender="alertes@seloger.com",
        subject="T3 58 m² Paris 75011 - 2\u202f050 €",
        date="Fri, 04 Dec 2026 10:00:00 +0100",
        source="seloger",
        text_body="Bel appartement 3 pièces de 58 m² à 75011 Paris pour 2\u202f050 € charges comprises.",
        candidate_urls=["https://www.seloger.com/annonces/12345.htm"],
    )
    listings = analyzer.analyze_email(mail)
    assert len(listings) == 1
    assert listings[0].price == 2050
    assert listings[0].surface == 58.0
    assert listings[0].zipcode == "75011"
    assert listings[0].score >= 7
