import logging
from pathlib import Path

import httpx

from immo_paris_agent.config import JinkaSourceConfig, SecretsConfig
from immo_paris_agent.sources.jinka_api import JinkaAPISource
from immo_paris_agent.storage import Storage


def test_jinka_parses_ads_skips_expired_deleted_and_missing_webview_link(tmp_path: Path):
    storage = Storage(tmp_path / "jinka.db")
    token = "SUPER_SECRET_JINKA_TOKEN_XYZ"
    cfg = JinkaSourceConfig(enabled=True, api_base_url="https://api.jinka.fr/apiv2", min_interval_seconds=300)
    secrets = SecretsConfig(jinka_access_token=f"Bearer {token}")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {token}"
        if request.url.path.endswith("/alert"):
            return httpx.Response(200, json=[{"id": "alert-1", "name": "Paris T3"}])
        if "/dashboard" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "pagination": {"page": 1, "nbPages": 1},
                    "ads": [
                        {
                            "id": "9001",
                            "rent": 2100,
                            "area": 58,
                            "room": 3,
                            "bedroom": 2,
                            "postal_code": "75014",
                            "city": "Paris 14e",
                            "source": "gensdeconfiance",
                            "source_label": "Gens de Confiance",
                            "webview_link": "https://gensdeconfiance.com/fr/annonce/9001",
                            "created_at": "2026-12-08T10:00:00Z",
                            "furnished": True,
                        },
                        {
                            "id": "9005",
                            "uuid": "feb75e6f-09cf-4d72-a4b1-c4810c90652f",
                            "rent": 1978,
                            "area": 61.7,
                            "room": 3,
                            "bedroom": 2,
                            "postal_code": "75017",
                            "city": "Paris",
                            "quartier_name": "Epinettes",
                            "source_label": "Matera",
                            "webview_link": None,
                        },
                        {
                            "id": "9002",
                            "rent": 1900,
                            "area": 52,
                            "room": 3,
                            "postal_code": "75015",
                            "webview_link": "",  # ni webview_link ni uuid -> doit être abandonnée !
                        },
                        {
                            "id": "9003",
                            "rent": 2000,
                            "webview_link": "https://agence.fr/9003",
                            "expired_at": "2026-12-07T12:00:00Z",
                        },
                        {
                            "id": "9004",
                            "rent": 2000,
                            "webview_link": "https://agence.fr/9004",
                            "deleted": True,
                        },
                    ],
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    src = JinkaAPISource(cfg, secrets, http_client=client)
    batch = src.fetch(storage)

    assert len(batch.listings) == 2
    item = batch.listings[0]
    assert item.site == "jinka"
    assert item.site_id == "9001"
    assert item.source_label == "Gens de Confiance"
    assert item.url == "https://gensdeconfiance.com/fr/annonce/9001"
    assert item.price == 2100 and item.bedrooms == 2 and item.zipcode == "75014"
    item_uuid = batch.listings[1]
    assert item_uuid.url == "https://www.jinka.fr/ad/feb75e6f-09cf-4d72-a4b1-c4810c90652f"
    assert item_uuid.neighborhood == "Epinettes"
    assert "webview_link" in src.last_raw_sample_keys
    assert batch.events[0].counters["jinka_missing_link"] == 1

    # Baseline Jinka marque en base sans envoi Discord
    assert storage.save_raw_listing(item, status="baseline") is True
    assert storage.get_stats()["discord_sent"] == 0


def test_jinka_401_emits_auth_expired_and_never_logs_token(tmp_path: Path, caplog):
    storage = Storage(tmp_path / "jinka_401.db")
    token = "TOP_SECRET_COOKIE_TOKEN_987654"
    cfg = JinkaSourceConfig(enabled=True, api_base_url="https://api.jinka.fr/apiv2")
    secrets = SecretsConfig(jinka_access_token=token)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": f"invalid token {token}"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    src = JinkaAPISource(cfg, secrets, http_client=client)

    with caplog.at_level(logging.DEBUG):
        batch = src.fetch(storage)

    assert len(batch.events) == 1
    ev = batch.events[0]
    assert ev.kind == "auth_expired"
    assert "LA_API_TOKEN" in ev.message
    assert ev.cooldown_seconds == 1800
    assert token not in ev.message
    assert token not in caplog.text


def test_jinka_refuses_non_jinka_base_url(tmp_path: Path):
    storage = Storage(tmp_path / "jinka_bad_url.db")
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=[])

    cfg = JinkaSourceConfig(enabled=True, api_base_url="https://evil.example.com/apiv2")
    secrets = SecretsConfig(jinka_access_token="SECRET_TOKEN")
    src = JinkaAPISource(cfg, secrets, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    batch = src.fetch(storage)

    assert called is False
    assert batch.events[0].kind == "error"
    assert "refusée" in batch.events[0].message


def test_jinka_dashboard_500_emits_error_not_ok(tmp_path: Path):
    storage = Storage(tmp_path / "jinka_500.db")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/alert"):
            return httpx.Response(200, json=[{"id": "alert-1"}])
        return httpx.Response(500, text="Internal error")

    cfg = JinkaSourceConfig(enabled=True, api_base_url="https://api.jinka.fr/apiv2")
    secrets = SecretsConfig(jinka_access_token="TOK")
    src = JinkaAPISource(cfg, secrets, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    batch = src.fetch(storage)

    assert any(e.kind == "error" for e in batch.events)
    assert not any(e.kind == "ok" for e in batch.events)
