from pathlib import Path

from immo_paris_agent.models import AnalyzedListing
from immo_paris_agent.storage import Storage, canonicalize_url, compute_soft_fingerprint


def test_canonicalize_url_strips_utm_and_trailing_slash():
    u1 = "https://www.SeLoger.com/annonces/12345.htm/?utm_source=email&utm_campaign=alert&a=1"
    u2 = "https://www.seloger.com/annonces/12345.htm?a=1"
    assert canonicalize_url(u1) == canonicalize_url(u2)


def test_soft_fingerprint():
    assert compute_soft_fingerprint(2100, 57.6, "75011") == "75011:2100:58"
    assert compute_soft_fingerprint(None, 58.0, "75011") is None


def test_storage_deduplication_and_cross_portal_match(tmp_path: Path):
    storage = Storage(tmp_path / "test.db")

    assert not storage.is_email_seen("<m1@seloger.com>")
    storage.mark_email_seen("<m1@seloger.com>", "seloger", "alertes@seloger.com", "Alerte")
    assert storage.is_email_seen("<m1@seloger.com>")

    listing = AnalyzedListing(
        source="seloger",
        title="T3 Paris 11e",
        url="https://www.seloger.com/annonces/12345.htm?utm_source=mail",
        price=2100,
        surface=58.0,
        zipcode="75011",
        score=8,
    )
    assert storage.save_listing(listing, discord_channel="primary") is True
    assert storage.is_listing_seen("https://www.seloger.com/annonces/12345.htm")
    # Même annonce vue sur Jinka (URL différente, mais même prix/surface/CP)
    similar = storage.find_similar_listing(2100, 58.2, "75011")
    assert similar is not None
    assert similar[0] == "seloger"

    stats = storage.get_stats()
    assert stats["emails_processed"] == 1
    assert stats["listings_seen"] == 1
    assert stats["discord_sent"] == 1
    assert stats["high_score_listings"] == 1
