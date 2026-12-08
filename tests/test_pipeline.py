from pathlib import Path
from unittest.mock import MagicMock

from immo_paris_agent.config import AIConfig, AppConfig, GmailSourceConfig
from immo_paris_agent.models import RawEmail
from immo_paris_agent.pipeline import AgentPipeline


def test_pipeline_does_not_mark_email_seen_when_discord_fails(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        ai=AIConfig(backend="none"),
        gmail=GmailSourceConfig(enabled=True, mark_as_read=True),
    )
    pipeline = AgentPipeline(cfg)
    mail = RawEmail(
        uid="77",
        message_id="<fail77@seloger.com>",
        sender="alertes@seloger.com",
        subject="T3 Paris 75011 - 2050 €",
        date="Fri, 04 Dec 2026 10:00:00 +0100",
        source="seloger",
        text_body="Bel appartement 3 pièces 58 m² à 75011 Paris pour 2050 €.",
        candidate_urls=["https://www.seloger.com/annonces/77.htm"],
    )
    pipeline.gmail.fetch_recent_emails = MagicMock(return_value=[mail])
    pipeline.gmail.mark_as_read = MagicMock()
    pipeline.discord.send_listing = MagicMock(side_effect=RuntimeError("Discord 503"))

    report = pipeline.run_once()
    assert report.errors == 1
    assert report.discord_sent == 0
    assert not pipeline.storage.is_email_seen("<fail77@seloger.com>")
    pipeline.gmail.mark_as_read.assert_not_called()

    # Au cycle suivant, Discord remarche -> l'e-mail est retraité et marqué vu
    pipeline.discord.send_listing = MagicMock(return_value="primary")
    report2 = pipeline.run_once()
    assert report2.errors == 0
    assert report2.discord_sent == 1
    assert pipeline.storage.is_email_seen("<fail77@seloger.com>")
    pipeline.gmail.mark_as_read.assert_called_once_with(["77"])
