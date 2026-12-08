import logging
from pathlib import Path
from unittest.mock import MagicMock

import httpx

from immo_paris_agent.config import AIConfig, AppConfig, CommuteConfig
from immo_paris_agent.pipeline import AgentPipeline
from immo_paris_agent.sources.gmail_imap import parse_email_bytes
from immo_paris_agent.sources.seloger_mail import SeLogerResolver

FIXTURES = Path(__file__).parent / "fixtures"


def test_seloger_resolver_only_requests_block_urls_and_never_logs_trackers(tmp_path: Path, caplog):
    mail = parse_email_bytes("10", (FIXTURES / "seloger_multi.eml").read_bytes())
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "FAKE_AD_1" in url:
            return httpx.Response(
                302,
                headers={"Location": "https://www.seloger.com/annonce/location/ile-de-france/paris-75/paris-75015/AD111AAA"},
            )
        if "FAKE_AD_2" in url:
            return httpx.Response(
                302,
                headers={"Location": "https://www.seloger.com/annonce/location/ile-de-france/paris-75/paris-75018/AD222BBB"},
            )
        return httpx.Response(302, headers={"Location": "https://www.seloger.com/mes-alertes/desinscription"})

    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="none"), commute=CommuteConfig(enabled=False))
    pipeline = AgentPipeline(cfg)
    pipeline.seloger_resolver = SeLogerResolver(
        delay_seconds=0.0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False),
    )
    pipeline.gmail.fetch_recent_emails = MagicMock(return_value=[mail])
    sent = []
    pipeline.discord.send_listing = MagicMock(side_effect=lambda x: (sent.append(x), "primary")[1])

    with caplog.at_level(logging.DEBUG):
        report = pipeline.run_once()

    # Seuls les 2 liens de bloc sont requêtés : jamais FAKE_HEADER_LINK, FAKE_PROMO_LINK ni FAKE_UNSUB_LINK
    assert len(requested_urls) == 2
    assert all("FAKE_UNSUB" not in u and "FAKE_HEADER" not in u and "FAKE_PROMO" not in u for u in requested_urls)
    assert report.seloger_forbidden_urls == 0
    assert report.discord_sent == 2
    assert {x.site_id for x in sent} == {"AD111AAA", "AD222BBB"}
    assert all("click.by.seloger.com" not in x.url for x in sent)

    # Aucune URL de tracking (qs=...) dans les journaux capturés (même si httpx logue en INFO)
    assert "FAKE_AD_1" not in caplog.text
    assert "FAKE_AD_2" not in caplog.text


def test_seloger_cap_defers_without_abandoning_and_counts_forbidden_location(tmp_path: Path):
    mail = parse_email_bytes("12", (FIXTURES / "seloger_multi.eml").read_bytes())

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "FAKE_AD_1" in url:
            return httpx.Response(302, headers={"Location": "https://www.seloger.com/mes-alertes/desinscription"})
        return httpx.Response(
            302,
            headers={"Location": "https://www.seloger.com/annonce/location/paris-75/paris-75018/AD222BBB"},
        )

    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="none"), commute=CommuteConfig(enabled=False))
    pipeline = AgentPipeline(cfg)
    # Plafond à 1 résolution par cycle : bloc 1 résolu (interdit), bloc 2 reporté sans incrémenter attempts !
    pipeline.seloger_resolver = SeLogerResolver(
        max_resolutions=1,
        delay_seconds=0.0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False),
    )
    pipeline.gmail.fetch_recent_emails = MagicMock(return_value=[mail])
    pipeline.discord.send_listing = MagicMock(return_value="primary")

    # Cycle 1..3 : bloc 1 consomme la résolution autorisée et finit abandonné au 3e essai ;
    # bloc 2 touche le plafond 3 fois sans JAMAIS être compté en échec ni abandonné !
    r1 = pipeline.run_once()
    assert r1.seloger_forbidden_urls == 1
    assert r1.listings_abandoned == 0
    r2 = pipeline.run_once()
    assert r2.listings_abandoned == 0
    r3 = pipeline.run_once()
    assert r3.listings_abandoned == 1  # bloc 1 abandonné après 3 vrais échecs
    assert not pipeline.storage.is_email_seen(mail.message_id)
    # Cycle 4 : bloc 1 est ignoré (abandonné), bloc 2 est résolu et posté !
    r4 = pipeline.run_once()
    assert r4.discord_sent == 1
    assert pipeline.storage.is_email_seen(mail.message_id)


def test_seloger_resolution_retries_3_cycles_then_abandons_without_duplicating_good_block(tmp_path: Path):
    mail = parse_email_bytes("11", (FIXTURES / "seloger_multi.eml").read_bytes())

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "FAKE_AD_1" in url:
            return httpx.Response(
                302,
                headers={"Location": "https://www.seloger.com/annonce/location/paris-75/paris-75015/GOOD111"},
            )
        # Le 2e bloc échoue systématiquement (HTTP 500)
        return httpx.Response(500)

    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="none"), commute=CommuteConfig(enabled=False))
    pipeline = AgentPipeline(cfg)
    pipeline.seloger_resolver = SeLogerResolver(
        delay_seconds=0.0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False),
    )
    pipeline.gmail.fetch_recent_emails = MagicMock(
        side_effect=lambda already_seen_check=None, lookback_days=None: (
            [] if (already_seen_check and already_seen_check(mail.message_id)) else [mail]
        )
    )
    sent = []
    pipeline.discord.send_listing = MagicMock(side_effect=lambda x: (sent.append(x), "primary")[1])

    # Cycle 1 : bloc 1 posté, bloc 2 échoue (1/3) -> mail PAS marqué vu
    r1 = pipeline.run_once()
    assert r1.discord_sent == 1
    assert r1.listings_abandoned == 0
    assert not pipeline.storage.is_email_seen(mail.message_id)

    # Cycle 2 : bloc 1 déjà en base (pas reposté !), bloc 2 échoue (2/3) -> mail PAS marqué vu
    r2 = pipeline.run_once()
    assert r2.discord_sent == 0
    assert r2.listings_abandoned == 0
    assert not pipeline.storage.is_email_seen(mail.message_id)

    # Cycle 3 : bloc 2 échoue (3/3) -> abandonné sans carte Discord, mail enfin marqué vu
    r3 = pipeline.run_once()
    assert r3.discord_sent == 0
    assert r3.listings_abandoned == 1
    assert pipeline.storage.is_email_seen(mail.message_id)
    assert len(sent) == 1
    assert sent[0].site_id == "GOOD111"
