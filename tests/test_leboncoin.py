from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from immo_paris_agent.config import LeboncoinSourceConfig
from immo_paris_agent.models import SourceEvent
from immo_paris_agent.sources.leboncoin_api import LeboncoinAPISource
from immo_paris_agent.storage import Storage


@dataclass
class _Attr:
    value: str


def _fake_ad(ad_id: int, price: float, zipcode: str, rooms: str, bedrooms: str, square: str):
    return SimpleNamespace(
        id=ad_id,
        url=f"https://www.leboncoin.fr/ad/locations/{ad_id}",
        subject=f"Appartement {rooms} pièces {zipcode}",
        body="Bel appartement lumineux 2 chambres.",
        price=price,
        first_publication_date="2026-12-08 18:00:00",
        location=SimpleNamespace(zipcode=zipcode, city="Paris"),
        attributes={
            "rooms": _Attr(rooms),
            "bedrooms": _Attr(bedrooms),
            "square": _Attr(square),
        },
    )


def test_leboncoin_reads_dict_attributes_and_extracts_bedrooms_and_surface(tmp_path: Path):
    storage = Storage(tmp_path / "lbc.db")
    cfg = LeboncoinSourceConfig(
        enabled=True,
        search_urls=["https://www.leboncoin.fr/recherche?category=10&price=1500-2500"],
        min_interval_seconds=600,
    )
    fake_client = MagicMock()
    fake_client.search.return_value = SimpleNamespace(
        ads=[_fake_ad(3325990707, 2500.0, "75014", "3", "2", "59")]
    )
    src = LeboncoinAPISource(cfg, client_factory=lambda: fake_client)
    batch = src.fetch(storage)

    assert len(batch.listings) == 1
    item = batch.listings[0]
    assert item.site == "leboncoin"
    assert item.site_id == "3325990707"
    assert item.price == 2500
    assert item.rooms == 3
    assert item.bedrooms == 2
    assert item.surface == 59.0
    assert item.zipcode == "75014"
    # Tri plus récentes d'abord ajouté automatiquement + rayon ville corrigé pour lbc
    called_url = fake_client.search.call_args.kwargs["url"]
    assert "sort=time&order=desc" in called_url

    from immo_paris_agent.sources.leboncoin_api import _ensure_newest_sort

    fixed_url = _ensure_newest_sort(
        "https://www.leboncoin.fr/recherche?category=10&locations=Paris__48.86_2.33_9370&sort=relevance"
    )
    assert "Paris__48.86_2.33_9370_9370" in fixed_url
    assert "sort=time&order=desc" in fixed_url
    assert "sort=relevance" not in fixed_url


def test_leboncoin_403_persists_30min_cooldown_across_instances(tmp_path: Path):
    db_path = tmp_path / "lbc_403.db"
    storage = Storage(db_path)
    cfg = LeboncoinSourceConfig(
        enabled=True,
        search_urls=["https://www.leboncoin.fr/recherche?category=10"],
        min_interval_seconds=600,
    )

    failing_client = MagicMock()
    failing_client.search.side_effect = RuntimeError("HTTP 403 DataDome blocked")
    src1 = LeboncoinAPISource(cfg, client_factory=lambda: failing_client)
    b1 = src1.fetch(storage)
    assert len(b1.events) == 1 and b1.events[0].kind == "blocked"
    assert b1.events[0].cooldown_seconds == 1800
    storage.record_source_event(b1.events[0])

    # Nouvelle instance Storage + LeboncoinAPISource pendant les 30 min -> 0 requête !
    second_client = MagicMock(side_effect=AssertionError("Aucune requête permise pendant la pause !"))
    src2 = LeboncoinAPISource(cfg, client_factory=lambda: second_client)
    b2 = src2.fetch(Storage(db_path))
    assert b2.listings == []
    assert b2.events == []
    second_client.assert_not_called()


def test_leboncoin_reads_3_pages_after_6h_outage_and_baseline_marks_without_discord(tmp_path: Path):
    storage = Storage(tmp_path / "lbc_catchup.db")
    old_ts = datetime.now(timezone.utc) - timedelta(hours=8)
    storage.record_source_event(SourceEvent(source="leboncoin", kind="ok", items_count=1), now=old_ts)
    cfg = LeboncoinSourceConfig(
        enabled=True,
        search_urls=["https://www.leboncoin.fr/recherche?category=10"],
        min_interval_seconds=600,
    )
    pages_called: list[int] = []

    def fake_search(**kwargs):
        p = kwargs["page"]
        pages_called.append(p)
        return SimpleNamespace(ads=[_fake_ad(100 + p, 2000.0, "75014", "3", "2", "55")])

    fake_client = MagicMock()
    fake_client.search.side_effect = fake_search
    src = LeboncoinAPISource(cfg, client_factory=lambda: fake_client)
    # Neutralise time.sleep pour garder le test rapide
    import immo_paris_agent.sources.leboncoin_api as lbc_mod

    orig_sleep = lbc_mod.time.sleep
    lbc_mod.time.sleep = lambda _s: None
    try:
        batch = src.fetch(storage, include_seen=True)
    finally:
        lbc_mod.time.sleep = orig_sleep

    assert pages_called == [1, 2, 3]
    assert len(batch.listings) == 3
    for item in batch.listings:
        assert storage.save_raw_listing(item, status="baseline") is True
    assert storage.get_stats()["discord_sent"] == 0
    assert storage.get_stats()["listings_seen"] == 3


def test_lbc_client_always_sends_a_mobile_user_agent():
    from immo_paris_agent.sources.leboncoin_api import _lbc_client_class

    cls = _lbc_client_class()
    client = cls.__new__(cls)  # sans __init__ : aucune requête réseau
    assert all(client._generate_user_agent().startswith("LBC;") for _ in range(200))

