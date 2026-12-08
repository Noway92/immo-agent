import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from immo_paris_agent.models import AnalyzedListing, Listing, SourceEvent
from immo_paris_agent.storage import Storage, listing_canonical_id


def test_site_id_deduplication_ignores_changing_tracking_urls(tmp_path: Path):
    storage = Storage(tmp_path / "v2.db")
    l1 = Listing(
        site="seloger",
        site_id="264IHTN77E6Y",
        url="https://www.seloger.com/annonce/location/paris-75/264IHTN77E6Y?qs=aaa",
        title="T3 Paris 14e",
        price=2100,
    )
    assert storage.save_raw_listing(l1, status="rejected", reason="hors_budget") is True
    # Même annonce avec une autre URL de tracking : déjà vue, pas ré-enregistrée
    assert storage.is_listing_seen(
        "https://click.by.seloger.com/?qs=bbb",
        source="seloger",
        site_id="264IHTN77E6Y",
    )
    assert storage.save_raw_listing(
        Listing(site="seloger", site_id="264IHTN77E6Y", url="https://other", title="T3"),
        status="rejected",
        reason="hors_budget",
    ) is False
    assert storage.get_stats()["rejected"] == 1
    assert listing_canonical_id("https://x", "seloger", site_id="264IHTN77E6Y") == "seloger:264IHTN77E6Y"


def test_legacy_db_is_backed_up_and_emails_preserved(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE seen_emails (
            email_key TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            sender TEXT NOT NULL,
            subject TEXT NOT NULL,
            processed_at TEXT NOT NULL
        );
        CREATE TABLE seen_listings (
            canonical_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            url TEXT NOT NULL,
            title TEXT NOT NULL,
            price INTEGER,
            surface REAL,
            zipcode TEXT,
            fingerprint TEXT,
            score INTEGER,
            discord_channel TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO seen_emails VALUES ('<old@seloger.com>', 'seloger', 'a@seloger.com', 'Test', '2026-12-01T10:00:00Z');
        INSERT INTO seen_listings VALUES ('abc', 'seloger', 'https://x', 'Old', 2000, 50, '75011', NULL, 7, 'primary', '2026-12-01T10:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    storage = Storage(db_path)
    backups = list(tmp_path.glob("legacy.db.bak.*"))
    assert len(backups) == 1
    # seen_emails conservé ; seen_listings reparti propre en schéma v2
    assert storage.is_email_seen("<old@seloger.com>")
    assert storage.get_stats()["listings_seen"] == 0


def test_source_state_persists_cooldown_and_interval_across_instances(tmp_path: Path):
    db_path = tmp_path / "state.db"
    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
    s1 = Storage(db_path)
    s1.record_source_event(
        SourceEvent(source="leboncoin", kind="blocked", message="HTTP 403 DataDome", cooldown_seconds=1800),
        now=t0,
    )

    # Nouvelle instance Storage (simule un redémarrage ou une nouvelle commande)
    s2 = Storage(db_path)
    ready, reason = s2.is_source_ready("leboncoin", min_interval_seconds=600, now=t0 + timedelta(minutes=10))
    assert ready is False
    assert "cooldown" in reason

    ready_after, _ = s2.is_source_ready("leboncoin", min_interval_seconds=600, now=t0 + timedelta(minutes=31))
    assert ready_after is True


def test_forget_rejected_only_deletes_rejected_rows(tmp_path: Path):
    storage = Storage(tmp_path / "forget.db")
    storage.save_raw_listing(Listing(site="leboncoin", site_id="1", url="https://lbc/1", title="Rejeté"), status="rejected", reason="trop_cher")
    storage.save_raw_listing(Listing(site="leboncoin", site_id="2", url="https://lbc/2", title="Baseline"), status="baseline")
    storage.save_listing(AnalyzedListing(source="leboncoin", site_id="3", url="https://lbc/3", title="Posté", score=8), discord_channel="primary")

    removed = storage.forget_rejected()
    assert removed == 1
    assert not storage.is_listing_seen("https://lbc/1", source="leboncoin", site_id="1")
    assert storage.is_listing_seen("https://lbc/2", source="leboncoin", site_id="2")
    assert storage.is_listing_seen("https://lbc/3", source="leboncoin", site_id="3")


def test_gmail_lookback_days_catches_up_after_outage(tmp_path: Path):
    storage = Storage(tmp_path / "catchup.db")
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
    storage.record_source_event(SourceEvent(source="gmail", kind="ok", items_count=2), now=t0)

    # 3 jours plus tard -> doit remonter à 4 jours (3 + 1)
    t_later = t0 + timedelta(days=3)
    assert storage.gmail_lookback_days(default_days=2, now=t_later) == 4
    # 5 heures plus tard -> garde le défaut de 2 jours
    assert storage.gmail_lookback_days(default_days=2, now=t0 + timedelta(hours=5)) == 2
