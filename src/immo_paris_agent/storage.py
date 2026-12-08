from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .models import AnalyzedListing, Listing, SourceEvent

logger = logging.getLogger(__name__)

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


def listing_canonical_id(
    url: str,
    source: str,
    title: str = "",
    price: int | None = None,
    site_id: str | None = None,
) -> str:
    """Identité canonique : `site:site_id` si l'ID du site est connu, sinon hash d'URL canonique."""
    site_clean = source.strip().lower()
    if site_clean and site_id and str(site_id).strip():
        return f"{site_clean}:{str(site_id).strip()}"
    norm_url = canonicalize_url(url)
    if norm_url:
        return f"url:{hashlib.sha256(norm_url.encode('utf-8')).hexdigest()[:24]}"
    fallback = f"{site_clean}|{title.strip().lower()}|{price or ''}"
    return f"fb:{hashlib.sha256(fallback.encode('utf-8')).hexdigest()[:24]}"


def compute_soft_fingerprint(price: int | None, surface: float | None, zipcode: str | None) -> str | None:
    if price is None or surface is None or not zipcode:
        return None
    z = "".join(ch for ch in zipcode if ch.isdigit())
    if len(z) < 5:
        return None
    return f"{z[:5]}:{int(price)}:{int(round(surface))}"


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class Storage:
    """Stockage SQLite v2 pour déduplication, état des sources et suivi des rejets."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _is_legacy_schema(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='seen_listings'"
        ).fetchone()
        if not row:
            return False
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(seen_listings)").fetchall()}
        return not {"site", "site_id", "status", "reason"}.issubset(cols)

    def _backup_database(self, src_conn: sqlite3.Connection) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup_path = self.db_path.with_name(f"{self.db_path.name}.bak.{stamp}")
        counter = 1
        while backup_path.exists():
            backup_path = self.db_path.with_name(f"{self.db_path.name}.bak.{stamp}-{counter}")
            counter += 1
        dst_conn = sqlite3.connect(backup_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
        return backup_path

    def _init_db(self) -> None:
        preserved_emails: list[tuple[str, str, str, str, str]] = []
        with self._connect() as conn:
            if self._is_legacy_schema(conn):
                backup_path = self._backup_database(conn)
                logger.warning(
                    "Ancien schéma SQLite détecté : sauvegarde créée dans %s puis création de la base v2.",
                    backup_path,
                )
                has_emails = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='seen_emails'"
                ).fetchone()
                if has_emails:
                    rows = conn.execute(
                        "SELECT email_key, source, sender, subject, processed_at FROM seen_emails"
                    ).fetchall()
                    preserved_emails = [
                        (r["email_key"], r["source"], r["sender"], r["subject"], r["processed_at"])
                        for r in rows
                    ]
                conn.execute("DROP TABLE IF EXISTS seen_listings")
                conn.execute("DROP TABLE IF EXISTS seen_emails")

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
                    site TEXT NOT NULL,
                    site_id TEXT,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    price INTEGER,
                    surface REAL,
                    zipcode TEXT,
                    fingerprint TEXT,
                    score INTEGER,
                    status TEXT NOT NULL DEFAULT 'posted',
                    reason TEXT,
                    discord_channel TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_listings_fingerprint
                    ON seen_listings(fingerprint);

                CREATE INDEX IF NOT EXISTS idx_listings_status
                    ON seen_listings(status);

                CREATE TABLE IF NOT EXISTS source_state (
                    source TEXT PRIMARY KEY,
                    first_seen_at TEXT,
                    last_run_at TEXT,
                    last_success_at TEXT,
                    last_item_at TEXT,
                    cooldown_until TEXT,
                    consecutive_errors INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    alert_active INTEGER NOT NULL DEFAULT 0,
                    last_alert_at TEXT
                );

                CREATE TABLE IF NOT EXISTS resolved_trackers (
                    tracker_hash TEXT PRIMARY KEY,
                    resolved_url TEXT NOT NULL,
                    site_id TEXT NOT NULL,
                    resolved_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_resolutions (
                    tracker_hash TEXT PRIMARY KEY,
                    email_key TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_counters (
                    day TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day, metric)
                );

                CREATE TABLE IF NOT EXISTS ai_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    model TEXT NOT NULL,
                    context TEXT NOT NULL,
                    listings_count INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    ai_credits REAL NOT NULL DEFAULT 0.0
                );

                CREATE INDEX IF NOT EXISTS idx_ai_usage_created_at
                    ON ai_usage(created_at);
                """
            )
            if preserved_emails:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO seen_emails (email_key, source, sender, subject, processed_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    preserved_emails,
                )
            # Ajoute first_seen_at si une base v2 existait déjà avant cet ajout
            st_cols = {r["name"] for r in conn.execute("PRAGMA table_info(source_state)").fetchall()}
            if "first_seen_at" not in st_cols:
                conn.execute("ALTER TABLE source_state ADD COLUMN first_seen_at TEXT")

    # --- E-mails ---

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

    # --- Annonces ---

    def is_listing_seen(
        self,
        url: str,
        source: str = "",
        title: str = "",
        price: int | None = None,
        site_id: str | None = None,
    ) -> bool:
        cid = listing_canonical_id(url, source, title, price, site_id=site_id)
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
                SELECT site, url FROM seen_listings
                WHERE fingerprint = ? AND status IN ('posted', 'filtered_score')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (fp,),
            ).fetchone()
            if row:
                return str(row["site"]), str(row["url"])
            return None

    def save_listing(
        self,
        listing: AnalyzedListing,
        discord_channel: str | None = None,
        status: str | None = None,
        reason: str | None = None,
    ) -> bool:
        cid = listing_canonical_id(
            listing.url, listing.source, listing.title, listing.price, site_id=listing.site_id
        )
        fp = compute_soft_fingerprint(listing.price, listing.surface, listing.zipcode)
        eff_status = status or ("posted" if discord_channel else "filtered_score")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO seen_listings (
                    canonical_id, site, site_id, url, title, price, surface, zipcode,
                    fingerprint, score, status, reason, discord_channel, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    listing.source,
                    listing.site_id,
                    canonicalize_url(listing.url) or listing.url,
                    listing.title,
                    listing.price,
                    listing.surface,
                    listing.zipcode,
                    fp,
                    listing.score,
                    eff_status,
                    reason,
                    discord_channel,
                    now,
                ),
            )
            return cur.rowcount > 0

    def save_raw_listing(
        self,
        listing: Listing,
        status: str,
        reason: str | None = None,
    ) -> bool:
        cid = listing_canonical_id(
            listing.url, listing.site, listing.title, listing.price, site_id=listing.site_id
        )
        fp = compute_soft_fingerprint(listing.price, listing.surface, listing.zipcode)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO seen_listings (
                    canonical_id, site, site_id, url, title, price, surface, zipcode,
                    fingerprint, score, status, reason, discord_channel, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    listing.site,
                    listing.site_id,
                    canonicalize_url(listing.url) or listing.url,
                    listing.title,
                    listing.price,
                    listing.surface,
                    listing.zipcode,
                    fp,
                    None,
                    status,
                    reason,
                    None,
                    now,
                ),
            )
            return cur.rowcount > 0

    def forget_rejected(self) -> int:
        """Supprime uniquement les annonces enregistrées en statut `rejected`."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM seen_listings WHERE status = 'rejected'")
            return cur.rowcount

    # --- Cache de résolution SeLoger & reprises ---

    def get_resolved_tracker(self, t_hash: str) -> tuple[str, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT resolved_url, site_id FROM resolved_trackers WHERE tracker_hash = ?",
                (t_hash,),
            ).fetchone()
            if row:
                return str(row["resolved_url"]), str(row["site_id"])
            return None

    def save_resolved_tracker(self, t_hash: str, resolved_url: str, site_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO resolved_trackers (tracker_hash, resolved_url, site_id, resolved_at)
                VALUES (?, ?, ?, ?)
                """,
                (t_hash, resolved_url, site_id, now),
            )
            conn.execute("DELETE FROM pending_resolutions WHERE tracker_hash = ?", (t_hash,))

    def record_resolution_failure(self, t_hash: str, email_key: str, max_attempts: int = 3) -> tuple[int, bool]:
        """Incrémente le compteur d'essais d'un tracker ; retourne (attempts, is_abandoned)."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT attempts, status FROM pending_resolutions WHERE tracker_hash = ?",
                (t_hash,),
            ).fetchone()
            attempts = (int(row["attempts"]) if row else 0) + 1
            abandoned = attempts >= max_attempts
            status = "abandoned" if abandoned else "pending"
            conn.execute(
                """
                INSERT INTO pending_resolutions (tracker_hash, email_key, attempts, status, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tracker_hash) DO UPDATE SET
                    attempts = excluded.attempts,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (t_hash, email_key, attempts, status, now),
            )
            return attempts, abandoned

    def is_resolution_abandoned(self, t_hash: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM pending_resolutions WHERE tracker_hash = ?", (t_hash,)
            ).fetchone()
            return bool(row and row["status"] == "abandoned")

    # --- État des sources & garde-fous persistés ---

    def get_source_state(self, source: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_state WHERE source = ?", (source,)
            ).fetchone()
            return dict(row) if row else {}

    def record_source_run(self, source: str, now: datetime | None = None) -> None:
        ts = (now or datetime.now(timezone.utc)).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO source_state (source, first_seen_at, last_run_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    first_seen_at = COALESCE(source_state.first_seen_at, excluded.first_seen_at),
                    last_run_at = excluded.last_run_at
                """,
                (source, ts, ts),
            )

    def record_source_event(self, event: SourceEvent, now: datetime | None = None) -> None:
        ref = now or datetime.now(timezone.utc)
        ts = ref.isoformat()
        cooldown_ts = (
            (ref + timedelta(seconds=event.cooldown_seconds)).isoformat()
            if event.cooldown_seconds > 0
            else None
        )
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_state WHERE source = ?", (event.source,)
            ).fetchone()
            prev = dict(row) if row else {}

            first_seen = prev.get("first_seen_at") or ts
            last_success = prev.get("last_success_at")
            last_item = prev.get("last_item_at")
            cooldown_until = prev.get("cooldown_until")
            consec_errors = int(prev.get("consecutive_errors") or 0)
            last_error = prev.get("last_error")

            if event.kind == "ok":
                last_success = ts
                consec_errors = 0
                last_error = None
                cooldown_until = None
                if event.items_count > 0:
                    last_item = ts
            else:
                consec_errors += 1
                last_error = f"{event.kind}: {event.message}".strip(": ")
                if cooldown_ts:
                    cooldown_until = cooldown_ts

            conn.execute(
                """
                INSERT INTO source_state (
                    source, first_seen_at, last_run_at, last_success_at, last_item_at,
                    cooldown_until, consecutive_errors, last_error,
                    alert_active, last_alert_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    first_seen_at = COALESCE(source_state.first_seen_at, excluded.first_seen_at),
                    last_run_at = excluded.last_run_at,
                    last_success_at = excluded.last_success_at,
                    last_item_at = excluded.last_item_at,
                    cooldown_until = excluded.cooldown_until,
                    consecutive_errors = excluded.consecutive_errors,
                    last_error = excluded.last_error
                """,
                (
                    event.source,
                    first_seen,
                    ts,
                    last_success,
                    last_item,
                    cooldown_until,
                    consec_errors,
                    last_error,
                    int(prev.get("alert_active") or 0),
                    prev.get("last_alert_at"),
                ),
            )

    def is_source_ready(
        self,
        source: str,
        min_interval_seconds: int,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        ref = now or datetime.now(timezone.utc)
        state = self.get_source_state(source)
        if not state:
            return True, ""

        cooldown_dt = _parse_iso(state.get("cooldown_until"))
        if cooldown_dt and ref < cooldown_dt:
            remaining = int((cooldown_dt - ref).total_seconds())
            return False, f"cooldown ({remaining}s restantes)"

        last_run_dt = _parse_iso(state.get("last_run_at"))
        if last_run_dt and min_interval_seconds > 0:
            elapsed = (ref - last_run_dt).total_seconds()
            if elapsed < min_interval_seconds:
                remaining = int(min_interval_seconds - elapsed)
                return False, f"intervalle ({remaining}s restantes)"

        return True, ""

    def hours_since_last_success(self, source: str, now: datetime | None = None) -> float | None:
        state = self.get_source_state(source)
        dt = _parse_iso(state.get("last_success_at"))
        if not dt:
            return None
        ref = now or datetime.now(timezone.utc)
        return max(0.0, (ref - dt).total_seconds() / 3600.0)

    def gmail_lookback_days(self, default_days: int, now: datetime | None = None) -> int:
        """Retourne max(default_days, jours depuis dernier succès + 1) pour rattraper un arrêt."""
        hours = self.hours_since_last_success("gmail", now=now)
        if hours is None:
            return max(1, default_days)
        days_needed = math.ceil(hours / 24.0) + 1
        return max(default_days, days_needed)

    def get_all_source_states(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM source_state ORDER BY source").fetchall()
            return [dict(r) for r in rows]

    def set_source_alert_state(
        self,
        source: str,
        active: bool,
        alerted_at: datetime | None = None,
    ) -> None:
        ts = alerted_at.isoformat() if alerted_at else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO source_state (source, alert_active, last_alert_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    alert_active = excluded.alert_active,
                    last_alert_at = COALESCE(excluded.last_alert_at, source_state.last_alert_at)
                """,
                (source, 1 if active else 0, ts),
            )

    # --- Compteurs quotidiens ---

    def increment_counter(self, metric: str, delta: int = 1, now: datetime | None = None) -> None:
        if delta == 0:
            return
        day = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_counters (day, metric, value)
                VALUES (?, ?, ?)
                ON CONFLICT(day, metric) DO UPDATE SET value = value + excluded.value
                """,
                (day, metric, delta),
            )

    def get_daily_counters(self, day: str | None = None, now: datetime | None = None) -> dict[str, int]:
        target_day = day or (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT metric, value FROM daily_counters WHERE day = ? ORDER BY metric",
                (target_day,),
            ).fetchall()
            return {str(r["metric"]): int(r["value"]) for r in rows}

    def get_source_listing_counts_24h(self, now: datetime | None = None) -> dict[str, dict[str, int]]:
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(hours=24)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT site, status, COUNT(*) AS cnt
                FROM seen_listings
                WHERE created_at >= ?
                GROUP BY site, status
                """,
                (cutoff,),
            ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            site = str(r["site"])
            out.setdefault(site, {})[str(r["status"])] = int(r["cnt"])
        return out

    def get_rejection_reasons(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT COALESCE(reason, 'inconnue') AS r, COUNT(*) AS cnt
                FROM seen_listings
                WHERE status = 'rejected'
                GROUP BY r
                ORDER BY cnt DESC
                """
            ).fetchall()
        return {str(r["r"]): int(r["cnt"]) for r in rows}

    # --- Suivi des coûts IA ---

    def record_ai_usage(
        self,
        *,
        backend: str,
        model: str,
        context: str,
        listings_count: int,
        input_tokens: int,
        output_tokens: int,
        reasoning_tokens: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
        cost_usd: float,
        ai_credits: float,
        now: datetime | None = None,
    ) -> None:
        ts = (now or datetime.now(timezone.utc)).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ai_usage (
                    created_at, backend, model, context, listings_count,
                    input_tokens, output_tokens, reasoning_tokens,
                    cache_read_tokens, cache_write_tokens, cost_usd, ai_credits
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    backend,
                    model,
                    context,
                    int(listings_count),
                    int(input_tokens),
                    int(output_tokens),
                    int(reasoning_tokens),
                    int(cache_read_tokens),
                    int(cache_write_tokens),
                    float(cost_usd),
                    float(ai_credits),
                ),
            )

    def get_ai_cost_summary(
        self, days: int | None = None, now: datetime | None = None
    ) -> dict[str, Any]:
        with self._connect() as conn:
            if days is not None:
                cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS calls,
                        COALESCE(SUM(listings_count), 0) AS listings,
                        COALESCE(SUM(input_tokens), 0) AS input_tokens,
                        COALESCE(SUM(output_tokens + reasoning_tokens), 0) AS output_tokens,
                        COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                        COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(ai_credits), 0.0) AS ai_credits
                    FROM ai_usage
                    WHERE created_at >= ?
                    """,
                    (cutoff,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS calls,
                        COALESCE(SUM(listings_count), 0) AS listings,
                        COALESCE(SUM(input_tokens), 0) AS input_tokens,
                        COALESCE(SUM(output_tokens + reasoning_tokens), 0) AS output_tokens,
                        COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                        COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(ai_credits), 0.0) AS ai_credits
                    FROM ai_usage
                    """
                ).fetchone()
        return {
            "calls": int(row["calls"]),
            "listings": int(row["listings"]),
            "input_tokens": int(row["input_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "cache_read_tokens": int(row["cache_read_tokens"]),
            "cache_write_tokens": int(row["cache_write_tokens"]),
            "cost_usd": float(row["cost_usd"]),
            "ai_credits": float(row["ai_credits"]),
        }

    def get_ai_usage_by_day(self, days: int = 14, now: datetime | None = None) -> list[dict[str, Any]]:
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    SUBSTR(created_at, 1, 10) AS day,
                    COUNT(*) AS calls,
                    COALESCE(SUM(listings_count), 0) AS listings,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                    COALESCE(SUM(ai_credits), 0.0) AS ai_credits
                FROM ai_usage
                WHERE created_at >= ?
                GROUP BY day
                ORDER BY day ASC
                """,
                (cutoff,),
            ).fetchall()
        return [
            {
                "day": str(r["day"]),
                "calls": int(r["calls"]),
                "listings": int(r["listings"]),
                "cost_usd": float(r["cost_usd"]),
                "ai_credits": float(r["ai_credits"]),
            }
            for r in rows
        ]

    def get_recent_ai_usage(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM ai_usage
                ORDER BY id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            emails = conn.execute("SELECT COUNT(*) FROM seen_emails").fetchone()[0]
            listings = conn.execute("SELECT COUNT(*) FROM seen_listings").fetchone()[0]
            sent = conn.execute(
                "SELECT COUNT(*) FROM seen_listings WHERE status = 'posted'"
            ).fetchone()[0]
            rejected = conn.execute(
                "SELECT COUNT(*) FROM seen_listings WHERE status = 'rejected'"
            ).fetchone()[0]
            top = conn.execute(
                "SELECT COUNT(*) FROM seen_listings WHERE score >= 7"
            ).fetchone()[0]
        return {
            "emails_processed": int(emails),
            "listings_seen": int(listings),
            "discord_sent": int(sent),
            "rejected": int(rejected),
            "high_score_listings": int(top),
        }
