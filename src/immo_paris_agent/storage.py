from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .models import AnalyzedListing

_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "xtor",
    "ref",
    "from",
    "at_medium",
    "at_campaign",
    "at_source",
}


def canonicalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    parsed = urlparse(url)
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    clean_path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            clean_path,
            "",
            urlencode(sorted(clean_query)),
            "",
        )
    )


def listing_canonical_id(url: str, source: str, title: str, price: int | None) -> str:
    norm_url = canonicalize_url(url)
    if norm_url:
        return hashlib.sha256(norm_url.encode("utf-8")).hexdigest()[:24]
    fallback = f"{source.lower()}|{title.strip().lower()}|{price or ''}"
    return hashlib.sha256(fallback.encode("utf-8")).hexdigest()[:24]


def compute_soft_fingerprint(price: int | None, surface: float | None, zipcode: str | None) -> str | None:
    if price is None or surface is None or not zipcode:
        return None
    z = "".join(ch for ch in zipcode if ch.isdigit())
    if len(z) < 5:
        return None
    return f"{z[:5]}:{int(price)}:{int(round(surface))}"


class Storage:
    """Stockage SQLite local pour la déduplication des e-mails et annonces."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS seen_emails (
                    email_key TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_listings (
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

                CREATE INDEX IF NOT EXISTS idx_listings_fingerprint
                    ON seen_listings(fingerprint);
                """
            )

    def is_email_seen(self, email_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_emails WHERE email_key = ?", (email_key,)
            ).fetchone()
            return row is not None

    def mark_email_seen(self, email_key: str, source: str, sender: str, subject: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO seen_emails (email_key, source, sender, subject, processed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (email_key, source, sender, subject, now),
            )

    def mark_emails_seen_bulk(self, rows: list[tuple[str, str, str, str]]) -> int:
        """Marque un lot d'e-mails (email_key, source, sender, subject) comme vus en une transaction."""
        if not rows:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        payload = [(k, src, snd, sub, now) for (k, src, snd, sub) in rows]
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT OR IGNORE INTO seen_emails (email_key, source, sender, subject, processed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                payload,
            )
            return conn.total_changes - before

    def is_listing_seen(self, url: str, source: str = "", title: str = "", price: int | None = None) -> bool:
        cid = listing_canonical_id(url, source, title, price)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_listings WHERE canonical_id = ?", (cid,)
            ).fetchone()
            return row is not None

    def find_similar_listing(
        self, price: int | None, surface: float | None, zipcode: str | None
    ) -> tuple[str, str] | None:
        fp = compute_soft_fingerprint(price, surface, zipcode)
        if not fp:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT source, url FROM seen_listings
                WHERE fingerprint = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (fp,),
            ).fetchone()
            if row:
                return str(row["source"]), str(row["url"])
            return None

    def save_listing(self, listing: AnalyzedListing, discord_channel: str | None = None) -> bool:
        cid = listing_canonical_id(listing.url, listing.source, listing.title, listing.price)
        fp = compute_soft_fingerprint(listing.price, listing.surface, listing.zipcode)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO seen_listings (
                    canonical_id, source, url, title, price, surface, zipcode,
                    fingerprint, score, discord_channel, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    listing.source,
                    canonicalize_url(listing.url) or listing.url,
                    listing.title,
                    listing.price,
                    listing.surface,
                    listing.zipcode,
                    fp,
                    listing.score,
                    discord_channel,
                    now,
                ),
            )
            return cur.rowcount > 0

    def get_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            emails = conn.execute("SELECT COUNT(*) FROM seen_emails").fetchone()[0]
            listings = conn.execute("SELECT COUNT(*) FROM seen_listings").fetchone()[0]
            sent = conn.execute(
                "SELECT COUNT(*) FROM seen_listings WHERE discord_channel IS NOT NULL"
            ).fetchone()[0]
            top = conn.execute(
                "SELECT COUNT(*) FROM seen_listings WHERE score >= 7"
            ).fetchone()[0]
        return {
            "emails_processed": int(emails),
            "listings_seen": int(listings),
            "discord_sent": int(sent),
            "high_score_listings": int(top),
        }
